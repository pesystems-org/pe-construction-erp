# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Who bid a corpus row - company identity for tender offers.

A tender-offer row is one company's price. The company is provable in
exactly three ways, in this order:

* the row says so itself (``source_record.bidder``, or the feed's
  ``Tender N '...' — offer <bidder>, bid X`` note);
* the row names the OFFER it came from - an EOP offer id (``sr.offer_id``,
  an ``eop:<tender>:offer:<id>`` ref, an ``(OF<id>)`` filename marker);
* the row's source filename leads with the OFFER DOCUMENT id
  (``<doc_id>__name(<file_id>).xls``, ``<tender>__<doc_id>__name``,
  ``T<tender>_<doc_id>_name``).

Offer and document ids resolve through the participation records the EOP
harvests left on disk - one ``id -> bidder`` index over every lane's
manifest. A row that proves only WHICH TENDER it came from names nobody:
several companies bid one tender, and handing the row to any of them is
fabricated provenance (measured 2026-11-11: the tender-level fallback had
attributed 2,750 rows, 2,674 of them on tenders with more than one known
bidder). A bracketed ``(file_id)`` is the buyer's template document, shared
by every bidder's upload - never an anchor either.

One implementation shared by the drawer (``boq.price_evidence``) and the
signature index (``v2_adapter``), so the company a row is shown under and
the company it votes under cannot disagree.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parents[5]
# Same roots, same env overrides as ``boq.eop_dossier`` - the harvested
# history lives in one place whoever reads it.
_TENDEROPS_DATA = Path(
    (os.environ.get("EOP_DATA_ROOT") or "").strip() or _REPO / "tenderops" / "data"
)
_DOSSIER_ROOT = Path(
    (os.environ.get("EOP_DOSSIER_ROOT") or "").strip() or _TENDEROPS_DATA / "eop_dossiers"
)
_HARVEST_DATA = _REPO / "erp-data"

# The EOP feed's own note: tender id, title, bidder, bid total.
ORIGIN_NOTE_RE = re.compile(
    r"Tender\s+(\d+)\s+'([^']*)'\s*—\s*offer\s*(.*?),\s*bid\s*([\d.,]+)",
    re.IGNORECASE,
)
_EOP_OFFER_RE = re.compile(r"eop:\d+:offer:(\d+)")
_OF_MARKER_RE = re.compile(r"\bOF(\d{6,8})(?!\d)")
# The offer document id only where the harvest naming puts it: leading the
# name, or right after the tender id that leads it.
_DOC_ANCHOR_RES = (
    re.compile(r"^\s*(\d{7,9})(?!\d)"),
    re.compile(r"^\s*T?\d{5,7}_+(\d{7,9})(?!\d)"),
)

_QUOTES_RE = re.compile(r"[\"'`´«»“”„‟‘’]")
_DASH_RE = re.compile(r"\s*[-–—]\s*")
_SPACE_RE = re.compile(r"\s+")


@lru_cache(maxsize=8192)
def bidder_key(name: str | None) -> str:
    """Identity key of a company name: spelling noise folded, nothing else.

    Case, quote style, dash spacing and runs of blanks are how one company
    gets written three ways across EOP exports. The legal form and every
    other word stay: ``ХИДРОСТРОЙ АД`` and ``ХИДРОСТРОЙ - БГ 63 ЕООД`` are
    different companies and must never share a key.
    """
    s = unicodedata.normalize("NFKC", str(name or "")).casefold()
    s = _QUOTES_RE.sub(" ", s)
    s = _DASH_RE.sub("-", s)
    return _SPACE_RE.sub(" ", s).strip(" .,;")


_participation_cache: tuple[dict[str, str], dict[str, str]] | None = None


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - absent/corrupt manifest: attribution degrades, never blocks
        return None


