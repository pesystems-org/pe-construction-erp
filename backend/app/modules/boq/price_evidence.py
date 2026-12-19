"""Price evidence — the drawer's honest two-vector payload.

One endpoint answers what the "Кандидати за цена" drawer shows:

- ``voters`` — the median participants: corpus rows the v2 veto gates
  admitted into the SAME semantic cell as the line (same work, any
  phrasing). The median is computed over these and only these.
- ``candidates`` — the closest NON-identical rows: recalled from the
  corpus but excluded by a named gate (spec conflict, different op-class,
  material not covered...). They never vote; they exist so the operator
  can pick a near neighbour by hand when the cell is empty.

Every row carries ``provenance`` — who bid it, in which tender, and
when — resolved from ``oe_costs_item.metadata`` (``source_record``,
``origin_ref``, ``origin_note``, ``work_context``) plus the local EOP
stores (``tenderops/data/emt_manifest.json`` bidder map and
``eop_dossiers/T<id>/dossier.json`` meta). No live network on the read
path: unresolved tenders surface their id and nothing is invented.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.boq.eop_dossier import DOSSIER_ROOT, _TENDEROPS_DATA
from app.modules.cost_match import v2_adapter
from app.modules.cost_match.bidders import ORIGIN_NOTE_RE as _ORIGIN_NOTE_RE
from app.modules.cost_match.bidders import bidder_key, resolve_bidder
from app.modules.cost_match.gate import VoterVerdict, gate, veto_distance
from app.modules.cost_match.index import pricing_voters
from app.modules.cost_match.match import _score
from app.modules.cost_match.price import book_median
from app.modules.cost_match.sign import sign

_CANDIDATE_LIMIT = 10
_VOTER_LIMIT = 15

# Gate veto code -> short Bulgarian label for the candidate chip. The full
# code stays on the row for audit; this is display-only.
_VETO_BG = {
    "family_mismatch": "друго семейство",
    "family_unproven": "недоказано семейство",
    "identity_unproven": "недоказана идентичност",
    "opclass_mismatch": "друг клас операции",
    "unit_mismatch": "друга мерна единица",
    "spec_conflict": "конфликт по спецификация",
    "spec_unproven": "липсва спецификация",
    "chapter_mismatch": "друг раздел",
    "op_unproven": "недоказана операция",
    "op_incompatible": "друг обхват на работата",
    "material_uncovered": "друг материал",
    "attr_conflict": "различен атрибут",
    "residual_unproven": "недоказана работа",
    "work_mismatch": "различна работа",
    "accessory_scope": "аксесорна работа",
    "kind_mismatch": "друг вид обект",
    "kind_unproven": "видът не е доказан",
    "name_mismatch": "обектът е назован различно",
    "name_unproven": "обектът не е назован",
    "non_market_source": "не е пазарна оферта",
    "other_bidder": "оферта на друга фирма",
}

# A line priced under a company pin votes only that company's offers. The
# other companies' same-work rows passed every gate - they are the closest
# non-voters there are, so they lead the candidate list.
_PIN_VETO = "other_bidder"


def _near_rank(veto: str | None) -> int:
    return -1 if veto == _PIN_VETO else veto_distance(veto)


def _position_pin(metadata: dict | None) -> dict | None:
    """The company a line's standing price was pinned to, ``{key, name}``.

    Written by the match run beside the offer it applied. Once a person
    overrides, types or rejects the price the line is no longer that
    company's suggestion and the evidence goes back to the whole market.
    """
    cm = (metadata or {}).get("cost_match") or {}
    pin = cm.get("bidder")
    if (
        isinstance(pin, dict)
        and pin.get("key")
        and cm.get("state") in ("pending_review", "confirmed")
    ):
        return pin
    return None

# The median drawer claims "пазарни оферти (ЦАИС/ЕОП)" - only rows whose
# provenance is a real tender offer may vote that median. Learned positions,
# seeds, supplier/pricelist/reference and manual rows stay visible as
# candidates but never join the offer pool. Rows without a ``source`` key
# (synthetic/registered test rows) keep legacy eligibility - the corpus
# loader stamps every real row.
_TENDER_SOURCES = frozenset(
    {"won_or_filed_tender", "hidrostroy_tender", "eop_median_v1"}
)


def _market_voter(row) -> bool:
    meta = getattr(row, "meta", None) or {}
    return "source" not in meta or meta["source"] in _TENDER_SOURCES

_EOP_REF_RE = re.compile(r"eop:(\d+)(?::offer:(\d+))?")
_DOCID_RE = re.compile(r"\((\d{5,})\)")
_LEADING_ID_RE = re.compile(r"^(\d{5,})")


def _fmt_date(value: Any) -> str | None:
    """YYYYMMDD / ISO / datetime -> YYYY-MM-DD, else None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    s = str(value).strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return s[:10] if len(s) >= 8 else s


_emt_by_doc: dict[str, dict] | None = None
_emt_by_tender: dict[str, dict] | None = None


