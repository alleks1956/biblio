"""Пакетный анализ PDF: название, авторы, аннотация. Без API-ключа, правила + OCR (Tesseract)."""
import csv
import json
import os
import queue
import re
import statistics
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import pymupdf as fitz  # PyMuPDF

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:
    HAS_DND = False

BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
MAX_TEXT_PAGES, MAX_OCR_PAGES, MIN_CHARS = 3, 2, 100


def setup_ocr():
    try:
        import pytesseract
        local = os.path.join(BASE, "tesseract", "tesseract.exe")
        if os.path.exists(local):
            pytesseract.pytesseract.tesseract_cmd = local
            os.environ["TESSDATA_PREFIX"] = os.path.join(BASE, "tesseract", "tessdata")
        pytesseract.get_tesseract_version()
        return pytesseract
    except Exception:
        return None


# ---------- извлечение строк: (страница, y, размер, текст) ----------
def text_lines(doc, n):
    out = []
    for p in range(n):
        for b in doc[p].get_text("dict")["blocks"]:
            for ln in b.get("lines", []):
                spans = [s for s in ln["spans"] if s["text"].strip()]
                if spans:
                    text = "".join(s["text"] for s in spans).strip()
                    out.append((p, ln["bbox"][1], max(s["size"] for s in spans), text))
    return out


def ocr_lines(doc, n, pt):
    from PIL import Image
    out = []
    for p in range(n):
        pix = doc[p].get_pixmap(matrix=fitz.Matrix(2, 2))
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        d = pt.image_to_data(img, lang="rus+eng", output_type=pt.Output.DICT)
        groups = {}
        for i, w in enumerate(d["text"]):
            if not w.strip() or float(d["conf"][i]) < 0:
                continue
            key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
            g = groups.setdefault(key, {"w": [], "h": [], "y": d["top"][i]})
            g["w"].append(w)
            g["h"].append(d["height"][i])
        for g in groups.values():
            out.append((p, g["y"], statistics.median(g["h"]), " ".join(g["w"])))
    return out


# ---------- правила ----------
SKIP = re.compile(r"^\s*(удк|ббк|doi|issn|©|https?://|www\.)", re.I)
AFFIL = re.compile(r"университет|институт|академи|кафедр|факультет|лаборатор|university|institute|department|laborator|\bг\.|ул\.|@|россия|russia", re.I)
ABS_KW = re.compile(r"^\s*(аннотация|резюме|abstract|summary)\b", re.I)
NAME = re.compile("|".join([
    r"[А-ЯЁA-Z]\.\s?(?:[А-ЯЁA-Z]\.\s?)?[А-ЯЁA-Z][а-яёa-z\-]{2,}",
    r"[А-ЯЁA-Z][а-яёa-z\-]{2,}\s+[А-ЯЁA-Z]\.\s?(?:[А-ЯЁA-Z]\.)?",
    r"[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}(?:\s+[А-ЯЁ][а-яё]{2,})?",
    r"[A-Z][a-z]{2,}\s+[A-Z][a-z]{2,}",
]))


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


def join_lines(texts):
    out = ""
    for t in texts:
        t = t.strip()
        if not t:
            continue
        if out.endswith("-") and t[:1].islower():
            out = out[:-1] + t
        else:
            out += (" " if out else "") + t
    return out


def trim(s, n):
    if len(s) <= n:
        return s
    cut = s[:n]
    return cut[:cut.rfind(".") + 1] if cut.rfind(".") > n // 2 else cut.rsplit(" ", 1)[0] + "…"