def _participation() -> tuple[dict[str, str], dict[str, str]]:
    """``(offer document id -> bidder, offer id -> bidder)`` from disk.

    Every EOP harvest lane wrote its own record of who submitted what; the
    union is the only place an unnamed row's company can be proven. First
    record wins - the lanes restate the same EOP participation tree
    (measured: 5,946 document ids appear in more than one lane, none under
    two different bidders).
    """
    global _participation_cache
    if _participation_cache is not None:
        return _participation_cache
    docs: dict[str, str] = {}
    offers: dict[str, str] = {}

    def _seat(doc: Any, offer: Any, bidder: Any) -> None:
        name = str(bidder or "").strip()
        if not name:
            return
        for table, raw in ((docs, doc), (offers, offer)):
            ident = str(raw or "").strip()
            if ident and ident not in ("0", "None"):
                table.setdefault(ident, name)

    def _records(path: Path) -> list[dict]:
        data = _read(path)
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    for path in (
        _TENDEROPS_DATA / "emt_manifest.json",
        *sorted(_TENDEROPS_DATA.glob("eop_dump*/extracted_manifest.json")),
        *sorted(_TENDEROPS_DATA.glob("eop_dump*/offer_zips_report.json")),
    ):
        for rec in _records(path):
            _seat(rec.get("doc_id"), None, rec.get("bidder"))
    for path in sorted(_TENDEROPS_DATA.glob("eop_dump*/participation_scan.json")):
        for rec in _records(path):
            for offer in rec.get("offers") or []:
                if isinstance(offer, dict):
                    _seat(offer.get("price_doc_id"), offer.get("offer_id"), offer.get("bidder"))
    for path in (
        *sorted(_DOSSIER_ROOT.glob("T*/offers.json")),
        *sorted((_HARVEST_DATA / "hidrostroy_6m_harvest" / "tenders").glob("*/tender_meta.json")),
    ):
        data = _read(path)
        for offer in (data.get("offers") or []) if isinstance(data, dict) else []:
            if isinstance(offer, dict):
                _seat(
                    offer.get("price_doc_id"),
                    offer.get("offer_id"),
                    offer.get("bidder") or offer.get("organization"),
                )
    for rec in _records(_HARVEST_DATA / "top_players_harvest" / "players_manifest.json"):
        for bundle in rec.get("zips") or []:
            if isinstance(bundle, dict):
                _seat(bundle.get("doc_id"), None, bundle.get("offer"))
    _participation_cache = (docs, offers)
    return _participation_cache


def resolve_bidder(meta: dict[str, Any] | None) -> str | None:
    """The company that bid one corpus row, from its metadata - or None.

    ``meta`` is the row's ``oe_costs_item.metadata`` (or just its
    ``source_record`` / ``origin_ref`` / ``origin_note`` keys). Returns the
    name as recorded; :func:`bidder_key` folds it for comparison.
    """
    if not meta:
        return None
    sr = meta.get("source_record")
    if isinstance(sr, str):
        try:
            sr = json.loads(sr)
        except ValueError:
            sr = None
    if not isinstance(sr, dict):
        sr = {}
    name = str(sr.get("bidder") or "").strip()
    if name:
        return name
    ref = str(meta.get("origin_ref") or "")
    note = str(meta.get("origin_note") or sr.get("note") or "")
    m = ORIGIN_NOTE_RE.search(note)
    if m and m.group(3).strip():
        return m.group(3).strip()

    docs, offers = _participation()
    declared = [str(sr.get("offer_id") or "").strip()]
    m = _EOP_OFFER_RE.search(ref) or _EOP_OFFER_RE.search(str(sr.get("ref") or ""))
    if m:
        declared.append(m.group(1))
    for ident in declared:
        if ident and (ident in offers or ident in docs):
            return offers.get(ident) or docs[ident]
    names = [
        str(v)
        for v in (sr.get("doc"), ref, note, sr.get("note"), sr.get("ref"), sr.get("file"))
        if v
    ]
    for text in names:
        m = _OF_MARKER_RE.search(text)
        if m and m.group(1) in offers:
            return offers[m.group(1)]
    for text in names:
        for anchor in _DOC_ANCHOR_RES:
            m = anchor.match(text)
            if m and m.group(1) in docs:
                return docs[m.group(1)]
    return None


def bidder_census(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """``[{key, name, rows}]`` for every company seated on ``rows``, largest
    first. ``name`` is the spelling the company is most often recorded under."""
    counts: Counter[str] = Counter()
    spellings: dict[str, Counter[str]] = {}
    for row in rows:
        name = (getattr(row, "meta", None) or {}).get("bidder")
        key = bidder_key(name) if name else ""
        if not key:
            continue
        counts[key] += 1
        spellings.setdefault(key, Counter())[name] += 1
    return [
        {"key": key, "name": spellings[key].most_common(1)[0][0], "rows": n}
        for key, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


__all__ = ["ORIGIN_NOTE_RE", "bidder_key", "resolve_bidder", "bidder_census"]