def _emt_manifest() -> tuple[dict[str, dict], dict[str, dict]]:
    """doc_id -> rec and tender_id -> rec from the harvested-offers maps.

    Sources: the top-level ``emt_manifest.json`` plus every
    ``eop_dump_*/extracted_manifest.json`` (the per-month
    ``{tender_id, doc_id, bidder}`` harvest records).
    """
    global _emt_by_doc, _emt_by_tender
    if _emt_by_doc is not None and _emt_by_tender is not None:
        return _emt_by_doc, _emt_by_tender
    by_doc: dict[str, dict] = {}
    by_tender: dict[str, dict] = {}

    def _seat(rec: dict) -> None:
        tid = str(rec.get("tender_id") or "")
        did = str(rec.get("doc_id") or "")
        if did:
            by_doc.setdefault(did, rec)
        if tid:
            by_tender.setdefault(tid, rec)

    for path in [_TENDEROPS_DATA / "emt_manifest.json", *sorted(_TENDEROPS_DATA.glob("eop_dump_*/extracted_manifest.json"))]:
        if not path.exists():
            continue
        try:
            for rec in json.loads(path.read_text(encoding="utf-8")):
                if isinstance(rec, dict):
                    _seat(rec)
        except Exception:  # noqa: BLE001 — manifest absent/corrupt: provenance degrades, never blocks
            pass
    _emt_by_doc, _emt_by_tender = by_doc, by_tender
    return by_doc, by_tender


_notice_by_tender: dict[str, dict] | None = None


def _notice_meta(tender_id: str | None) -> dict:
    """tender_id -> notice fields from the per-month EOP notice dumps.

    ``eop_dump_*/<month><year>.json`` files are lists of CAIS notice dicts
    keyed ``tenderId`` — subject, buyerName, publicationDate,
    uniqueProcurementNumber. Loaded lazily once per process.
    """
    global _notice_by_tender
    tid = re.sub(r"\D", "", str(tender_id or ""))
    if not tid:
        return {}
    if _notice_by_tender is None:
        by: dict[str, dict] = {}
        for dump in sorted(_TENDEROPS_DATA.glob("eop_dump_*")):
            if not dump.is_dir():
                continue
            for path in sorted(dump.glob("*.json")):
                try:
                    recs = json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if not (
                    isinstance(recs, list)
                    and recs
                    and isinstance(recs[0], dict)
                    and "tenderId" in recs[0]
                ):
                    continue
                for n in recs:
                    t = str(n.get("tenderId") or "")
                    if t:
                        by.setdefault(
                            t,
                            {
                                "tender_title": n.get("subject"),
                                "buyer": n.get("buyerName"),
                                "tender_number": n.get("uniqueProcurementNumber"),
                                "publication_date": _fmt_date(n.get("publicationDate")),
                                "deadline": _fmt_date(n.get("submissionDeadline")),
                            },
                        )
        _notice_by_tender = by
    return _notice_by_tender.get(tid) or {}


_dossier_cache: dict[str, dict] = {}


def _dossier_meta(tender_id: str | None) -> dict:
    """Local dossier.json meta for a tender id (no network on read path)."""
    tid = re.sub(r"\D", "", str(tender_id or ""))
    if not tid:
        return {}
    if tid in _dossier_cache:
        return _dossier_cache[tid]
    meta: dict[str, Any] = {}
    path = DOSSIER_ROOT / f"T{tid}" / "dossier.json"
    if path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            m = doc.get("meta") or {}
            meta = {
                "tender_title": m.get("name"),
                "buyer": m.get("buyer"),
                "tender_number": m.get("number"),
                "deadline": m.get("deadline"),
                "tender_url": m.get("url"),
            }
        except Exception:  # noqa: BLE001
            pass
    _dossier_cache[tid] = meta
    return meta