def parse(lines, meta, fname):
    first = [l for l in lines if l[0] == lines[0][0]][:40]
    texts, sizes = [l[3] for l in first], [l[2] for l in first]

    # название: самый крупный шрифт в верхней части первой страницы
    seeds = [i for i, t in enumerate(texts[:25])
             if len(t.strip()) >= 4 and not SKIP.match(t) and not re.fullmatch(r"[\d\W]+", t)]
    title, end = "", -1
    if seeds:
        i0 = max(seeds, key=lambda i: (sizes[i], -i))
        ref = sizes[i0]
        ok = lambda i: 0 <= i < len(first) and abs(sizes[i] - ref) <= 0.12 * ref and not SKIP.match(texts[i])
        a = b = i0
        while ok(a - 1):
            a -= 1
        while ok(b + 1):
            b += 1
        title, end = clean(join_lines(texts[a:b + 1]))[:300], b
    title = title or clean(meta.get("title")) or os.path.splitext(fname)[0]

    # авторы: строки сразу под названием
    names, last = [], end
    for k in range(end + 1, min(len(first), end + 9)):
        t = texts[k]
        if ABS_KW.match(t):
            break
        if SKIP.match(t):
            last = k
            continue
        if AFFIL.search(t):
            if names:
                break
            last = k
            continue
        found = [m.group(0) for m in NAME.finditer(t)]
        if found and sum(len(x) for x in found) / max(len(t.strip()), 1) >= 0.5:
            names += found
            last = k
        elif names:
            break
    authors = ", ".join(dict.fromkeys(clean(n) for n in names)) or clean(meta.get("author"))

    # аннотация: после слова «Аннотация/Abstract», иначе первые длинные строки
    full = "\n".join(l[3] for l in lines)
    m = re.search(r"(?:^|\n)\s*(?:аннотация|резюме|abstract|summary)\s*[:.\-–—]*\s*", full, re.I)
    if m:
        rest = full[m.end():]
        e = re.search(r"\n\s*(?:ключевые слова|keywords?|key words|введение|introduction|1[.\s]+[А-ЯA-Z])", rest, re.I)
        abstract = trim(clean(join_lines((rest[:e.start()] if e else rest[:1500]).split("\n"))), 1200)
    else:
        body = [t for t in texts[last + 1:] if len(t.strip()) > 50]
        abstract = trim(clean(join_lines(body)), 600)
    return {"title": title, "authors": authors, "abstract": abstract}


def process(path, force, ocr, report):
    doc = fitz.open(path)
    if doc.needs_pass:
        raise RuntimeError("PDF защищён паролем")
    lines = [] if force else text_lines(doc, min(len(doc), MAX_TEXT_PAGES))
    if force or sum(len(l[3].replace(" ", "")) for l in lines) < MIN_CHARS:
        if ocr is None:
            raise RuntimeError("Скан, а OCR недоступен (не найден Tesseract)")
        report("OCR…")
        lines = ocr_lines(doc, min(len(doc), MAX_OCR_PAGES), ocr)
    if not lines:
        raise RuntimeError("Текст не найден")
    return parse(lines, doc.metadata or {}, os.path.basename(path))


