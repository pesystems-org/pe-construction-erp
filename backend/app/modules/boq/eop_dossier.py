"""EOP dossier engine — deterministic pull / unpack / extract / search / notes.

The tender-consultant tools need REAL documents, not metadata. This module
owns a persistent on-disk dossier store:

    tenderops/data/eop_dossiers/T<tid>/
        dossier.json            <- manifest: meta + per-file extraction status
        tender_notes.md         <- consultant notebook (persistent memory)
        raw/<docId>_<name>      <- verbatim downloads from CAIS signed URLs
        unpacked/<docId>/...    <- archive contents (.zip, .7z)
        text/<relpath>.txt      <- extracted UTF-8 text per document

Everything is recorded. A document that fails to download, unpack or parse is
a manifest entry with status+error — never a silent ``except: pass``. The
model sees exactly which documents exist and which are unreadable.

Text extractors (all libraries already in the venv):
    .pdf  -> PyMuPDF, pypdf fallback
    .docx -> zip + document.xml
    .doc  -> UTF-16LE heuristic (same approach inspect_eop_tender uses)
    .xlsx -> openpyxl;  .xls -> xlrd;  .csv/.txt -> direct read
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# tenderops/data/eop_dossiers — canonical persistent store for pulled dossiers.
# ``EOP_DOSSIER_ROOT`` env overrides the default (checkout-relative); an empty
# value falls back to the checkout's own tenderops tree - never a foreign one.
DOSSIER_ROOT = Path(
    (os.environ.get("EOP_DOSSIER_ROOT") or "").strip()
    or Path(__file__).resolve().parents[5] / "tenderops" / "data" / "eop_dossiers"
)

# The harvested history: months of downloaded offers (bidders' real submissions).
# ``EOP_DATA_ROOT`` env overrides the checkout-relative default the same way.
_DUMP_GLOB = "eop_dump_*"
_TENDEROPS_DATA = Path(
    (os.environ.get("EOP_DATA_ROOT") or "").strip()
    or Path(__file__).resolve().parents[5] / "tenderops" / "data"
)

_ARCHIVE_EXTS = {".zip", ".7z"}
_TEXTUAL_EXTS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".csv", ".txt", ".rtf"}
_MAX_EXCERPT = 700
_MAX_DOC_CHARS = 200_000  # per-file text cap — Указания/ТС are large but finite


def _tid(tender_id: str | int | None) -> str:
    return re.sub(r"[^0-9]", "", str(tender_id or ""))


def _safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", str(name or "file")).strip()[:120] or "file"


def _download_bounded(url: str, dst: Path, timeout: int, deadline: int) -> int:
    """Stream ``url`` to ``dst`` in 256 KiB chunks under a hard wall-clock deadline.

    ``timeout`` bounds each socket operation; ``deadline`` bounds the whole
    file - a trickling server can no longer hold the transfer forever.
    Writes ``dst.name + ".part"`` and renames on success; any failure
    removes the partial so corrupt files never pose as downloads.
    Returns bytes written. Raises the underlying error on failure.
    """
    import urllib.request as _ureq

    part_path = dst.with_name(dst.name + ".part")
    written = 0
    try:
        resp = _ureq.urlopen(url, timeout=timeout)
        try:
            deadline_at = time.monotonic() + deadline
            with part_path.open("wb") as fh:
                while True:
                    if time.monotonic() >= deadline_at:
                        raise TimeoutError(f"download exceeded {deadline}s deadline")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    written += len(chunk)
        finally:
            resp.close()
        part_path.replace(dst)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
    return written


def _eop_module():
    """tenderops/app/eop.py — the CAIS API client (fetch_tender, signed_url)."""
    import sys as _sys

    eop_dir = str(Path(__file__).resolve().parents[5] / "tenderops" / "app")
    if eop_dir not in _sys.path:
        _sys.path.insert(0, eop_dir)
    import eop  # noqa: PLC0415

    return eop


# ── Text extraction ──────────────────────────────────────────────────────────


def _extract_pdf(path: Path) -> str:
    try:
        import fitz  # PyMuPDF — fastest and best Cyrillic fidelity

        doc = fitz.open(str(path))
        return "\n".join((pg.get_text() or "") for pg in doc)
    except Exception:
        import pypdf

        rdr = pypdf.PdfReader(str(path))
        return "\n".join((pg.extract_text() or "") for pg in rdr.pages)


def _extract_docx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        xml_b = zf.read("word/document.xml")
    rt = ET.fromstring(xml_b)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    lines = ["".join(t.text for t in par.findall(".//w:t", ns) if t.text).strip() for par in rt.findall(".//w:p", ns)]
    return "\n".join(x for x in lines if x)


def _extract_doc(path: Path) -> str:
    """Legacy binary .doc — UTF-16LE heuristic (same as inspect_eop_tender)."""
    raw = path.read_bytes()
    u16 = raw.decode("utf-16le", errors="ignore")
    chunks = [
        c.strip()
        for c in re.findall(r"[А-Яа-я0-9A-Za-z\s.,:;()/\-–—№%\"'„“€]+", u16)
        if sum(1 for ch in c if "А" <= ch <= "я") >= 5
    ]
    return "\n".join(chunks)


def _extract_xlsx(path: Path) -> str:
    import openpyxl

    from app.core.xlsx_fast import open_workbook_fast

    wb = open_workbook_fast(path)
    if wb is None:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    out: list[str] = []
    for sn in wb.sheetnames:
        ws = wb[sn]
        out.append(f"=== ЛИСТ: {sn} ===")
        for row in ws.iter_rows(values_only=True):
            cells = [str(v) for v in row if v is not None and str(v).strip()]
            if cells:
                out.append(" | ".join(cells))
    wb.close()
    return "\n".join(out)


def _extract_xls(path: Path) -> str:
    import xlrd

    wb = xlrd.open_workbook(str(path))
    out: list[str] = []
    for sn in wb.sheet_names():
        sh = wb.sheet_by_name(sn)
        out.append(f"=== ЛИСТ: {sn} ===")
        for rx in range(sh.nrows):
            cells = [str(sh.cell_value(rx, cx)) for cx in range(sh.ncols)]
            cells = [c for c in cells if c.strip()]
            if cells:
                out.append(" | ".join(cells))
    return "\n".join(out)


def extract_text(path: Path) -> tuple[str, str, str | None]:
    """(text, status, error). status: ok | empty | unsupported | failed."""
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            txt = _extract_pdf(path)
        elif ext == ".docx":
            txt = _extract_docx(path)
        elif ext == ".doc":
            txt = _extract_doc(path)
        elif ext == ".xlsx":
            txt = _extract_xlsx(path)
        elif ext == ".xls":
            txt = _extract_xls(path)
        elif ext in (".csv", ".txt", ".rtf"):
            txt = path.read_text(encoding="utf-8", errors="replace")
        else:
            return "", "unsupported", f"no extractor for {ext}"
    except Exception as exc:  # noqa: BLE001 — every failure is recorded, never silent
        return "", "failed", f"{type(exc).__name__}: {exc}"
    txt = txt[:_MAX_DOC_CHARS]
    return (txt, "ok" if txt.strip() else "empty", None)


# ── Archive unpacking ────────────────────────────────────────────────────────


def _unpack_archive(archive: Path, dest: Path) -> tuple[list[str], str | None]:
    """Extract .zip / .7z into dest. Returns (member_names, error)."""
    dest.mkdir(parents=True, exist_ok=True)
    ext = archive.suffix.lower()
    try:
        if ext == ".zip":
            with zipfile.ZipFile(archive, "r") as zf:
                names = zf.namelist()
                zf.extractall(dest)
            return names, None
        if ext == ".7z":
            import py7zr

            with py7zr.SevenZipFile(archive, "r") as z7:
                names = z7.getnames()
                z7.extractall(dest)
            return names, None
        return [], f"unsupported archive {ext}"
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"


# ── Dossier pull ─────────────────────────────────────────────────────────────


def _payload_intact(root: Path, manifest: dict[str, Any], payload_dir: str) -> bool:
    """A manifest is only a cache hit if the payload it claims is on disk.

    Manifests travel between checkouts: a dossier.json copied without its
    raw/ payload (or offers.json without its offers/ payload) must not
    satisfy the cache gate, or pull reports 'cached' for files that are
    not actually here. A manifest that never claimed any payload is a
    valid cache entry on its own.
    """
    claims = [
        f
        for d in manifest.get("documents") or []
        for f in d.get("files") or []
        if f.get("status") in ("downloaded", "unpacked", "ok")
    ]
    claims += [o for o in manifest.get("offers") or [] if o.get("status") == "downloaded"]
    if not claims:
        return True
    d = root / payload_dir
    return d.is_dir() and any(p.is_file() for p in d.rglob("*"))


def _localize_manifest(node: Any, root: Path) -> Any:
    """Rebase every absolute path in a pulled manifest onto THIS checkout's
    dossier root.

    Manifests embed absolute paths from whichever tree performed the pull
    (prod dossiers carry ``C:\\lab\\idiot\\...`` strings); the tail after
    ``eop_dossiers\\T<tid>`` is deterministic, so the local path is always
    ``root/<tail>``. Strings that never carried the marker are returned
    untouched.
    """
    marker = f"eop_dossiers\\{root.name}"
    if isinstance(node, dict):
        return {k: _localize_manifest(v, root) for k, v in node.items()}
    if isinstance(node, list):
        return [_localize_manifest(v, root) for v in node]
    if isinstance(node, str):
        norm = node.replace("/", "\\")
        idx = norm.find(marker)
        if idx != -1:
            rest = norm[idx + len(marker) :]
            if rest == "" or rest.startswith("\\"):
                tail = rest.lstrip("\\")
                return str(root / tail) if tail else str(root)
    return node


def _foreign_root(manifest: dict[str, Any]) -> str | None:
    """The checkout path a manifest was born in, when it isn't this one."""
    stored = manifest.get("root")
    return str(stored) if isinstance(stored, str) and stored else None