def _provenance(item: dict[str, Any] | None) -> dict[str, Any]:
    """Flatten one oe_costs_item row's metadata into display provenance."""
    prov: dict[str, Any] = {}
    if not item:
        return prov
    meta = item.get("meta") or {}
    sr = meta.get("source_record") if isinstance(meta.get("source_record"), dict) else {}

    origin_ref = meta.get("origin_ref") or sr.get("ref") or ""
    prov["origin_ref"] = origin_ref or None
    prov["source_kind"] = meta.get("origin_kind") or item.get("source")

    # One resolver decides whose offer a row is - the same one the index
    # seats voters under, so the company shown and the company that votes
    # cannot disagree. A row that proves only its tender names nobody.
    bidder = resolve_bidder(meta)
    buyer = sr.get("buyer")
    tender_id = None
    tender_title = None
    bid_total = sr.get("bid_total")
    offer_id = sr.get("offer_id") or sr.get("doc_id")

    m = _EOP_REF_RE.search(str(origin_ref))
    if m:
        # ``eop:0`` is the unresolved placeholder the feed writes when the
        # tender id was never parsed - a truthy "0" must not block the real
        # ids the note carries.
        if m.group(1) and int(m.group(1)) > 0:
            tender_id = m.group(1)
        if m.group(2) and int(m.group(2) or 0) > 0 and not offer_id:
            offer_id = m.group(2)

    note = str(meta.get("origin_note") or sr.get("note") or "")
    m = _ORIGIN_NOTE_RE.search(note)
    if m:
        tender_id = tender_id or m.group(1)
        tender_title = tender_title or m.group(2) or None
        bid_total = bid_total or m.group(4)

    # Harvest rows carry no eop: ref; the doc filename embeds EOP ids -
    # ``<doc_id>__<name>(<file_id>).xls``: doc_id is the leading number
    # (the offer document), file_id the attachment inside it. The same
    # filename shape sits inside ``source_record.note``
    # (``<doc_id>/<doc_id>_<name>(<file_id>).xls``), so probe BOTH fields:
    # the leading number is the offer document, the parenthesised number
    # resolves the tender through the harvest manifests.
    if tender_id is None or offer_id is None:
        by_doc, by_tender = _emt_manifest()
        ref_str = str(origin_ref)
        tokens = []
        for source_str in (ref_str, note):
            tokens.append(
                _LEADING_ID_RE.search(source_str)
                and _LEADING_ID_RE.search(source_str).group(1)
            )
            tokens.append(
                _DOCID_RE.search(source_str)
                and _DOCID_RE.search(source_str).group(1)
            )
        # The note's leading number is the offer document itself - seat it
        # as offer_id even when no manifest record resolves it further.
        lead = _LEADING_ID_RE.search(note)
        if lead and not offer_id:
            offer_id = lead.group(1)
        for token in tokens:
            if not token:
                continue
            rec = by_doc.get(token) or by_tender.get(token)
            if rec:
                tender_id = tender_id or str(rec.get("tender_id") or "") or None
                if not offer_id:
                    offer_id = token
                break

    # OF-marker backfill: harvest filenames/notes carry ``(OF<digits>)``
    # even when every manifest/dossier probe missed - that IS the tender's
    # public id, so resolve it before the dossier lookups enrich on it.
    tender_id = tender_id or extract_tender_id(
        meta.get("tender_id"), note, str(origin_ref or ""),
        str(sr.get("ref") or ""), str(sr.get("note") or ""),
    )

    tender_number = sr.get("tender_number")
    tender_url = None
    pub_date = None
    if tender_id:
        nm = _notice_meta(tender_id)
        tender_title = tender_title or nm.get("tender_title")
        buyer = buyer or nm.get("buyer")
        tender_number = tender_number or nm.get("tender_number")
        pub_date = nm.get("publication_date")
        dm = _dossier_meta(tender_id)
        tender_title = tender_title or dm.get("tender_title")
        buyer = buyer or dm.get("buyer")
        tender_number = tender_number or dm.get("tender_number")
        tender_url = dm.get("tender_url")

    # work_context is the harvest sheet/section name, not a tender title -
    # surface it under its own label, never dressed as the tender.
    wc = meta.get("work_context")
    prov["context"] = str(wc[0]) if isinstance(wc, list) and wc else None

    # Provenance display law: the drawer's metadata line is the tender id
    # and the date - never the filename soup. Raw strings stay on
    # origin_ref/context/source_doc for audit and tooltips.
    prov["tender_id"] = extract_tender_id(tender_id) or tender_id
    prov["source_label"] = extract_tender_id(tender_id)

    prov["bidder"] = bidder
    prov["buyer"] = buyer
    prov["tender_title"] = tender_title
    prov["tender_number"] = tender_number
    prov["tender_url"] = tender_url
    prov["offer_id"] = offer_id
    prov["bid_total"] = bid_total
    prov["date"] = (
        _fmt_date(sr.get("date"))
        or pub_date
        or _fmt_date(item.get("price_as_of"))
        or _fmt_date(item.get("created_at"))
    )
    return prov


def _collapse_echoes(rows: list[dict], *, veto_head_key: bool = False) -> list[dict]:
    """Display echo-collapse: rows minted under different codes that share
    the median lane's own echo key - ``(normalize_text(desc), rate@2dp)`` -
    are the same offer repeated: one chip, ``echoes``/``also_codes``
    receipts so the repetition stays auditable. ``veto`` joins the display
    key so a gated echo never merges into a voter chip.

    ``veto_head_key=True`` is the candidate list's view: a vetoed row is
    not a median participant, so rival-priced restatements of the SAME
    excluded text collapse once under ``(desc, veto_head)`` - nine
    identical dismantle rows at nine rates are one candidate, not nine
    cards. Merged rows keep a ``rate_min``/``rate_max`` span so the price
    spread survives the fold, and ``echoes`` counts the repeats.
    """
    from app.modules.cost_match.matcher import normalize_text

    seen: dict[tuple, dict] = {}
    out: list[dict] = []
    for r in rows:
        rate = r.get("rate")
        try:
            rate_key = round(float(rate), 2) if rate is not None else None
        except (TypeError, ValueError):
            rate_key = str(rate)
        key = (
            normalize_text(str(r.get("description") or "")),
            None if veto_head_key else rate_key,
            str(r.get("veto") or "").split(":", 1)[0] if veto_head_key else str(r.get("veto") or ""),
        )
        first = seen.get(key)
        if first is None:
            clone = dict(r)
            clone["echoes"] = 0
            clone["also_codes"] = []
            if veto_head_key:
                clone["rate_min"] = rate_key
                clone["rate_max"] = rate_key
            seen[key] = clone
            out.append(clone)
            continue
        first["echoes"] = int(first.get("echoes") or 0) + 1
        first["also_codes"].append(r.get("code"))
        if veto_head_key and isinstance(rate_key, (int, float)):
            lo, hi = first.get("rate_min"), first.get("rate_max")
            first["rate_min"] = rate_key if lo is None else min(lo, rate_key)
            first["rate_max"] = rate_key if hi is None else max(hi, rate_key)
    return out