# ---------- интерфейс ----------
class App:
    def __init__(self, root):
        self.root, self.ocr = root, setup_ocr()
        self.data, self.jobs, self.out = {}, queue.Queue(), queue.Queue()
        self.force = tk.BooleanVar()
        root.title("Пакетный анализ PDF")
        root.geometry("1150x700")

        bar = ttk.Frame(root, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="Добавить PDF…", command=self.pick).pack(side="left")
        ttk.Checkbutton(bar, text="Принудительно OCR", variable=self.force).pack(side="left", padx=10)
        for text, cmd in (("JSON", self.export_json), ("CSV (Excel)", self.export_csv), ("Очистить", self.clear)):
            ttk.Button(bar, text=text, command=cmd).pack(side="right", padx=3)
        info = "OCR: " + ("доступен" if self.ocr else "недоступен") + \
               ("; файлы можно перетаскивать в окно" if HAS_DND else "")
        ttk.Label(root, text=info, foreground="#666").pack(anchor="w", padx=10)

        cols = ("file", "status", "title", "authors", "abstract")
        self.tree = ttk.Treeview(root, columns=cols, show="headings", selectmode="browse")
        for c, t, w in zip(cols, ("Файл", "Статус", "Название", "Авторы", "Аннотация"), (200, 110, 300, 200, 320)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w)
        self.tree.pack(fill="both", expand=True, padx=8, pady=6)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        ed = ttk.LabelFrame(root, text="Правка выбранной строки", padding=8)
        ed.pack(fill="x", padx=8, pady=(0, 8))
        self.e_title, self.e_auth = ttk.Entry(ed), ttk.Entry(ed)
        self.t_abs = tk.Text(ed, height=5, wrap="word")
        for r, (lab, w) in enumerate((("Название", self.e_title), ("Авторы", self.e_auth), ("Аннотация", self.t_abs))):
            ttk.Label(ed, text=lab).grid(row=r, column=0, sticky="nw", padx=4, pady=2)
            w.grid(row=r, column=1, sticky="ew", pady=2)
        ed.columnconfigure(1, weight=1)
        ttk.Button(ed, text="Сохранить правки", command=self.save_edit).grid(row=3, column=1, sticky="e", pady=4)

        if HAS_DND:
            root.drop_target_register(DND_FILES)
            root.dnd_bind("<<Drop>>", lambda e: self.add_files(root.tk.splitlist(e.data)))
        threading.Thread(target=self.worker, daemon=True).start()
        self.poll()

    def pick(self):
        self.add_files(filedialog.askopenfilenames(filetypes=[("PDF", "*.pdf")]))

    def add_files(self, paths):
        for p in paths:
            if not p.lower().endswith(".pdf"):
                continue
            name = os.path.basename(p)
            iid = self.tree.insert("", "end", values=(name, "В очереди", "", "", ""))
            self.data[iid] = {"file": name, "title": "", "authors": "", "abstract": ""}
            self.jobs.put((iid, p, self.force.get()))

    def worker(self):
        while True:
            iid, path, force = self.jobs.get()
            try:
                self.out.put(("status", iid, "Чтение…"))
                res = process(path, force, self.ocr, lambda s: self.out.put(("status", iid, s)))
                self.out.put(("done", iid, res))
            except Exception as e:
                self.out.put(("error", iid, str(e)))

    def poll(self):
        try:
            while True:
                kind, iid, val = self.out.get_nowait()
                if iid not in self.data:
                    continue
                if kind == "done":
                    self.data[iid].update(val)
                    self.refresh(iid, "Готово")
                elif kind == "error":
                    self.refresh(iid, "Ошибка: " + val)
                else:
                    self.refresh(iid, val)
        except queue.Empty:
            pass
        self.root.after(150, self.poll)

    def refresh(self, iid, status):
        d = self.data[iid]
        self.tree.item(iid, values=(d["file"], status, d["title"], d["authors"], d["abstract"][:120]))

    def on_select(self, _):
        sel = self.tree.selection()
        if not sel:
            return
        d = self.data[sel[0]]
        self.e_title.delete(0, "end"); self.e_title.insert(0, d["title"])
        self.e_auth.delete(0, "end"); self.e_auth.insert(0, d["authors"])
        self.t_abs.delete("1.0", "end"); self.t_abs.insert("1.0", d["abstract"])

    def save_edit(self):
        sel = self.tree.selection()
        if sel:
            self.data[sel[0]].update(title=self.e_title.get(), authors=self.e_auth.get(),
                                     abstract=self.t_abs.get("1.0", "end").strip())
            self.refresh(sel[0], self.tree.item(sel[0], "values")[1])

    def clear(self):
        while True:
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                break
        self.tree.delete(*self.tree.get_children())
        self.data.clear()

    def rows(self):
        return [self.data[i] for i in self.tree.get_children()]

    def export_csv(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="pdf_analysis.csv")
        if path:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";", quoting=csv.QUOTE_ALL)
                w.writerow(["Файл", "Название", "Авторы", "Аннотация"])
                for d in self.rows():
                    w.writerow([d["file"], d["title"], d["authors"], d["abstract"]])

    def export_json(self):
        path = filedialog.asksaveasfilename(defaultextension=".json", initialfile="pdf_analysis.json")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.rows(), f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
    App(root)
    root.mainloop()
