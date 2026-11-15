# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Tender document harvest — extract text from every file type in an archive.

Pure functions, no DB. Each extractor returns a list of text records:

    {"text": str, "page": int|None, "sheet": str|None, "row_lo": int|None,
     "row_hi": int|None, "ocr": bool}

Every file gets a verdict row even when it yields no text - a file that is
never accounted for is a silent drop, which the ground rules forbid.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import zipfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CHUNK_CHARS = 1400
CHUNK_OVERLAP = 160

_TEXT_EXTS = {".txt", ".csv", ".tsv", ".md", ".html", ".htm", ".xml", ".eml", ".log", ".json"}
_SKIP_EXTS = {".dwg", ".dxf", ".rvt", ".ifc", ".nwd", ".shp", ".gdb", ".tmp", ".lnk", ".exe", ".dll"}
_IMG_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}

_KIND_RULES = [
    ("bill", r"(ксс|кc\b|количествен|сметка|ведомост|ценово предлож|bill|boq|schedule)"),
    ("analysis", r"(анализ|analyz|дср|норма)"),
    ("contract", r"(договор|contract|споразумен|анекс)"),
    ("spec", r"(спецификац|задани|spec|technical|проект|project|чертеж|drawing|схем)"),
    ("form", r"(образец|формулар|форм[аa]\b|декларац|template)"),
    ("admin", r"(обявлен|уведомлен|решение|протокол|покана|документация|заповед|отговор|питан|q&a|препис)"),
]
_KIND_RE = re.compile("|".join(f"(?P<k{i}>{p})" for i, (k, p) in enumerate(_KIND_RULES)), re.I)


def classify_member(member: str) -> str:
    m = _KIND_RE.search(member)
    if not m:
        return "other"
    for i, (kind, _p) in enumerate(_KIND_RULES):
        if m.group(f"k{i}"):
            return kind
    return "other"


def iter_zip_members(zip_path: Path):
    """Yield (member_name, ext, size, open_fn) for each real file in a zip."""
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename.startswith("__MACOSX"):
                continue
            name = info.filename
            ext = Path(name.split("/")[-1]).suffix.lower()
            yield name, ext, info.file_size, zf, info


def iter_dir_members(dir_path: Path):
    """Yield (rel_name, ext, size, abs_path) for each file under a dossier dir.

    Recursive; skips directories, dotfiles and ``__MACOSX`` junk. Nested
    archives are yielded like any other file — ``extract_member`` gives them
    an honest verdict row rather than silent recursion.
    """
    for p in sorted(dir_path.rglob("*")):
        if not p.is_file() or p.name.startswith(".") or "__MACOSX" in p.parts:
            continue
        yield (p.relative_to(dir_path).as_posix(), p.suffix.lower(),
               p.stat().st_size, p)