def _veto_label(veto: str | None) -> str | None:
    if not veto:
        return None
    head = veto.split(":", 1)[0]
    detail = veto.split(":", 1)[1] if ":" in veto else ""
    label = _VETO_BG.get(head, head)
    return f"{label}: {detail}" if detail else label


# Harvested analysis workbooks land as ``{doc_id}__Анализи оп{n}({file_id}).xlsx``
# - the two figures carry the provenance (ЕОП document id + file id), the
# sheet words are noise. The drawer shows ``doc_id · file_id``; the raw
# filename stays in the tooltip for audit. The implementation moved to
# ``cost_match.source_labels`` so the precedent lane labels identically.
from app.modules.cost_match.source_labels import (
    extract_tender_id,
)


def _row_out(
    row,
    veto: str | None,
    score: float | None,
    items_by_id: dict,
    items_by_code: dict,
) -> dict:
    meta = row.meta or {}
    item_id = meta.get("item_id")
    item = items_by_id.get(str(item_id or "")) or items_by_code.get(str(row.ref))
    out = {
        "cost_item_id": item_id or (str(row.ref) if str(row.ref) not in items_by_code else None),
        "code": str(row.ref),
        "description": str(meta.get("text") or ""),
        "unit": str(meta.get("unit") or ""),
        "rate": None if row.rate is None else str(row.rate),
        "currency": "EUR",
        "score": score,
        "veto": veto,
        "veto_bg": _veto_label(veto),
        # The row's signed material set - the drawer renders it as the
        # expandable "рецепта" chip; empty when the signature names none.
        "materials": list(row.sig.materials or ()),
        "provenance": _provenance(item),
    }
    return out


async def _provenance_join(session: AsyncSession, surfaced) -> tuple[dict, dict]:
    """Batch-load oe_costs_item rows for the surfaced CorpusRows.

    Index rows carry the corpus code in ``ref`` and (DB-loaded paths) the
    UUID in ``meta.item_id`` — pickle-cached rows may lack the UUID, so the
    join matches on whichever key each row has.
    """
    ids = {str((r.meta or {}).get("item_id") or "") for r in surfaced}
    ids.discard("")
    codes = {str(r.ref) for r in surfaced}
    codes.discard("")
    items_by_id: dict[str, dict] = {}
    items_by_code: dict[str, dict] = {}
    if ids or codes:
        item_rows = (
            await session.execute(
                text(
                    "SELECT id, code, source, price_as_of, created_at, metadata "
                    "FROM oe_costs_item WHERE id = ANY(:ids) OR code = ANY(:codes)"
                ),
                {"ids": list(ids), "codes": list(codes)},
            )
        ).mappings().all()
        for ir in item_rows:
            rec = {
                "source": ir["source"],
                "price_as_of": ir["price_as_of"],
                "created_at": ir["created_at"],
                "meta": ir["metadata"]
                if isinstance(ir["metadata"], dict)
                else (json.loads(ir["metadata"]) if ir["metadata"] else {}),
            }
            items_by_id[str(ir["id"])] = rec
            if ir["code"]:
                items_by_code[str(ir["code"])] = rec
    return items_by_id, items_by_code