def pull_eop_dossier(tender_id: str | int, force: bool = False, timeout: int = 30, deadline: int = 300) -> dict[str, Any]:
    """Download the FULL tender dossier from CAIS EOP into the dossier store.

    Every document is downloaded (any extension), archives are unpacked, and
    each file's text is extracted into text/. The manifest records every
    success AND every failure — nothing is swallowed.
    """
    tid = _tid(tender_id)
    if not tid:
        return {"error": f"not a numeric EOP tender id: {tender_id!r}"}

    root = DOSSIER_ROOT / f"T{tid}"
    manifest_path = root / "dossier.json"
    if manifest_path.exists() and not force:
        try:
            cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            if _payload_intact(root, cached, "raw"):
                foreign = _foreign_root(cached)
                cached = _localize_manifest(cached, root)
                if foreign and foreign != cached.get("root"):
                    cached["original_root"] = foreign
                cached["cached"] = True
                return cached
        except Exception:  # noqa: BLE001 — corrupt manifest falls through to re-pull
            pass

    root.mkdir(parents=True, exist_ok=True)
    (root / "raw").mkdir(exist_ok=True)
    (root / "unpacked").mkdir(exist_ok=True)
    (root / "text").mkdir(exist_ok=True)

    manifest: dict[str, Any] = {
        "tender_id": f"T{tid}",
        "pulled_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "cached": False,
        "root": str(root),
        "meta": {},
        "documents": [],
        "errors": [],
    }

    try:
        eop = _eop_module()
        meta = eop.fetch_tender(int(tid)) or {}
    except Exception as exc:  # noqa: BLE001
        manifest["errors"].append(f"fetch_tender failed: {type(exc).__name__}: {exc}")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest

    manifest["meta"] = {
        "name": meta.get("name"),
        "buyer": meta.get("buyer"),
        "number": meta.get("number"),
        "estValue": meta.get("estValue"),
        "currency": meta.get("currency"),
        "deadline": meta.get("deadline"),
        "procedureType": meta.get("procedureType"),
        "state": meta.get("state"),
        "url": meta.get("url"),
        "documents_count": len(meta.get("documents") or []),
    }

    for d_item in meta.get("documents") or []:
        d_name = str(d_item.get("name") or "")
        d_id = d_item.get("docId")
        doc_rec: dict[str, Any] = {"name": d_name, "doc_id": d_id, "files": []}
        manifest["documents"].append(doc_rec)
        if not d_id:
            doc_rec["files"].append({"path": None, "status": "failed", "error": "no docId"})
            continue
        raw_path = root / "raw" / f"{d_id}_{_safe_name(d_name)}"
        try:
            su = eop.signed_url(d_id)
            url = (su.get("Url") or su.get("url")) if isinstance(su, dict) else str(su)
            if not (url and str(url).startswith("http")):
                raise ValueError(f"no signed url for docId {d_id}")
            written = _download_bounded(url, raw_path, timeout, deadline)
            doc_rec["files"].append({"path": str(raw_path), "status": "downloaded", "bytes": written})
        except Exception as exc:  # noqa: BLE001
            doc_rec["files"].append({"path": str(raw_path), "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            continue
        if raw_path.suffix.lower() in _ARCHIVE_EXTS:
            names, err = _unpack_archive(raw_path, root / "unpacked" / str(d_id))
            doc_rec["files"].append(
                {"path": str(raw_path), "status": "unpacked" if not err else "failed", "error": err, "members": len(names)}
            )

    # Extract text for every downloaded + unpacked textual file.
    extracted = 0
    for src in sorted((root / "raw").glob("*")) + sorted((root / "unpacked").rglob("*")):
        if not src.is_file() or src.suffix.lower() not in _TEXTUAL_EXTS:
            continue
        rel = src.relative_to(root).as_posix()
        txt, status, err = extract_text(src)
        txt_path = root / "text" / (re.sub(r"[^0-9A-Za-zА-Яа-я_.-]", "_", rel) + ".txt")
        if status == "ok":
            txt_path.write_text(txt, encoding="utf-8")
            extracted += 1
        manifest["documents"].append(
            {
                "name": src.name,
                "doc_id": None,
                "files": [
                    {
                        "path": str(src),
                        "status": status,
                        "error": err,
                        "chars": len(txt),
                        "text_path": str(txt_path) if status == "ok" else None,
                    }
                ],
            }
        )
    manifest["text_files_extracted"] = extracted
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def _public_offers(eop: Any, tid: int) -> list[dict[str, Any]]:
    """GetPublicTenderParticipation -> [{offer_id, price_doc_id, bidder, price, lot}].

    Mirrors tenderops ``eop_prices.tender_offers`` - kept local because that
    module's ``from app import eop`` internals collide with the ERP ``app``
    package namespace when imported from the backend.
    """
    p = eop._post(
        "GetPublicTenderParticipation",
        {"tenderId": tid, "cultureId": 2, "ianaTimeZone": "Europe/Sofia"},
    )

    def walk(node: Any, lot: str = ""):
        for lot_node in node.get("Lots") or []:
            yield from walk(lot_node, lot_node.get("Name") or lot)
        for rd in node.get("Rounds") or []:
            for o in rd.get("Offers") or []:
                yield o, lot

    out = []
    for o, lot in walk(p):
        doc_id = o.get("PriceExportDocumentId")
        if doc_id:
            out.append(
                {
                    "offer_id": o.get("OfferId"),
                    "price_doc_id": doc_id,
                    "bidder": o.get("OfferName") or o.get("OrganizationName") or "",
                    "price": o.get("Price"),
                    "lot": lot or "",
                }
            )
    return out


def pull_eop_offers(
    tender_id: str | int,
    force: bool = False,
    timeout: int = 30,
    deadline: int = 300,
    max_offers: int = 25,
) -> dict[str, Any]:
    """Download the PUBLIC submitted offers for an EOP tender into the dossier store.

    CAIS publishes each bidder's price-offer ZIP (PriceExportDocumentId) once
    the opening is public. Layout::

        T<tid>/offers.json                      <- manifest (bidders, prices, files)
        T<tid>/offers/<price_doc_id>.zip        <- verbatim offer ZIP
        T<tid>/offers/<price_doc_id>/...        <- extracted members
        T<tid>/text/offer_<docid>__<name>.txt   <- extracted text (dossier readers see it)

    Every failure is a manifest entry - never silent. Fetch/store only: the
    costdb seed emit stays in the sanctioned harvest lane (corpus fence).
    """
    tid = _tid(tender_id)
    if not tid:
        return {"error": f"not a numeric EOP tender id: {tender_id!r}"}

    root = DOSSIER_ROOT / f"T{tid}"
    offers_path = root / "offers.json"
    if offers_path.exists() and not force:
        try:
            cached = json.loads(offers_path.read_text(encoding="utf-8"))
            if _payload_intact(root, cached, "offers"):
                foreign = _foreign_root(cached)
                cached = _localize_manifest(cached, root)
                if foreign and foreign != cached.get("root"):
                    cached["original_root"] = foreign
                cached["cached"] = True
                return cached
        except Exception:  # noqa: BLE001 — corrupt manifest falls through to re-pull
            pass

    (root / "offers").mkdir(parents=True, exist_ok=True)
    (root / "text").mkdir(exist_ok=True)

    manifest: dict[str, Any] = {
        "tender_id": f"T{tid}",
        "pulled_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "cached": False,
        "root": str(root),
        "meta": {},
        "offers": [],
        "errors": [],
    }

    try:
        eop = _eop_module()
        meta = eop.fetch_tender(int(tid)) or {}
        offers = _public_offers(eop, int(tid))
    except Exception as exc:  # noqa: BLE001
        manifest["errors"].append(f"fetch failed: {type(exc).__name__}: {exc}")
        offers_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest

    manifest["meta"] = {
        "name": meta.get("name"),
        "buyer": meta.get("buyer"),
        "number": meta.get("number"),
        "offers_count": len(offers),
    }

    import zipfile as _zf

    for o in offers[:max_offers]:
        rec: dict[str, Any] = {
            "price_doc_id": o["price_doc_id"],
            "offer_id": o.get("offer_id"),
            "bidder": o.get("bidder") or "",
            "price": o.get("price"),
            "lot": o.get("lot") or "",
            "status": "pending",
        }
        manifest["offers"].append(rec)
        zpath = root / "offers" / f"{o['price_doc_id']}.zip"
        xdir = root / "offers" / str(o["price_doc_id"])
        try:
            if force or not zpath.exists():
                su = eop.signed_url(o["price_doc_id"])
                url = (su.get("Url") or su.get("url")) if isinstance(su, dict) else str(su)
                if not (url and str(url).startswith("http")):
                    raise ValueError(f"no signed url for offer doc {o['price_doc_id']}")
                time.sleep(0.4)  # politeness between CAIS downloads
                _download_bounded(url, zpath, timeout, deadline)
            rec["zip"] = str(zpath)
            rec["zip_bytes"] = zpath.stat().st_size

            # Same extraction rules as the harvest lane (tenderops eop_prices).
            import eop_prices  # tenderops/app — on sys.path via _eop_module()

            members = eop_prices._extract_offer_zip(zpath, xdir)
            if not members and not _zf.is_zipfile(zpath):
                members = [zpath]  # single-file offer, not a ZIP
            rec["files"] = [{"path": str(p), "name": p.name} for p in members]

            texts = []
            for p in members:
                if p.suffix.lower() not in _TEXTUAL_EXTS:
                    continue
                txt, status, err = extract_text(p)
                if status != "ok":
                    continue
                safe = re.sub(
                    r"[^0-9A-Za-zА-Яа-я_.-]",
                    "_",
                    f"offer_{o['price_doc_id']}_{_safe_name(rec['bidder'])}__{p.name}",
                )
                tp = root / "text" / f"{safe}.txt"
                tp.write_text(txt, encoding="utf-8")
                texts.append({"file": p.name, "chars": len(txt), "text_path": str(tp)})
            rec["texts"] = texts
            rec["status"] = "downloaded"
        except Exception as exc:  # noqa: BLE001
            rec["status"] = "failed"
            rec["error"] = f"{type(exc).__name__}: {exc}"

    offers_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


# Canonical doc types a submitted bid should contain (mirrors DOCREQ keys
# plus the price offer itself). Matched against offer member filenames -
# specific stems first so "Анализи на единични цени" is analizi, not price.
_OFFER_DOC_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("analizi", ("анализ", "analiz", "единични цени", "unit price")),
    ("kss", ("ксс", "сметк", "kss", "quantity")),
    ("lineen", ("линеен", "календарен", "график", "плг", "lineen", "schedule")),
    ("rabotna_raka", ("работна ръка", "работната ръка", "rabotna", "labour", "labor")),
    ("mehanizacia", ("механизац", "машини", "mechan", "machinery", "механизация")),
    ("tehnichesko", ("техническ", "концепц", "technical", "образец 1", "обрасец 1")),
    ("declaration", ("декларац", "съгласие", "declaration", "съгласуване")),
    ("price_offer", ("ценово предложение", "ценова оферта", "price offer", "предлагана цена", "обща цена")),
)

_OFFER_CORE_TYPES = ("price_offer", "analizi", "kss")


def _offer_doc_types(filename: str) -> set[str]:
    low = filename.lower()
    return {dt for dt, stems in _OFFER_DOC_PATTERNS if any(s in low for s in stems)}


def _price_variants(price: Any) -> set[str]:
    """Renderings a bid price may take inside BG documents."""
    try:
        p = float(str(price).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return set()
    us = f"{p:,.2f}"  # 277,987.90
    bg = us.replace(",", " ").replace(".", ",")  # 277 987,90
    return {f"{p:.2f}", us, bg, f"{int(round(p))}"} - {"0", "0.00"}


def evaluate_bid_offers(tender_id: str | int) -> dict[str, Any]:
    """Deterministic bid-quality evaluation over pulled public offers.

    Reads ``offers.json`` + the extracted ``offer_*.txt`` texts and returns a
    structured per-bidder comparison: doc-type coverage, price presence in
    the bid's own documents, price vs budget cap, and flags. No LLM - the
    chat model narrates this substrate; every signal is reproducible.
    """
    tid = _tid(tender_id)
    if not tid:
        return {"error": f"not a numeric EOP tender id: {tender_id!r}"}
    root = DOSSIER_ROOT / f"T{tid}"
    offers_path = root / "offers.json"
    if not offers_path.exists():
        return {
            "tender_id": f"T{tid}",
            "error": "no offers pulled",
            "hint": "Извикай pull_eop_offers(tender_id) първо — тегли подадените оферти от ЦАИС.",
        }
    try:
        manifest = json.loads(offers_path.read_text(encoding="utf-8"))
        if isinstance(manifest, dict):
            manifest = _localize_manifest(manifest, root)
    except Exception as exc:  # noqa: BLE001
        return {"tender_id": f"T{tid}", "error": f"corrupt offers.json: {exc}"}

    # Budget cap: dossier manifest first, live fetch as fallback.
    cap = None
    currency = None
    dossier = load_dossier(tid) or {}
    meta = (dossier.get("meta") or {})
    try:
        cap = float(meta.get("estValue")) if meta.get("estValue") is not None else None
        currency = meta.get("currency")
    except (TypeError, ValueError):
        cap = None
    if cap is None:
        try:
            eop = _eop_module()
            live = eop.fetch_tender(int(tid)) or {}
            cap = float(live.get("estValue")) if live.get("estValue") is not None else None
            currency = currency or live.get("currency")
        except Exception:  # noqa: BLE001
            pass

    rows = []
    for rec in manifest.get("offers") or []:
        if rec.get("status") != "downloaded":
            continue
        names = [f.get("name") or "" for f in rec.get("files") or []]
        present: set[str] = set()
        for n in names:
            present |= _offer_doc_types(n)
        # text files carry the same names with offer_<docid>__ prefix
        text_bodies = []
        total_chars = 0
        for t in rec.get("texts") or []:
            tp = Path(t.get("text_path") or "")
            try:
                body = tp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            text_bodies.append(body)
            total_chars += len(body)
        combined = "\n".join(text_bodies)
        variants = _price_variants(rec.get("price"))
        price_in_docs = None
        if variants and combined:
            low = combined.lower()
            price_in_docs = any(v.lower() in low for v in variants)
        flags = []
        missing_core = [d for d in _OFFER_CORE_TYPES if d not in present]
        if missing_core:
            flags.append("missing:" + ",".join(missing_core))
        if not rec.get("texts"):
            flags.append("no_extracted_text")
        elif total_chars < 2000:
            flags.append("thin_text")
        if price_in_docs is False:
            flags.append("price_not_in_docs")
        pct = round(rec["price"] / cap * 100, 1) if (cap and rec.get("price")) else None
        if pct is not None and pct > 100:
            flags.append("over_budget_cap")
        rows.append(
            {
                "bidder": rec.get("bidder") or "",
                "price": rec.get("price"),
                "price_doc_id": rec.get("price_doc_id"),
                "pct_of_cap": pct,
                "n_files": len(names),
                "text_chars": total_chars,
                "doc_types_present": sorted(present),
                "doc_types_missing": sorted(set(dt for dt, _ in _OFFER_DOC_PATTERNS) - present),
                "price_in_docs": price_in_docs,
                "flags": flags,
            }
        )

    priced = [r for r in rows if isinstance(r.get("price"), (int, float))]
    prices = [r["price"] for r in priced]
    ranking = sorted(rows, key=lambda r: (r.get("price") is None, r.get("price") or 0))
    for i, r in enumerate(ranking, 1):
        r["rank"] = i

    summary = {
        "tender_id": f"T{tid}",
        "scope": "public price-export offer ZIPs only — пълните технически предложения може да не са публични",
        "budget_cap": cap,
        "currency": currency,
        "n_offers": len(rows),
        "price_min": min(prices) if prices else None,
        "price_max": max(prices) if prices else None,
        "price_spread_pct": (
            round((max(prices) - min(prices)) / min(prices) * 100, 1) if len(prices) > 1 and min(prices) else None
        ),
        "bidders": rows,
    }
    return summary


def load_dossier(tender_id: str | int) -> dict[str, Any] | None:
    tid = _tid(tender_id)
    mp = DOSSIER_ROOT / f"T{tid}" / "dossier.json"
    if not mp.exists():
        return None
    try:
        raw = json.loads(mp.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return raw
        foreign = _foreign_root(raw)
        localized = _localize_manifest(raw, mp.parent)
        if foreign and foreign != localized.get("root"):
            localized["original_root"] = foreign
        return localized
    except Exception:  # noqa: BLE001
        return None


# ── Dossier read/search ──────────────────────────────────────────────────────


def _dossier_text_files(tid: str) -> list[Path]:
    tdir = DOSSIER_ROOT / f"T{tid}" / "text"
    return sorted(tdir.glob("*.txt")) if tdir.is_dir() else []


def read_dossier_document(
    tender_id: str | int,
    doc_query: str | None = None,
    keyword: str | None = None,
    max_hits: int = 8,
) -> dict[str, Any]:
    """Read excerpts from the pulled dossier — all formats, incl. archive contents."""
    tid = _tid(tender_id)
    files = _dossier_text_files(tid)
    if not files:
        return {
            "tender_id": f"T{tid}",
            "documents_matched": 0,
            "documents": [],
            "hint": "Досието не е изтеглено — извикай pull_eop_dossier първо.",
        }

    dq = (doc_query or "").strip().lower()
    kw = (keyword or "").strip()
    matched: list[dict[str, Any]] = []
    for fp in files:
        if dq and dq not in fp.name.lower():
            continue
        try:
            txt = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        excerpts: list[str] = []
        if kw:
            for m in re.finditer(re.escape(kw), txt, re.I):
                s = max(0, m.start() - 180)
                e = min(len(txt), m.end() + _MAX_EXCERPT)
                excerpts.append(re.sub(r"\s+", " ", txt[s:e]).strip())
                if len(excerpts) >= max_hits:
                    break
        else:
            excerpts.append(re.sub(r"\s+", " ", txt[:3500]).strip())
        matched.append({"file": fp.name.removesuffix(".txt"), "chars": len(txt), "excerpts": excerpts})

    return {
        "tender_id": f"T{tid}",
        "doc_query": doc_query,
        "keyword": keyword,
        "documents_matched": len(matched),
        "documents": matched[:12],
        "dossier_files": len(files),
    }


# ── Persistent tender notebook ───────────────────────────────────────────────


def tender_note(tender_id: str | int, op: str = "read", text: str | None = None) -> dict[str, Any]:
    """Persistent consultant notebook per tender — survives sessions.

    Lives at eop_dossiers/T<tid>/tender_notes.md. ``op``:
      read   -> return the whole notebook (empty string if none)
      append -> append a timestamped entry (text required)
      list   -> list tender dirs that have notebooks
    """
    op_l = (op or "read").strip().lower()
    if op_l == "list":
        out = []
        if DOSSIER_ROOT.is_dir():
            for d in sorted(DOSSIER_ROOT.iterdir()):
                np_ = d / "tender_notes.md"
                if np_.exists():
                    out.append({"tender_id": d.name, "notes_path": str(np_), "bytes": np_.stat().st_size})
        return {"notebooks": out, "count": len(out)}

    tid = _tid(tender_id)
    if not tid:
        return {"error": f"not a numeric EOP tender id: {tender_id!r}"}
    root = DOSSIER_ROOT / f"T{tid}"
    np_ = root / "tender_notes.md"

    if op_l == "read":
        return {
            "tender_id": f"T{tid}",
            "exists": np_.exists(),
            "notes": np_.read_text(encoding="utf-8") if np_.exists() else "",
        }
    if op_l == "append":
        if not (text or "").strip():
            return {"error": "append needs non-empty text"}
        root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        with np_.open("a", encoding="utf-8") as fh:
            fh.write(f"\n## {stamp}\n{text.strip()}\n")
        return {"tender_id": f"T{tid}", "appended": True, "notes_path": str(np_)}
    return {"error": f"unknown op {op!r} — use read|append|list"}


# ── History: the harvested offers corpus ─────────────────────────────────────


def search_eop_history(query: str | None = None, limit: int = 15) -> dict[str, Any]:
    """Search the harvested EOP offer dumps — real bidders' submitted documents.

    Sources: tenderops/data/eop_dump_*/offer_files/<docId>/ + extracted/ +
    emt_manifest.json (tender_id→doc_id→bidder→extracted bill/analysis paths).
    """
    hits: list[dict[str, Any]] = []
    q = (query or "").strip().lower()
    q_terms = [t for t in re.split(r"\s+", q) if t]

    # 1. emt_manifest — bidder/tender/doc_id map
    manifest_path = _TENDEROPS_DATA / "emt_manifest.json"
    if manifest_path.exists():
        try:
            for rec in json.loads(manifest_path.read_text(encoding="utf-8")):
                files = list(rec.get("analyses") or []) + list(rec.get("bills") or [])
                blob = " ".join([str(rec.get("tender_id")), str(rec.get("doc_id")), str(rec.get("bidder") or ""), *files]).lower()
                if q_terms and not all(t in blob for t in q_terms):
                    continue
                hits.append(
                    {
                        "tender_id": rec.get("tender_id"),
                        "doc_id": rec.get("doc_id"),
                        "bidder": rec.get("bidder"),
                        "analyses": [str(f) for f in (rec.get("analyses") or [])][:4],
                        "bills": [str(f) for f in (rec.get("bills") or [])][:6],
                        "source": "emt_manifest",
                    }
                )
                if len(hits) >= limit:
                    break
        except Exception:  # noqa: BLE001
            logger.debug("emt_manifest scan failed", exc_info=True)

    # 2. offer_files dirs — file names carry the offer's structure
    if len(hits) < limit:
        for dump in sorted(_TENDEROPS_DATA.glob(_DUMP_GLOB)):
            of_dir = dump / "offer_files"
            if not of_dir.is_dir():
                continue
            for ddir in sorted(of_dir.iterdir()):
                if len(hits) >= limit:
                    break
                if not ddir.is_dir():
                    continue
                try:
                    names = [f.name for f in ddir.rglob("*") if f.is_file()]
                except OSError:
                    continue
                blob = " ".join(names).lower()
                if q_terms and not all(t in blob for t in q_terms):
                    continue
                hits.append(
                    {
                        "tender_id": None,
                        "doc_id": ddir.name,
                        "bidder": None,
                        "files": names[:10],
                        "files_total": len(names),
                        "source": f"{dump.name}/offer_files",
                    }
                )

    return {
        "query": query,
        "hits": hits[:limit],
        "hits_count": len(hits[:limit]),
        "hint": "Файловете са реални подадени оферти — отваряй ги по пътя или с extract_text.",
    }


# ── obshtestveniporachki.bg market intelligence ─────────────────────────────
#
# Public read API (measured 2026-10-27, no auth):
#   GET {BASE}/entities/<Entity>?<field>=<value>&limit=&skip=&sort=
# Entities: TopEntity (buyer/supplier rankings by year), BigContract
# (individual awarded contracts incl. eop_id + ted_reference), TedNotice
# (TED award notices w/ winners+cpv), ProcurementFact (year×procedure×sector
# aggregates). Base44 app id is stable; values in BGN.

OBP_BASE = "https://obshtestveniporachki.bg/api/apps/6a6b27c95c41ad5238642374"

_OBP_ENTITIES = {"TopEntity", "BigContract", "TedNotice", "ProcurementFact", "DataReport"}


def obp_query(
    entity: str,
    filters: dict[str, Any] | None = None,
    sort: str | None = None,
    limit: int = 25,
    skip: int = 0,
    timeout: int = 20,
) -> dict[str, Any]:
    """Query the public obshtestveniporachki.bg entity API.

    Field filters are plain query params (measured: ?kind=buyer&year=2025).
    Returns {"entity", "count", "rows", "error?"} — errors explicit, never silent.
    """
    if entity not in _OBP_ENTITIES:
        return {"entity": entity, "count": 0, "rows": [], "error": f"unknown entity — one of {sorted(_OBP_ENTITIES)}"}
    try:
        import urllib.parse
        import urllib.request as _ureq

        params: dict[str, Any] = dict(filters or {})
        params["limit"] = max(1, min(int(limit), 500))
        if skip:
            params["skip"] = int(skip)
        if sort:
            params["sort"] = sort
        url = f"{OBP_BASE}/entities/{entity}?{urllib.parse.urlencode(params)}"
        req = _ureq.Request(url, headers={"User-Agent": "tenderops/1.0", "Accept": "application/json"})
        data = json.loads(_ureq.urlopen(req, timeout=timeout).read())
        rows = data if isinstance(data, list) else (data.get("results") or data.get("data") or [])
        return {"entity": entity, "count": len(rows), "rows": rows, "url": url}
    except Exception as exc:  # noqa: BLE001
        return {"entity": entity, "count": 0, "rows": [], "error": f"{type(exc).__name__}: {exc}"}


def market_intel(
    action: str,
    filters: dict[str, Any] | None = None,
    year: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Market intelligence over the public procurement-analytics API.

    actions:
      top_buyers      -> TopEntity kind=buyer, sorted by total_value desc
      top_suppliers   -> TopEntity kind=supplier, sorted by total_value desc
      contracts       -> BigContract, any field filter (contracting_authority,
                         supplier, supplier_eik, buyer_eik, year, region,
                         sector, procedure, municipality, eop_id, ted_reference)
      ted_notices     -> TedNotice, filters (buyer, ted_reference, notice_type,
                         cpv, year via publication_date prefix)
      facts           -> ProcurementFact aggregates (year, sector, procedure, region)
      entity_history  -> all BigContracts for one supplier name/EIK (who they
                         win from, how much, where)
    """
    a = (action or "").strip().lower()
    f = dict(filters or {})
    if year and "year" not in f:
        f["year"] = year

    if a == "top_buyers":
        f["kind"] = "buyer"
        return {"action": a, **obp_query("TopEntity", f, sort="-total_value", limit=limit)}
    if a == "top_suppliers":
        f["kind"] = "supplier"
        return {"action": a, **obp_query("TopEntity", f, sort="-total_value", limit=limit)}
    if a == "contracts":
        return {"action": a, **obp_query("BigContract", f, sort="-value_bgn", limit=limit)}
    if a == "ted_notices":
        return {"action": a, **obp_query("TedNotice", f, sort="-publication_date", limit=limit)}
    if a == "facts":
        return {"action": a, **obp_query("ProcurementFact", f, limit=limit)}
    if a == "entity_history":
        # supplier name or EIK -> every contract they won
        name = f.pop("supplier", None) or f.pop("name", None)
        eik = f.pop("supplier_eik", None) or f.pop("eik", None)
        if not (name or eik):
            return {"action": a, "error": "entity_history needs supplier (name) or supplier_eik"}
        rows: list[dict[str, Any]] = []
        for field, val in (("supplier_eik", eik), ("supplier", name)):
            if not val:
                continue
            res = obp_query("BigContract", {**f, field: val}, sort="-award_date", limit=min(limit, 200))
            if res.get("error"):
                return {"action": a, **res}
            for r in res["rows"]:
                if r not in rows:
                    rows.append(r)
        total = sum(float(r.get("value_bgn") or 0) for r in rows)
        return {
            "action": a,
            "entity": "BigContract",
            "count": len(rows),
            "total_value_bgn": round(total, 2),
            "rows": rows[:limit],
        }
    return {"action": action, "error": f"unknown action {action!r} — use top_buyers|top_suppliers|contracts|ted_notices|facts|entity_history"}


# ── Per-document requirement checklists (the audit sheet) ────────────────────

DOCREQ: dict[str, dict[str, Any]] = {
    "kss": {
        "label": "Образец 2.1 — Количествено-стойностна сметка (КСС)",
        "must": [
            "Колони: № | Описание на СМР | Ед. мярка | Количество | Ед. цена (евро) | Общо (евро)",
            "Всяка позиция от КСС на възложителя — без добавени/изпуснати редове",
            "Ед. цена > 0 на всяка измерваема позиция (празна цена = отстраняване)",
            "Живи формули =ROUND(D*E,2) по ред и =SUM(...) по тотали — без хардкоднати суми",
            "ОБЩО СМР без ДДС → НЕПРЕДВИДЕНИ % → ОБЩО с непредвидени → ДДС 20% → ОБЩО с ДДС",
            "Офертата без ДДС <= прогнозна стойност на възложителя",
        ],
        "trap": "Нулева/празна цена, липсваща позиция, счупена формула или превишен таван = отстраняване.",
    },
    "analizi": {
        "label": "Анализи на единичните цени",
        "must": [
            "По един анализ за всяка позиция от КСС",
            "Ред 'Норма: <шифър>' — СЕК/УСН/ТНС за работа от книгите, ФА-* само за работа извън СЕК",
            "Ресурси: Труд / Материали / Механизация с мярка, кол-во, коеф., ед. цена, сума",
            "Стълбичка: Директни разходи → ТСР → ДРТ → ДРМ → РЗО → Себестойност → Печалба → Ед. цена без ДДС",
            "Показателите <= таваните от договора (ДРТ%, ДРМ%, ДСР%, Печалба%, часова ставка)",
            "Ед. цена по анализа == Ед. цена в КСС до стотинка",
        ],
        "trap": "СЕК работа с фирмена норма (или обратно), показател над таван, разминаване с КСС = отстраняване/оспорване.",
    },
    "lineen": {
        "label": "Линеен календарен график",
        "must": [
            "Всички позиции от КСС разположени във времето (100% покритие)",
            "Срок <= макс. календарни дни от документацията",
            "Акт 2/2а в началото → Акт 15 в края; Акт 14 при груб строеж",
            "Резерв за лошо време (~5%) след последния работен ден, преди изпитванията",
            "Работен ден 8 ч.; ч.дни = норма ч.ч. × кол-во ÷ 8; бр. дни = ч.дни ÷ работници",
            "Изпитвания и предаване в края; дати/месеци реални и съгласувани с диаграмите",
        ],
        "trap": "Срок над макс, липсваща позиция, липсващ акт, противоречие с диаграмите = отстраняване.",
    },
    "rabotna_raka": {
        "label": "Диаграма на работната ръка",
        "must": [
            "Ред за всеки ден от срока (Ден 1 ÷ Ден N)",
            "ИТР тройка всеки ден: Технически ръководител, Експерт по контрол на качеството, ДЛБЗ",
            "ОБЩО = сбор на колоните; ч.ч./ден = ОБЩО × 8; натрупани ч.ч. растат",
            "Дневните стойности = ред 'РАБ-ОБЩО' на линейния график, ден по ден",
        ],
        "trap": "Разминаване с линейния график за който и да е ден = вътрешно противоречие.",
    },
    "mehanizacia": {
        "label": "Диаграма на механизацията",
        "must": [
            "Ред за всеки ден; колона за всеки вид машина по брой",
            "Дневните бройки = редовете МЕХ-* на линейния график",
            "ПИК и ОБЩО МАШИНОСМЕНИ тотали в края",
        ],
        "trap": "Машина в диаграмата без съответна механизация в анализите/линеения график.",
    },
    "tehnichesko": {
        "label": "Техническо предложение (Образец 1 / Концепция)",
        "must": [
            "Организация на проектирането (ако е предмет) — етапи, последователност, институции",
            "Подготовка на строителната площадка — временно строителство, складиране, ЗБУТ/пожарна, комуникация с възложителя",
            "Технология на СМР по основните дейности + механизация + работни звена (състав, квалификация, задължения)",
            "Мерки за контрол на качеството — всяка със същност, обхват, отговорник, контролиращ, очакван ефект",
            "Въвеждане в експлоатация — предаване с Акт 15",
            "Гаранционна поддръжка — превантивен мониторинг, регистър на дефекти, комуникация",
            "БОНУСИ (ако методиката ги дава): аварийни мерки +10, рискова система +10, социално напрежение +10",
        ],
        "trap": "Липса на задължителен елемент, паразитен текст от друга процедура, вътрешно противоречие = отстраняване.",
    },
}


def tender_requirements_checklist(doc_type: str | None = None) -> dict[str, Any]:
    """Deterministic 'what must X contain' sheet for auditing generated/submitted docs."""
    key = (doc_type or "").strip().lower()
    aliases = {
        "ксс": "kss", "образец 2.1": "kss", "сметка": "kss",
        "анализ": "analizi", "анализи": "analizi", "цени": "analizi",
        "линеен": "lineen", "график": "lineen", "лкг": "lineen",
        "работна ръка": "rabotna_raka", "ръка": "rabotna_raka", "хора": "rabotna_raka",
        "механизация": "mehanizacia", "машини": "mehanizacia",
        "техническо": "tehnichesko", "предложение": "tehnichesko", "концепция": "tehnichesko", "образец 1": "tehnichesko",
    }
    k = key if key in DOCREQ else aliases.get(key)
    if k:
        return {"doc_type": k, **DOCREQ[k]}
    return {
        "doc_type": "all",
        "available": sorted(DOCREQ),
        "files_expected": ["КСС.xlsx", "анализни_цени.xlsx", "Линеен календарен график.xlsx", "Диаграма на работната ръка.xlsx", "диаграма на механизацията.xlsx"],
        "all_checklists": DOCREQ,
    }