def _decode(data: bytes) -> str:
    for enc in ("utf-8", "cp1251", "windows-1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def extract_docx(data: bytes) -> list[dict]:
    import docx

    doc = docx.Document(io.BytesIO(data))
    recs: list[dict] = []
    buf: list[str] = []
    for para in doc.paragraphs:
        t = para.text.strip()
        if t:
            buf.append(t)
        if sum(len(x) for x in buf) > CHUNK_CHARS:
            recs.append({"text": "\n".join(buf), "page": None, "sheet": None,
                         "row_lo": None, "row_hi": None, "ocr": False})
            buf = []
    for tbl in doc.tables:
        for row in tbl.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                buf.append(" | ".join(cells))
    if buf:
        recs.append({"text": "\n".join(buf), "page": None, "sheet": None,
                     "row_lo": None, "row_hi": None, "ocr": False})
    return recs


def extract_pdf(data: bytes) -> list[dict]:
    import pymupdf

    recs: list[dict] = []
    ocr_pages = 0
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        for i, page in enumerate(pdf):
            text = (page.get_text() or "").strip()
            if len(text) < 30:
                text = _ocr_page(page)
                ocr_pages += 1 if text else 0
            if text:
                recs.append({"text": text, "page": i + 1, "sheet": None,
                             "row_lo": None, "row_hi": None, "ocr": len(text) > 0 and bool(ocr_pages)})
    return recs


def _ocr_page(page) -> str:
    try:
        import pytesseract
        from PIL import Image

        pix = page.get_pixmap(dpi=200)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        return (pytesseract.image_to_string(img, lang="bul") or "").strip()
    except Exception:
        return ""


def extract_xlsx(data: bytes, ext: str) -> list[dict]:
    recs: list[dict] = []
    if ext == ".xls":
        import xlrd

        book = xlrd.open_workbook(file_contents=data)
        for si in range(book.nsheets):
            sh = book.sheet_by_index(si)
            recs.extend(_sheet_records(
                ((r, [sh.cell_value(r, c) for c in range(sh.ncols)]) for r in range(sh.nrows)),
                sh.name,
            ))
        return recs

    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    for ws in wb.worksheets:
        recs.extend(_sheet_records(
            ((rnum, [c.value for c in row]) for rnum, row
             in enumerate(ws.iter_rows(), start=1)),
            ws.title,
        ))
    wb.close()
    return recs


def _sheet_records(rows_iter, sheet_name: str) -> list[dict]:
    recs: list[dict] = []
    buf: list[str] = []
    lo = hi = None

    def flush():
        nonlocal buf, lo, hi
        if buf:
            recs.append({"text": "\n".join(buf), "page": None, "sheet": sheet_name,
                         "row_lo": lo, "row_hi": hi, "ocr": False})
        buf, lo, hi = [], None, None

    for rnum, cells in rows_iter:
        vals = [str(c).strip() for c in cells if c is not None and str(c).strip()]
        if not vals:
            continue
        line = " | ".join(vals)
        if lo is None:
            lo = rnum
        hi = rnum
        buf.append(f"r{rnum}: {line}")
        if sum(len(x) for x in buf) > CHUNK_CHARS:
            flush()
    flush()
    return recs


def _extract_doc_crude(data: bytes) -> str:
    """Best-effort text pull from a legacy .doc (Word 97 binary).

    The WordDocument stream stores text mostly as UTF-16LE (or CP1251 in
    older files). A crude decode loses tables/layout but keeps the wording -
    honest for knowledge purposes; flagged 'crude' in the doc detail.
    """
    text = data.decode("utf-16-le", errors="ignore")
    runs = re.findall(r"[\wа-яА-ЯёЁ№.,;:()%/\"'„“\-–—\s]{20,}", text)
    text = " ".join(runs)
    if sum(ch.isalpha() for ch in text) < 200:
        text = _decode(data)
        runs = re.findall(r"[\wа-яА-ЯёЁ№.,;:()%/\"'„“\-–—\s]{20,}", text)
        text = " ".join(runs)
    return re.sub(r"\s{3,}", "\n", text).strip()


def extract_member(member: str, ext: str, data: bytes) -> tuple[list[dict], str | None]:
    """Return (records, skip_reason). skip_reason None = parsed."""
    try:
        if ext == ".docx":
            return extract_docx(data), None
        if ext == ".pdf":
            return extract_pdf(data), None
        if ext in (".xlsx", ".xlsm", ".xls"):
            return extract_xlsx(data, ext), None
        if ext == ".doc":
            text = _extract_doc_crude(data)
            if len(text) > 200:
                return [{"text": text, "page": None, "sheet": None,
                         "row_lo": None, "row_hi": None, "ocr": True}], "crude utf-16 extraction"
            return [], "legacy .doc — crude extraction yielded nothing (needs conversion)"
        if ext in _TEXT_EXTS:
            text = _decode(data)
            return ([{"text": text, "page": None, "sheet": None,
                      "row_lo": None, "row_hi": None, "ocr": False}] if text.strip() else []), None
        if ext in _IMG_EXTS:
            return [], "image — indexed as doc only (OCR not applied to standalone images)"
        if ext in _SKIP_EXTS:
            return [], "binary/drawing format — not text-extractable"
        return [], f"unhandled extension {ext or '(none)'}"
    except Exception as exc:
        return [], f"extract failed: {type(exc).__name__}: {exc}"


def chunk_records(records: list[dict], tender_ref: str, member: str, kind: str,
                  doc_id: str) -> list[dict]:
    """Flatten records into chunks <= CHUNK_CHARS with overlap at record level."""
    chunks: list[dict] = []
    buf: list[dict] = []
    size = 0
    for rec in records:
        text = rec["text"]
        if size + len(text) > CHUNK_CHARS and buf:
            chunks.append(_mk(buf, len(chunks), tender_ref, member, kind, doc_id))
            tail = buf[-1] if buf else None
            buf = [tail] if tail and len(tail["text"]) < CHUNK_OVERLAP * 4 else []
            size = sum(len(r["text"]) for r in buf)
        buf.append(rec)
        size += len(text)
    if buf:
        chunks.append(_mk(buf, len(chunks), tender_ref, member, kind, doc_id))
    return chunks


def _mk(buf: list[dict], seq: int, tender_ref: str, member: str,
        kind: str, doc_id: str) -> dict:
    text = "\n".join(r["text"] for r in buf)
    pages = [r["page"] for r in buf if r["page"]]
    rows = [r for r in buf if r["row_lo"] is not None]
    sha = hashlib.sha256(f"{tender_ref}|{member}|{seq}|{text}".encode()).hexdigest()
    return {
        "doc_id": doc_id, "tender_ref": tender_ref, "member": member, "kind": kind,
        "seq": seq,
        "page": pages[0] if pages else None,
        "sheet": buf[0]["sheet"],
        "row_lo": rows[0]["row_lo"] if rows else None,
        "row_hi": rows[-1]["row_hi"] if rows else None,
        "text": text, "sha256": sha,
    }