async def trace_explanation(
    session: AsyncSession,
    q_sig,
    rows,
    *,
    screened: int,
    position: dict[str, Any] | None = None,
    stored_ps: dict[str, Any] | None = None,
    pin: dict[str, Any] | None = None,
) -> dict:
    """The deterministic gate-decision trace over one recall pool.

    Every recalled row is run through ``gate(..., trace=True)`` — the same
    gate run that decides voter admission, surfaced as the ordered stage
    list with the refusing gate's veto code and evidence. The median is
    the real ``book_median`` over the voters; the ``rule`` label names the
    observed-median branch that picked it (trim/odd/die) without re-
    implementing it. Same query -> same trace: recall order is stable and
    every field is derived, never invented. ``pin`` is the company the
    line was priced under - other companies' same-work rows trace as
    ``other_bidder`` non-voters, exactly as the drawer lists them.
    """
    from app.modules.cost_match.matcher import normalize_text

    gated: list[dict[str, Any]] = []
    voters = []
    for row in rows:
        verdict, steps = gate(q_sig, row.sig, trace=True)
        score = _score(q_sig, row)
        if verdict.in_cell and not _market_voter(row):
            # Same-work but not a tender offer: the row stays a candidate,
            # it never joins the market-offer median it cannot prove.
            verdict = VoterVerdict(in_cell=False, veto="non_market_source")
        elif verdict.in_cell and pin and bidder_key((row.meta or {}).get("bidder")) != pin["key"]:
            verdict = VoterVerdict(in_cell=False, veto=_PIN_VETO)
        gated.append({"row": row, "score": score, "verdict": verdict, "steps": steps})
        if verdict.in_cell:
            voters.append(row)

    vetoed = [g for g in gated if not g["verdict"].in_cell]
    vetoed.sort(key=lambda g: (_near_rank(g["verdict"].veto), -g["score"]))

    position = position or {}
    desc_raw = str(position.get("description_raw") or position.get("description") or "")
    voting = pricing_voters(voters, desc_raw)
    voting_ids = {id(v) for v in voting}
    q_unit = position.get("unit") or None
    median, voter_refs, seed, diverged, disagreeing, arb = book_median(
        voting, q_sig, q_unit=q_unit
    )
    if q_unit:
        from app.modules.cost_match.vocab.units_bg import unit_rate_factor as _urf

        def _pool_rate(r):
            if r.rate is None:
                return None
            u = (r.meta or {}).get("unit")
            f = _urf(u, q_unit) if u else None
            return Decimal(str(r.rate)) * f if f is not None else Decimal(str(r.rate))
    else:
        def _pool_rate(r):
            return Decimal(str(r.rate)) if r.rate is not None else None

    rates = sorted(p for p in (_pool_rate(r) for r in voting) if p is not None)
    if arb == "twin":
        rule = "sig_twin_arbitrated"
    elif arb == "object_location":
        rule = "object_location_arbitrated"
    elif diverged:
        rule = "diverged"
    elif len(rates) >= 5:
        rule = "trimmed"
    elif len(rates) % 2 == 1:
        rule = "odd_middle"
    elif rates:
        rule = "die_pick"
    else:
        rule = "empty"
    dropped_min = str(rates[0]) if len(rates) >= 5 else None
    dropped_max = str(rates[-1]) if len(rates) >= 5 else None
    picked = next(
        (r for r in voting
         if r.rate is not None and median is not None and _pool_rate(r) == Decimal(str(median))),
        None,
    )

    surfaced = voters[:_VOTER_LIMIT] + [g["row"] for g in vetoed[:_CANDIDATE_LIMIT]]
    items_by_id, items_by_code = await _provenance_join(session, surfaced)

    def _trace_row(g: dict) -> dict:
        row = g["row"]
        out = _row_out(row, g["verdict"].veto, g["score"], items_by_id, items_by_code)
        out["gates"] = [
            {
                "gate": s.gate,
                "result": s.result,
                "veto": s.veto,
                "evidence": s.evidence,
            }
            for s in g["steps"]
        ]
        out["voter"] = id(g["row"]) in voting_ids
        if row.rate is not None:
            out["rate"] = str(row.rate)
        item = items_by_id.get(str((row.meta or {}).get("item_id") or "")) or items_by_code.get(str(row.ref))
        out["price_as_of"] = _fmt_date(item.get("price_as_of")) if item else None
        return out

    veto_heads = [
        (g["verdict"].veto or "").split(":", 1)[0] for g in vetoed
    ]
    if voters:
        verdict_name = "suspect" if (diverged or disagreeing) else "clean"
    else:
        verdict_name = "empty"
    if not rows:
        pool_health = "empty"
    elif voters:
        pool_health = "ok"
    elif veto_heads and all(h in ("spec_conflict", "spec_unproven") for h in veto_heads):
        pool_health = "all-vetoed-on-spec"
    else:
        pool_health = "all-vetoed"

    return {
        "position": {
            "id": position.get("id"),
            "ordinal": position.get("ordinal"),
            "description_raw": desc_raw,
            "description_normalized": normalize_text(desc_raw),
            "unit": q_sig.unit_class and (position.get("unit") or None) or position.get("unit"),
            "unit_family": q_sig.unit_class,
            "section_context": position.get("section_context"),
            "unit_rate": position.get("unit_rate"),
        },
        "signature": {
            "object_family": q_sig.object_family,
            "object_head": q_sig.object_head,
            "op_class": q_sig.op_class,
            "ops": list(q_sig.operations),
            "materials": list(q_sig.materials),
            "specs": {cls: list(vals) for cls, vals in q_sig.specs},
            "residual": list(q_sig.residual_terms),
            "attr_classes": list(q_sig.attr_classes),
            "chapter": q_sig.chapter,
            "word_roots": list(q_sig.word_roots),
            "query_expansions": list(q_sig.readings),
            "dict_hash": q_sig.dict_hash,
        },
        "pool": {
            "screened": screened,
            "recalled": len(rows),
            "voters": len(voters),
            "vetoed": len(vetoed),
        },
        "candidates": [_trace_row(g) for g in vetoed[:_CANDIDATE_LIMIT]],
        "voters": [_trace_row(g) for g in gated if g["verdict"].in_cell][:_VOTER_LIMIT],
        "median": {
            "rule": rule,
            "dropped_min": dropped_min,
            "dropped_max": dropped_max,
            "voters": [str(r) for r in voter_refs],
            "picked_item": str(picked.ref) if picked is not None else None,
            "value": None if median is None else str(Decimal(str(median))),
            "currency": "EUR" if median is not None else None,
            "diverged": bool(diverged),
            "disagreeing": bool(disagreeing),
        },
        "verdict": verdict_name,
        "pool_health": pool_health,
        "bidder": pin,
        "precedents": (stored_ps or {}).get("precedents") or [],
        "stored_suggestion_at": (stored_ps or {}).get("at"),
    }


