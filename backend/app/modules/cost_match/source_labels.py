# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Shared provenance display label for harvest-source filenames.

``55233132__Анализи оп1(55013820).xlsx`` -> ``55233132 · 55013820`` — the
drawer shows ``doc_id · file_id``; the raw filename stays in the tooltip
for audit. One implementation shared by the corpus lane
(``boq.price_evidence``) and the precedent lane
(``norm_expansion.gaudi_analysis``) so every emitter labels the same way
and a new surface cannot reshow the raw harvest filename by omission.
"""
from __future__ import annotations

import re
from typing import Any

# ``{doc_id}__...({file_id}).xlsx`` — the digits are the only signal;
# sheet words are noise.
_SOURCE_FILE_RE = re.compile(r"^\s*(\d{4,})__?.*?\((\d{4,})\)[^)]*$")

# The tender's public id, wherever provenance strings hide it:
# ``T324942_Цена_(OF1478827)__…`` / ``00774-2026-0043_Цена_(OF2734423)__…``
# -> ``1478827`` / ``2734423``. Document and attachment ids are NOT tender
# ids — when no OF marker exists the honest answer is None, never a guess.
# Tender markers the harvest filenames use: ``(OF2734423)`` (обявление)
# and ``T550677_`` (досие/търг) — the same shapes ``kcc_universal._tender_id``
# derives catalog names from. Leftmost marker wins, matching its
# first-digit-run convention. ``(``/``)``/``_`` are non-digit so
# ``OF276328__…`` (unclosed paren) still resolves.
_TENDER_OF_RE = re.compile(
    r"\b(?:OF|T)\s*[№:#.-]?\s*(\d{4,})(?![\d.])", re.IGNORECASE
)
_BARE_ID_RE = re.compile(r"^\s*(?:(?:OF|T)\s*[№:#.-]?)?\s*(\d{4,})\s*$", re.IGNORECASE)

# Canonical ``source_obj`` shape written by the precedent/offer importers:
# ``"{tender_id} | {bidder}"`` / ``"{tender_id} | {date}"`` — the first
# pipe-delimited segment IS the tender's public id. Document and
# attachment ids never appear in this position; a leading digit-run
# followed by ``|`` is authoritative, not a guess.
_SOURCE_OBJ_LEAD_RE = re.compile(r"^\s*(\d{4,})\s*\|")


def extract_tender_id(*values: Any) -> str | None:
    """Resolve a tender id from provenance strings; digits or None.

    Scans each value in order: a bare/``OF``/``T``-prefixed id is honoured
    directly (``"548821"``, ``"OF2734423"``, ``"T550677"``), then the
    canonical ``"{tender_id} | ..."`` source_obj convention (the first
    segment is the tender's public id by import law), then the leftmost
    ``OF<digits>``/``T<digits>`` marker anywhere inside a longer
    string (harvest filenames, origin notes). ``doc·file``
    attachment ids are not tender ids — they yield None rather than a
    fabricated identifier.
    """
    for v in values:
        s = str(v or "").strip()
        if not s:
            continue
        m = _BARE_ID_RE.match(s)
        if m:
            return m.group(1)
        m = _SOURCE_OBJ_LEAD_RE.match(s)
        if m:
            return m.group(1)
        m = _TENDER_OF_RE.search(s)
        if m:
            return m.group(1)
    return None


def clean_source_label(value: Any) -> str | None:
    """``55233132__Анализи оп1(55013820).xlsx`` -> ``55233132 · 55013820``.

    ``{doc}__...`` shapes with no bracketed file id collapse to the bare
    doc id; anything that does not match the analysis-filename shape is
    returned stripped but unchanged - provenance is never guessed at.
    """
    s = str(value or "").strip()
    if not s:
        return None
    m = _SOURCE_FILE_RE.match(s)
    if m:
        return f"{m.group(1)} · {m.group(2)}"
    m = re.match(r"^\s*(\d{4,})__", s)
    if m:
        return m.group(1)
    return re.sub(r"\.(?:xlsx?|xlsm|csv)$", "", s, flags=re.IGNORECASE) or s