async def _precedent_echoes(session: AsyncSession, rows: list) -> list:
    """Stored precedent suggestions echoed into the drawer, enriched.

    The stored suggestion rows carry only id/name/score/source_doc - the
    awarded recipe (oe_norm_precedent.resources) is batch-joined so every
    row can open its "рецепта" panel without a second fetch, and
    ``source_label`` gives the clean ``doc · file`` provenance display.
    """
    out = [dict(r) if isinstance(r, dict) else r for r in rows]
    ids = [str(r.get("id")) for r in out if isinstance(r, dict) and r.get("id")]
    res_by_id: dict[str, list] = {}
    if ids:
        try:
            for pr in (
                await session.execute(
                    text("SELECT id, resources FROM oe_norm_precedent WHERE id = ANY(:ids)"),
                    {"ids": ids},
                )
            ).mappings().all():
                if isinstance(pr["resources"], list):
                    res_by_id[str(pr["id"])] = pr["resources"]
        except Exception:  # noqa: BLE001 - a recipe join failure never breaks the payload
            res_by_id = {}
    for r in out:
        if not isinstance(r, dict):
            continue
        r["source_label"] = extract_tender_id(
            r.get("tender_id"), r.get("source_doc"), r.get("source_obj")
        )
        res = res_by_id.get(str(r.get("id") or ""))
        if res:
            r["recipe"] = [
                {
                    "name": x.get("name"),
                    "qty": x.get("qty") if x.get("qty") is not None else x.get("quantity"),
                    "unit": x.get("unit"),
                    "rate": x.get("rate"),
                    "amount": x.get("amount"),
                    "kind": x.get("cls"),
                }
                for x in res
                if isinstance(x, dict)
            ]
    return out


async def _fuzzy_best(
    session: AsyncSession,
    desc: str,
    unit: str | None,
    section_context: str | None,
    bill_meta: dict[str, Any] | None = None,
    pos_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The native fuzzy lanes' best answers beside the matcher's verdict.

    Two independent engines see the same line: ``norm_candidates`` (the
    in-memory IDF/token-postings matcher over ``oe_norm_task``) and
    ``precedent_suggestions`` (the in-memory postings index over
    ``oe_norm_precedent`` analyses). The drawer contract is matcher-best
    plus fuzzy-best listed - ``same_work`` reports when both lanes
    resolved to the same norm so the UI can show one row instead of two.
    A failing lane degrades to ``None``; it never breaks the payload.
    """
    from app.modules.norm_expansion import gaudi_analysis

    norm_best: dict[str, Any] | None = None
    try:
        ncs = await gaudi_analysis.norm_candidates(
            session, desc, unit, context=section_context, limit=1
        )
        if ncs:
            c = ncs[0]
            norm_best = {
                "jifwr": c.get("jifwr"),
                "name": c.get("name"),
                "unit": c.get("unit"),
                "book_name": c.get("book_name"),
                "score": c.get("score"),
            }
            # The norm's recipe + priced total for the "рецепта" panel and
            # the apply-analysis path. A norm is a definition, not an offer -
            # it has a price only when every recipe row resolves a rate.
            # Two queries once per drawer open; an explosion failure degrades
            # to the plain norm row, never breaks the payload.
            try:
                expl = await gaudi_analysis.explode_norm(
                    session, str(c.get("jifwr") or ""), to_unit=unit
                )
                if expl and expl.get("components"):
                    priced_total = Decimal("0")
                    unresolved = 0
                    for comp in expl["components"]:
                        if comp.get("amount") is not None:
                            priced_total += Decimal(str(comp["amount"]))
                        elif (Decimal(str(comp.get("quantity") or "0")) > 0):
                            unresolved += 1
                    norm_best["recipe"] = [
                        {
                            "name": comp.get("name"),
                            "qty": comp.get("quantity"),
                            "unit": comp.get("unit"),
                            "rate": comp.get("rate"),
                            "amount": comp.get("amount"),
                            "kind": comp.get("kind"),
                            "rate_source": comp.get("rate_source"),
                            "book_rate": comp.get("book_rate"),
                            "book_currency": comp.get("book_currency"),
                            "qty_suspect": comp.get("qty_suspect"),
                        }
                        for comp in expl["components"]
                    ]
                    norm_best["unresolved"] = unresolved
                    norm_best["total"] = str(priced_total) if unresolved == 0 else None
                    norm_best["applyable"] = unresolved == 0 and bool(
                        expl.get("unit_factor_known", True)
                    )
                    # The card must advertise the price APPLY actually
                    # writes: the СЕК analysis total (directs + charge
                    # params), not just the recipe's direct sum - they
                    # disagree whenever markups exist (measured: card
                    # showed 36.60, apply wrote 53.55 = +33% ДРМ +10%
                    # печалба). Same formula, same params as the apply path.
                    if norm_best["applyable"]:
                        _sp, _sp_decl = gaudi_analysis.sec_params_for_sheet(
                            bill_meta, pos_meta
                        )
                        _sec = gaudi_analysis.sec_breakdown(
                            [
                                {
                                    "kind": comp.get("kind"),
                                    "amount": comp.get("amount"),
                                }
                                for comp in expl["components"]
                            ],
                            _sp,
                        )
                        norm_best["analysis_total"] = _sec.get("unit_rate")
                        norm_best["analysis_total_declared"] = _sp_decl
                else:
                    norm_best["recipe"] = []
                    norm_best["applyable"] = False
            except Exception:
                norm_best["recipe"] = None
    except Exception:
        norm_best = None
    prec_best: dict[str, Any] | None = None
    try:
        pcs = await gaudi_analysis.precedent_suggestions(
            session, desc, unit, context=section_context, limit=1
        )
        if pcs:
            p = pcs[0]
            prec_best = {
                "id": p.get("id"),
                "anchor": p.get("anchor"),
                "jifwr": p.get("resolved_jifwr") or p.get("jifwr"),
                "name": p.get("name"),
                "unit": p.get("unit"),
                "unit_compatible": p.get("unit_compatible"),
                "recipe_complete": p.get("recipe_complete"),
                "total": p.get("total"),
                # The recipe's own recomputed sum + the >2x observed-vs-
                # recipe divergence flag - the card shows both prices when
                # they disagree instead of advertising one while apply
                # silently writes the other.
                "recipe_total": p.get("recipe_total"),
                "divergent": p.get("divergent"),
                "spec_conflicts": p.get("spec_conflicts"),
                "instance_count": p.get("instance_count"),
                "score": p.get("score"),
                "date": p.get("date"),
                "source_doc": p.get("source_doc"),
                "source_label": extract_tender_id(
                    p.get("tender_id"), p.get("source_doc"), p.get("source_obj")
                ),
                # A complete, unit-compatible recipe carries an OBSERVED
                # analysis total - applying it is taking the analysis's own
                # price, never minting one.
                "applyable": bool(
                    p.get("recipe_complete")
                    and p.get("total") is not None
                    and p.get("unit_compatible")
                ),
            }
            # The awarded analysis's own recipe rows - the "рецепта" panel
            # shows what the price is built from.
            try:
                res_row = (
                    await session.execute(
                        text("SELECT resources FROM oe_norm_precedent WHERE id = :p"),
                        {"p": str(p.get("id") or "")},
                    )
                ).mappings().first()
                res = res_row["resources"] if res_row else None
                if isinstance(res, list):
                    prec_best["recipe"] = [
                        {
                            "name": r.get("name"),
                            "qty": r.get("qty") if r.get("qty") is not None else r.get("quantity"),
                            "unit": r.get("unit"),
                            "rate": r.get("rate"),
                            "amount": r.get("amount"),
                            "kind": r.get("cls"),
                        }
                        for r in res
                        if isinstance(r, dict)
                    ]
            except Exception:
                prec_best["recipe"] = None
    except Exception:
        prec_best = None
    same_work = bool(
        norm_best
        and prec_best
        and prec_best["jifwr"]
        and norm_best["jifwr"] == prec_best["jifwr"]
    )
    return {"norm": norm_best, "precedent": prec_best, "same_work": same_work}


async def build_price_evidence(
    session: AsyncSession,
    position_id: str,
    *,
    trace: bool = False,
) -> dict:
    """Fresh recall + gate verdicts + provenance for one position's drawer.

    With ``trace=True`` returns the deterministic decision-trace payload
    (:func:`trace_explanation`) instead of the two-vector drawer payload -
    same recall, same gate run, per-stage evidence on every candidate.
    """
    pos = (
        await session.execute(
            text(
                "SELECT id, boq_id, ordinal, description, unit, parent_id, "
                "unit_rate, metadata FROM oe_boq_position WHERE id = :id"
            ),
            {"id": position_id},
        )
    ).mappings().first()
    if pos is None:
        return {"error": "position_not_found"}

    desc = str(pos["description"] or "")
    unit = str(pos["unit"] or "") or None

    # Section context: nearest ancestor header - the same walk the batch
    # norm-apply uses (kept for audit/context fields, signing stays the
    # run-path identical (desc, unit)).
    siblings = (
        await session.execute(
            text(
                "SELECT id, parent_id, unit, description FROM oe_boq_position "
                "WHERE boq_id = :boq"
            ),
            {"boq": str(pos["boq_id"])},
        )
    ).mappings().all()
    by_id = {str(r["id"]): r for r in siblings}
    section_context: str | None = None
    anc = pos["parent_id"]
    for _ in range(6):
        if anc is None:
            break
        a = by_id.get(str(anc))
        if a is None:
            break
        if not str(a["unit"] or "").strip():
            if section_context is None:
                section_context = str(a["description"] or "")
        anc = a["parent_id"]

    idx = await v2_adapter.ensure_loaded()
    q_sig = sign(desc, unit)
    rows = idx.recall(q_sig)
    # A line priced under a company pin shows the evidence it was priced
    # from: that company's offers vote, the rest of the market is listed
    # beside them as named non-voters.
    pin = _position_pin(pos.get("metadata"))

    if trace:
        stored_ps = (pos.get("metadata") or {}).get("price_suggestion") or {}
        return await trace_explanation(
            session,
            q_sig,
            rows,
            screened=len(idx),
            position={
                "id": str(pos["id"]),
                "ordinal": pos["ordinal"],
                "description_raw": desc,
                "unit": unit,
                "unit_rate": None if pos["unit_rate"] is None else str(pos["unit_rate"]),
                "section_context": section_context,
            },
            stored_ps=stored_ps,
            pin=pin,
        )

    voters: list = []
    near: list[tuple[float, Any, str | None]] = []
    for row in rows:
        verdict = gate(q_sig, row.sig)
        if verdict.in_cell and not _market_voter(row):
            near.append((_score(q_sig, row), row, "non_market_source"))
        elif verdict.in_cell and pin and bidder_key((row.meta or {}).get("bidder")) != pin["key"]:
            near.append((_score(q_sig, row), row, _PIN_VETO))
        elif verdict.in_cell:
            voters.append(row)
        else:
            near.append((_score(q_sig, row), row, verdict.veto))
    # "Closest non-identical" orders by how deep a row reached inside the
    # gate (veto stage = structural distance), evidence score as tiebreak -
    # a same-spec row missing an accessory outranks wrong-diameter rows
    # that share more surface words.
    near.sort(key=lambda t: (_near_rank(t[2]), -t[0]))

    voting = pricing_voters(voters, desc)
    median, voter_refs, _seed, diverged, disagreeing, arbitrated = book_median(
        voting, q_sig, q_unit=unit
    )
    rung = (
        "diverged"
        if diverged
        else "cell_median"
        if len(voter_refs) > 1
        else "single_voter"
        if voter_refs
        else "unresolved"
    )

    # Provenance join: one batch fetch for every surfaced row. Index rows
    # carry the corpus code in ``ref`` and (DB-loaded paths) the UUID in
    # ``meta.item_id`` — pickle-cached rows may lack the UUID, so the join
    # matches on whichever key each row has.
    surfaced = voters[:_VOTER_LIMIT] + [r for _s, r, _v in near[:_CANDIDATE_LIMIT]]
    items_by_id, items_by_code = await _provenance_join(session, surfaced)

    stored_ps = (pos.get("metadata") or {}).get("price_suggestion") or {}

    # Which of the gate-passed chips actually voted: when signature twins
    # exist the twin pool alone decides the median - the other admitted
    # rows still display, but marked ``voted: false`` so "последните 4
    # оферти" names the counted subset, not the whole pool.
    voted_refs = {str(r) for r in voter_refs}
    # Display order is relevance, not recall order - same ordering rule
    # the proposal card applies in ``match._card``.
    voter_out = _collapse_echoes(
        [
            _row_out(r, None, _score(q_sig, r), items_by_id, items_by_code)
            for r in sorted(voters, key=lambda r: -_score(q_sig, r))[:_VOTER_LIMIT]
        ]
    )
    for vr in voter_out:
        vr["voted"] = vr["code"] in voted_refs or any(
            c in voted_refs for c in vr.get("also_codes") or ()
        )

    return {
        "position_id": str(pos["id"]),
        "ordinal": pos["ordinal"],
        "description": desc,
        "unit": unit,
        "section_context": section_context,
        "unit_rate": None if pos["unit_rate"] is None else str(pos["unit_rate"]),
        "median": {
            "value": None if median is None else str(Decimal(str(median))),
            "currency": "EUR" if median is not None else None,
            "n_voters": len(voter_refs),
            "n_pool": len(voters),
            "rung": rung,
            "diverged": bool(diverged),
            "disagreeing": bool(disagreeing),
            "arbitrated": bool(arbitrated),
            "voter_refs": [str(r) for r in voter_refs],
            "basis_bg": (
                f"Медиана на последните {len(voter_refs)} пазарни оферти "
                "за същата дейност (ЦАИС/ЕОП)"
                if not arbitrated
                else (
                    f"Медиана на {len(voter_refs)} идентични по подпис "
                    f"оферти (пул от {len(voters)} приети)"
                    if arbitrated == "twin"
                    else (
                        f"Медиана на {len(voter_refs)} оферти със съвпадаща "
                        f"локация на обекта (пул от {len(voters)} приети)"
                    )
                )
            )
            + (f" — само оферти на {pin['name']}" if pin else ""),
        },
        "bidder": pin,
        "voters": voter_out,
        "candidates": _collapse_echoes(
            [
                _row_out(r, v, s, items_by_id, items_by_code)
                for s, r, v in near[:_CANDIDATE_LIMIT]
            ],
            veto_head_key=True,
        ),
        "precedents": await _precedent_echoes(session, stored_ps.get("precedents") or []),
        "stored_suggestion_at": stored_ps.get("at"),
        "fuzzy": await _fuzzy_best(
            session,
            desc,
            unit,
            section_context,
            (
                await session.execute(
                    text("SELECT metadata FROM oe_boq_boq WHERE id = :b"),
                    {"b": str(pos["boq_id"])},
                )
            ).scalar()
            or {},
            pos["metadata"] or {},
        ),
    }


__all__ = ["build_price_evidence", "trace_explanation"]
