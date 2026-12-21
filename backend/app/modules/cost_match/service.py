# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Cost-match business logic.

This is where the pure matcher meets the database. The split is deliberate and
worth keeping: :mod:`app.modules.cost_match.matcher` knows nothing about
sessions, rows or users and is therefore trivially testable, while everything
that has to persist, page, authorise or be reviewed lives here.

The four tiers
---------------
Every submitted line is scored against a bounded pool of cost items and lands
in exactly one tier:

* ``exact``           - the normalised descriptions are word-for-word equal and
                        the units agree. Nothing to argue about.
* ``high_confidence`` - scored at or above :data:`~matcher.HIGH_CONFIDENCE`.
* ``needs_review``    - scored between :data:`~matcher.REVIEW_CONFIDENCE` and
                        that. Plausible, and a person decides.
* ``unmatched``       - below the review floor. The closest candidate is still
                        recorded for context, exactly as the matcher offers it,
                        together with the matcher's own hint about what to try
                        next - but the tier does not claim it is a match.

Nothing is applied automatically
--------------------------------
The tier is what the machine found, never what the project adopts. A result
becomes usable only when a person confirms, overrides or rejects it, and that
ruling is written as its own row carrying the reviewer, the moment, and the
confidence the machine was showing at the time. An ``exact`` match is presented
first and still waits for a human. That is platform rule 7, and
``cost_match.decision_has_reviewer`` is the rule that catches a violation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.core.events import event_bus
from app.modules.cost_match import events
from app.modules.cost_match.bases import is_named_base
from app.modules.cost_match.matcher import (
    HIGH_CONFIDENCE,
    REVIEW_CONFIDENCE,
    SCOPE_ANY,
    Candidate,
    MatchScore,
    best_match,
    canonical_tokens,
    comma_heads_match,
    explain,
    no_match_hint,
    normalize_text,
    normalize_unit,
    query_scope_intent,
    scopes_conflict,
    score_match,
    suggestion_rate,
    unit_rate_factor,
    units_compatible,
)
from app.modules.cost_match.models import (
    DECISION_CONFIRMED,
    DECISION_MANUAL,
    DECISION_OVERRIDDEN,
    DECISION_PENDING,
    DECISION_REJECTED,
    REVIEW_EVENT_CRITERIA_SEARCH,
    REVIEW_EVENT_PICK,
    RUN_STATUS_CLOSED,
    RUN_STATUS_MATCHED,
    TIER_EXACT,
    TIER_HIGH_CONFIDENCE,
    TIER_NEEDS_REVIEW,
    TIER_UNMATCHED,
    WEB_ESTIMATE_SUGGESTED,
    MatchDecision,
    MatchPattern,
    MatchResult,
    MatchRun,
    ReviewEvent,
    WebEstimate,
)
from app.modules.cost_match.repository import (
    QUEUE_TIERS,
    CostBaseRepository,
    MatchDecisionRepository,
    MatchResultRepository,
    MatchRunRepository,
)
from app.modules.cost_match.schemas import (
    MAX_BATCH_LINES,
    BillQueueItem,
    BillQueueResponse,
    BillSummary,
    BoqMatchRunCreate,
    BoqMatchRunResponse,
    CostMatchValidationReport,
    CriteriaSearchHit,
    CriteriaSearchRequest,
    CriteriaSearchResponse,
    DuplicateGroup,
    DuplicateGroupMember,
    MatchDecisionCreate,
    MatchLineInput,
    MatchResultResponse,
    MatchRunCounts,
    MatchRunCreate,
    MatchRunResponse,
    MatchRunUpdate,
    WebEstimateResponse,
)
from app.modules.cost_match.semantic_feedback import decode_link, encode_link, semantic_links
from app.modules.cost_match.validators import (
    evaluate_result,
    evaluate_run,
    merge_reports,
)
from app.modules.cost_match.webverify import (
    WebVerifyError,
    estimate_signature,
    fetch_estimate,
)
from app.modules.costs.currency import legacy_bgn_to_eur
from app.modules.costs.models import CostItem
from app.modules.costs.repository import _folded

logger = logging.getLogger(__name__)

# How many scored candidates are kept on each result so an override is a pick
# from a list rather than a fresh search. The winner is included, so the
# reviewer sees the runners-up next to what was chosen for them. Eight keeps
# the material-correct row visible when unit-incompatible-but-relevant rows
# would otherwise be cut below five same-text variants.
ALTERNATIVES_KEPT = 10

# Corpus rows whose prices are reference figures, not company-approved
# rates: unaudited web anchors and pending_review seed rows (Buildly
# material prices). They may suggest a rate - the TenderOps contract is
# "flagged REF" - but the result can never sit in an auto-trusted tier.
_REFERENCE_ORIGINS = frozenset({"reference_web", "supplier_web_anchor"})

# A line asking for work priced by a bare material rate (or a supply line
# priced by a labour/machine rate) is suspicious evidence, not none. The
# candidate stays reviewable under a soft penalty rather than being
# silently dropped from the pool.
_SCOPE_MISMATCH_PENALTY = Decimal("0.85")

# Confidence is stored with the same four-decimal precision the matcher
# produces, so a value never changes shape between scoring and reading.
_CONFIDENCE_PLACES = Decimal("0.0001")

# SEK hooked-consensus pools: norm -> per-unit median over observed
# analysis-workbook prices. Derived seed data (harvest_sek_consensus.py +
# emit_sek_seed.py); the file is the audit boundary, reload on mtime change.
_SEK_POOLS_PATH = Path(__file__).with_name("sek_norm_pools.json")
_SEK_POOLS_CACHE: dict[str, Any] = {"mtime": None, "pools": {}}


def _sek_pools() -> dict[str, Any]:
    try:
        mtime = _SEK_POOLS_PATH.stat().st_mtime
    except OSError:
        return {}
    if _SEK_POOLS_CACHE["mtime"] != mtime:
        try:
            _SEK_POOLS_CACHE["pools"] = json.loads(
                _SEK_POOLS_PATH.read_text(encoding="utf8")
            )
            _SEK_POOLS_CACHE["mtime"] = mtime
        except (OSError, json.JSONDecodeError):
            _SEK_POOLS_CACHE["pools"] = {}
            _SEK_POOLS_CACHE["mtime"] = mtime
    return _SEK_POOLS_CACHE["pools"]

# ``price_basis`` vocabulary written onto BOQ positions by ``run_boq_match``
# and kept in step by ``record_decision``. The tier is in the value itself so
# a price report can tell "priced from a confident corpus hit" apart from
# "reference figure below the review floor" without joining back to the run.
BOQ_BASIS_EXACT = "corpus_exact"
BOQ_BASIS_HIGH = "corpus_high"
BOQ_BASIS_REVIEW = "corpus_review"
BOQ_BASIS_REFERENCE = "corpus_reference"
BOQ_BASIS_CONFIRMED = "corpus_confirmed"
BOQ_BASIS_OVERRIDDEN = "corpus_override"
BOQ_BASIS_REJECTED = "corpus_rejected"
BOQ_BASIS_FX = "corpus_currency_mismatch"
BOQ_BASIS_UNIT = "corpus_unit_mismatch"
BOQ_BASIS_NO_MATCH = "corpus_no_match"
# A ``manual`` ruling: the reviewer typed the price (or adopted an AI
# estimate's figure) instead of adopting a corpus row. No ``corpus_``
# prefix - the number is human-authored evidence, same standing as the
# operator-declared bases below.
BOQ_BASIS_MANUAL = "manual"

# Bulgaria adopted the euro, so corpus rows still quoted in BGN are legacy
# prices carried over at the irrevocable conversion rate. Converting a BGN
# figure into an EUR position (or a legacy EUR figure the other way) is
# arithmetic on a fixed statutory constant, not a market guess - the applied
# rate and the original figure are recorded on the position for audit. Any
# other currency pair is still withheld, never converted.
BGN_PER_EUR = Decimal("1.95583")
_FIXED_CURRENCY_RATES = frozenset({"BGN", "EUR"})
# Legacy-BGN -> EUR EVIDENCE converts through app.modules.costs.currency.legacy_bgn_to_eur
# (peg + ~30% era uplift, operator ruling 2026-10-27) - one rule for every lane (BUGHUNT F25).

_TIER_BASIS = {
    TIER_EXACT: BOQ_BASIS_EXACT,
    TIER_HIGH_CONFIDENCE: BOQ_BASIS_HIGH,
    TIER_NEEDS_REVIEW: BOQ_BASIS_REVIEW,
}

# Bases a match run wrote by itself, as opposed to ``corpus_confirmed`` /
# ``corpus_override`` which record a person's ruling. When a re-run withholds
# its new suggestion (currency or unit conflict), only an auto-written rate
# is cleared - a human-set price is never touched.
# Operator-declared ``price_basis`` values (the boq ``PRICE_BASIS_VALUES``
# vocabulary): a rate standing on one of these is human-authored evidence
# and may be learned into the corpus. ``corpus_*`` bases are machine output
# and confirming them proves nothing new.
_OPERATOR_PRICE_BASES = frozenset(
    {
        "invoice",
        "quotation",
        "price_list",
        "contract_rate",
        "norm",
        "historic",
        "judgement",
        BOQ_BASIS_MANUAL,
    }
)

_AUTO_WRITTEN_BASES = frozenset(
    {
        BOQ_BASIS_EXACT,
        BOQ_BASIS_HIGH,
        BOQ_BASIS_REVIEW,
        BOQ_BASIS_REFERENCE,
        BOQ_BASIS_FX,
        BOQ_BASIS_UNIT,
        BOQ_BASIS_REJECTED,
        BOQ_BASIS_NO_MATCH,
    }
)

# Bases a person set - typed prices, confirmations, overrides, and the
# operator-declared vocabulary. A re-run may record a new suggestion on such
# a line but must never move its rate, total or basis: human evidence is the
# strongest signal the system has, and losing it to a lexical re-match is
# exactly the regression the cascade exists to prevent.
_HUMAN_BASES = _OPERATOR_PRICE_BASES | {BOQ_BASIS_CONFIRMED, BOQ_BASIS_OVERRIDDEN}


class RunClosedError(RuntimeError):
    """Raised when a ruling is attempted on a run whose review is closed.

    Closing a run is how a surveyor says the pricing is settled. Letting a
    late ruling in silently would move a bill that has already been quoted
    from, so the run is re-opened deliberately or not at all.
    """

    def __init__(self, run_id: uuid.UUID) -> None:
        self.run_id = run_id
        super().__init__(f"match run {run_id} is closed and does not accept new decisions")


class NoSuggestionToConfirmError(ValueError):
    """Raised when confirming a result that never received a suggestion.

    There is nothing to confirm: the base returned no candidate for the line.
    The honest rulings here are an override onto an item the reviewer found
    themselves, or a rejection.
    """

    def __init__(self, result_id: uuid.UUID) -> None:
        self.result_id = result_id
        super().__init__(f"match result {result_id} has no suggestion to confirm")


class DecisionPayloadError(ValueError):
    """Raised when a ruling's payload contradicts the ruling itself.

    An override with no target is not an override, and a rejection that names
    a cost item is two different answers at once.
    """


class BoqLockedError(RuntimeError):
    """Raised when corpus pricing is attempted on a locked BOQ.

    A locked bill is a frozen document. Writing suggestions onto it would
    silently change the numbers a client may already have seen, so the run
    is refused rather than flagged.
    """

    def __init__(self, boq_id: uuid.UUID) -> None:
        self.boq_id = boq_id
        super().__init__(f"BOQ {boq_id} is locked and cannot be repriced")


class BidderPinError(ValueError):
    """Raised when a match is pinned to a company it cannot be pinned to.

    A company with no offers on record would leave every line unpriced, and
    a pin on the legacy lane would be ignored and price from the whole
    market under the company's name. Both are refused before anything runs.
    """


def bidder_pin(raw: str) -> dict[str, str]:
    """``{key, name}`` of the company a requested pin names - or refuse."""
    import os

    from app.modules.cost_match import v2_adapter
    from app.modules.cost_match.bidders import bidder_key

    if os.environ.get("OE_MATCHER_V2") != "1":
        raise BidderPinError("a company pin needs the v2 matcher lane")
    key = bidder_key(raw)
    for entry in v2_adapter.bidders():
        if entry["key"] == key:
            return {"key": key, "name": entry["name"]}
    raise BidderPinError(f"no tender offers on record for company {raw!r}")


def _run_bidder(run: MatchRun) -> dict[str, str] | None:
    """The company a run is pinned to (``{key, name}``), carried in its notes
    beside the bill it prices - so a later re-score of the run stays pinned."""
    try:
        pin = json.loads(getattr(run, "notes", None) or "{}")
    except (TypeError, ValueError):
        return None
    pin = pin.get("bidder") if isinstance(pin, dict) else None
    return pin if isinstance(pin, dict) and pin.get("key") else None


# ── small helpers ───────────────────────────────────────────────────────────


def _uuid_or_str(value: Any) -> uuid.UUID | str | None:
    """Parse *value* as a UUID, else pass it through as a string.

    ``oe_costs_item.id`` is varchar: ``mpg-<sha256>`` corpus ids are as legal
    as legacy UUIDs, so a non-UUID string is data to keep, not an error.
    """
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return str(value)


def _quantise_confidence(value: float | Decimal) -> Decimal:
    """Bring a confidence onto the stored four-decimal Decimal scale.

    Goes through ``str`` rather than ``Decimal(float)`` so 0.75 stays 0.75
    instead of becoming 0.750000000000000055511151231257827.
    """
    try:
        return Decimal(str(value)).quantize(_CONFIDENCE_PLACES)
    except (InvalidOperation, ValueError, ArithmeticError):
        return Decimal("0").quantize(_CONFIDENCE_PLACES)


def _band(confidence: Decimal) -> str:
    """Traffic-light band for a stored confidence.

    Mirrors the matcher's own banding, read off the same two constants, so a
    stored result cannot be shown in a different colour from the one the
    scorer meant.
    """
    if confidence >= Decimal(str(HIGH_CONFIDENCE)):
        return "high"
    if confidence >= Decimal(str(REVIEW_CONFIDENCE)):
        return "medium"
    return "low"


# Evidence-depth dampening for the stamped position confidence. The matcher's
# score says how well the TEXT agreed (a verbatim twin is always 1.0); the
# canonized pool size says how much EVIDENCE stands behind the price. A line
# priced off a single candidate must not render the same green as a trimmed
# median over ten - the badge is the operator's first review signal.
_EVIDENCE_FACTOR = (
    (5, Decimal("1.0")),
    (3, Decimal("0.9")),
    (2, Decimal("0.8")),
    (1, Decimal("0.65")),
    (0, Decimal("0.5")),
)


def _evidence_factor(meta: dict[str, Any] | None) -> Decimal:
    """Pool-depth multiplier for the stamped position confidence.

    Reads ``metadata.price_suggestion.median.n_canonized`` written during the
    same pass; missing or malformed pool info leaves the score untouched.
    """
    med = ((meta or {}).get("price_suggestion") or {}).get("median") or {}
    try:
        n = int(med.get("n_canonized"))
    except (TypeError, ValueError):
        return Decimal("1")
    for threshold, factor in _EVIDENCE_FACTOR:
        if n >= threshold:
            return factor
    return Decimal("0.5")


def _stamp_confidence(result_confidence: Any, meta: dict[str, Any] | None) -> str:
    """The position-level confidence: match score x evidence-depth factor."""
    raw = Decimal(result_confidence or 0) * _evidence_factor(meta)
    return format(raw.quantize(_CONFIDENCE_PLACES), "f")


def _localized_description(item: CostItem, locale: str) -> str:
    """The cost item's description in ``locale``, falling back sensibly.

    Cost bases carry per-locale descriptions in ``CostItem.descriptions``.
    Scoring against the reader's own language is not cosmetic: it puts the
    query and the candidate in the same vocabulary before the matcher folds
    them onto shared concepts, which is where a foreign bill gets its recall.
    Falls back to the base language of a regional tag (``de-AT`` to ``de``)
    and finally to the item's primary description.
    """
    descriptions = item.descriptions if isinstance(item.descriptions, dict) else {}
    for key in (locale, (locale or "").split("-")[0].split("_")[0]):
        if not key:
            continue
        value = descriptions.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return item.description or ""


_CANDIDATE_TEMPLATE_CACHE: dict[tuple[Any, ...], Candidate] = {}


def _to_candidate(item: CostItem, locale: str) -> Candidate:
    """Wrap a cost item as a matcher candidate, money untouched.

    The rate travels in ``payload`` as the Decimal-string the base stores, so
    it reaches :func:`~matcher.suggestion_rate` without ever passing through a
    float.
    """
    cache_key = (
        item.id,
        getattr(item, "updated_at", None),
        str(item.rate),
        str(item.currency or ""),
        locale or "",
        id(item.metadata_) if isinstance(item.metadata_, dict) else None,
    )
    _cache = globals().get("_CANDIDATE_TEMPLATE_CACHE")
    cached = _cache.get(cache_key) if _cache is not None else None
    if cached is not None:
        return Candidate(
            ref=cached.ref,
            text=cached.text,
            unit=cached.unit,
            payload=dict(cached.payload),
        )
    meta = item.metadata_ or {}
    desc = _localized_description(item, locale)
    from app.modules.cost_match.work_catalog import catalog_digest, work_metadata
    from app.modules.cost_match.work_context import effective_work

    context = meta.get('work_context')
    parents = [value for value in context if isinstance(value, str)] if isinstance(context, list) else []
    evidence = effective_work(desc, parents)
    stored_cw = meta.get("canonical_work")
    if (
        not parents
        and isinstance(stored_cw, dict)
        and stored_cw.get("catalog_digest") == catalog_digest()
        and evidence == (item.description or "")
    ):
        cw_meta = stored_cw
    else:
        cw_meta = work_metadata(evidence)
    # Bulgaria is euro: a corpus row still quoted in BGN is a legacy lev
    # figure, carried at the irrevocable peg. Converting here - once, at
    # candidate build - means pooling, median, suggestion and writeback all
    # see one currency; mixing BGN and EUR rates in a median is meaningless.
    rate = item.rate
    currency = (item.currency or "").strip().upper()
    if currency == "BGN":
        parsed = _parse_rate(rate)
        if parsed is not None:
            # Legacy-BGN evidence rule, peg + era uplift (BUGHUNT F25, 2026-11-24).
            rate = str(legacy_bgn_to_eur(parsed))
            currency = "EUR"
    cand = Candidate(
        ref=str(item.id),
        text=evidence,
        unit=item.unit,
        payload={
            "unit_rate": rate,
            "currency": currency,
            "quotation_rate": None if item.rate is None else str(item.rate),
            "quotation_currency": item.currency or "",
            "code": item.code,
            "source": item.source,
            "scope": str(
                ((meta.get("canonical_work") or {}).get("work") or {}).get("scope")
                or meta.get("scope") or ""
            ),
            "provenance_status": str(meta.get("tenderops_status") or ""),
            "origin_kind": str(meta.get("origin_kind") or item.source or ""),
            "norm_refs": ((meta.get("source_record") or {}).get("norm_refs") or []),
            "learned_from": str(meta.get("learned_from") or ""),
            "learned_tier": str(meta.get("learned_tier") or ""),
            "learned_conf": str(meta.get("learned_conf") or ""),
            "learned_decision": str(meta.get("learned_decision") or ""),
            "adjudicated": bool(meta.get("adjudicated")),
            "display_text": desc,
            "canonical_work": cw_meta,
            "evidence_description": evidence,
            "work_context": parents,
            "bill_terms": meta.get("bill_terms"),
            "price_as_of": (item.price_as_of.isoformat()
                            if getattr(item, "price_as_of", None) else ""),
            "created_at": (item.created_at.isoformat()
                           if getattr(item, "created_at", None) else ""),
        },
    )
    if _cache is not None and len(_cache) < 131072:
        _cache[cache_key] = cand
    return Candidate(
        ref=cand.ref,
        text=cand.text,
        unit=cand.unit,
        payload=dict(cand.payload),
    )


def _tier_for(confidence: Decimal, factors: dict[str, Any], has_candidate: bool) -> str:
    """Place a scored line in one of the three tiers, or leave it unmatched.

    ``exact`` requires both the word-for-word equality the matcher reports in
    ``factors["exact"]`` **and** a confidence that survived the unit check:
    an exact text match priced per cubic metre against a line measured in
    square metres is not an exact match, it is a trap, and the matcher's unit
    penalty is what pushes it back down into review.
    """
    if not has_candidate:
        return TIER_UNMATCHED
    if confidence < Decimal(str(REVIEW_CONFIDENCE)):
        return TIER_UNMATCHED
    if confidence >= Decimal(str(HIGH_CONFIDENCE)):
        exact = factors.get("exact")
        if exact is not None and float(exact) >= 1.0:
            return TIER_EXACT
        return TIER_HIGH_CONFIDENCE
    return TIER_NEEDS_REVIEW


def _candidate_snapshot(
    candidate: Candidate, score: MatchScore, *, in_pool: bool = False
) -> dict[str, Any]:
    """One scored candidate as the JSON snapshot kept on the result.

    Money and confidence are stored as strings: a JSON column cannot hold a
    Decimal, and storing a float here would undo the precision the rest of the
    path is careful about. ``matched_tokens``/``unmatched_tokens`` carry the
    token-level evidence the reviewer validates - the bridge, not just the
    score it produced.
    """
    payload = candidate.payload or {}
    rate = suggestion_rate(candidate)
    return {
        "cost_item_id": candidate.ref,
        "code": str(payload.get("code") or ""),
        "description": str(payload.get("display_text") or candidate.text),
        "unit": candidate.unit or "",
        "rate": None if rate is None else format(rate, "f"),
        "currency": str(payload.get("currency") or ""),
        "quotation_rate": payload.get("quotation_rate"),
        "quotation_currency": str(payload.get("quotation_currency") or ""),
        "confidence": format(_quantise_confidence(score.confidence), "f"),
        "band": score.band,
        "reason_codes": list(score.reasons),
        "matched_tokens": list(score.shared_tokens),
        "unmatched_tokens": list(score.unanswered_tokens),
        "in_pool": in_pool,
        "canonical_work": payload.get("canonical_work"),
        "evidence_description": payload.get("evidence_description", candidate.text),
        "work_context": payload.get("work_context", []),
        "norm_refs": list(payload.get("norm_refs") or []),
        "price_as_of": str(payload.get("price_as_of") or ""),
        "reference": bool(
            payload.get("provenance_status") == "pending_review"
            or payload.get("origin_kind") in _REFERENCE_ORIGINS
        ),
    }


def _build_price_suggestion_from_result(
    result: MatchResult,
    *,
    position_unit: str,
    project_currency: str = "EUR",
    existing_suggestion: Any = None,
) -> dict[str, Any]:
    """Build ``metadata.price_suggestion`` from a ``MatchResult`` so the
    Кандидати drawer and Excel export always have the canonized shortlist
    and median (including single-candidate medians) immediately after
    ``run_boq_match``."""
    import re
    from datetime import UTC, datetime

    corpus_list: list[dict[str, Any]] = []
    seen_tnd: set[str] = set()
    raw_alts = list(getattr(result, "alternatives", None) or [])
    if not raw_alts and getattr(result, "suggested_rate", None) is not None:
        raw_alts = [
            {
                "cost_item_id": str(getattr(result, "suggested_cost_item_id", "") or ""),
                "code": str(getattr(result, "suggested_code", "") or ""),
                "description": str(getattr(result, "suggested_description", "") or ""),
                "unit": str(getattr(result, "suggested_unit", "") or ""),
                "rate": format(result.suggested_rate, "f"),
                "currency": str(getattr(result, "suggested_currency", "") or "EUR"),
                "confidence": format(Decimal(getattr(result, "confidence", 0) or 0), "f"),
                "reason_codes": list(getattr(result, "reason_codes", None) or []),
            }
        ]
    source_desc = str(getattr(result, "source_description", "") or "").strip()
    from app.modules.cost_match.bulgarian import deabbreviate as _deabb
    from app.modules.costs import matcher as _cm

    source_deabb = _deabb(source_desc) if source_desc else ""
    q_objs = _cm._object_stems(source_deabb) if source_deabb else frozenset()
    q_scored = _cm._head_text(source_deabb.lower()) if source_deabb else ""
    q_tokens = _cm._query_tokens(q_scored) if q_scored else []
    q_head_raw = _cm._head_token(q_tokens) if q_tokens else None
    q_head = (
        _cm._fold_homoglyphs(q_head_raw)
        if q_head_raw and re.search(r"[а-яёіїєґ]", q_head_raw)
        else q_head_raw
    )
    q_hstem = _cm._head_stem(q_head) if q_head else None

    # Collapse identical (normalized_description, normalized_unit) rows into
    # one candidate carrying their trimmed median rate so copy-pasted template
    # lines never repeat N times in the drawer or crowd out distinct items.
    raw_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    raw_order: list[tuple[str, str]] = []
    for alt in raw_alts:
        if not isinstance(alt, dict):
            continue
        code = str(alt.get("code") or "")
        if code.startswith("TND-"):
            base_code = code[:-1] if code.endswith("n") else code
            if base_code in seen_tnd:
                continue
            seen_tnd.add(base_code)
        g_key = _same_quote_key(alt.get("description"), alt.get("unit"), alt.get("rate"))
        if not g_key[0]:
            continue
        if g_key not in raw_groups:
            raw_groups[g_key] = []
            raw_order.append(g_key)
        raw_groups[g_key].append(alt)

    collapsed_alts: list[dict[str, Any]] = []
    for g_key in raw_order:
        grp = raw_groups[g_key]
        best_a = dict(grp[0])
        if any(bool(x.get("in_pool")) for x in grp):
            best_a["in_pool"] = True
        collapsed_alts.append(best_a)

    for alt in collapsed_alts:
        code = str(alt.get("code") or "")
        alt_desc = str(alt.get("description") or "")
        alt_rate = _parse_rate(alt.get("rate"))
        alt_unit = str(alt.get("unit") or "")
        reasons_alt = list(alt.get("reason_codes") or [])
        if position_unit:
            alt_factor = unit_rate_factor(alt_unit, position_unit)
            if alt_factor is None and (
                alt_unit.strip().lower() == position_unit.strip().lower()
                or ("unit_match" in reasons_alt and "unit_mismatch" not in reasons_alt)
            ):
                alt_factor = Decimal(1)
        else:
            alt_factor = Decimal(1)
        alt_ccy = str(alt.get("currency") or "EUR").strip().upper() or "EUR"
        rate_in_ccy = alt_rate
        if rate_in_ccy is not None and alt_ccy != project_currency:
            if {alt_ccy, project_currency} <= _FIXED_CURRENCY_RATES:
                # Legacy BGN -> EUR is not a plain peg: every stored BGN row
                # is a pre-Euro price (BGN is dead since ~2025), and era
                # inflation (~30%, operator ruling 2026-10-27) separates its
                # number from today's EUR purchasing power. The reverse
                # direction is the clean statutory peg.
                rate_in_ccy = (
                    legacy_bgn_to_eur(rate_in_ccy)
                    if project_currency == "EUR"
                    else rate_in_ccy * BGN_PER_EUR
                )
                alt_ccy = project_currency
            else:
                rate_in_ccy = None
        rate_lu = (
            round(float(rate_in_ccy * alt_factor), 4)
            if (rate_in_ccy is not None and alt_factor is not None)
            else None
        )
        try:
            conf_f = float(alt.get("confidence") or 0)
        except (TypeError, ValueError):
            conf_f = 0.0
        spec_verdict = (
            "conflict"
            if "spec_conflict" in reasons_alt
            else ("match" if "spec_match" in reasons_alt else "")
        )
        alt_deabb = _deabb(alt_desc) if alt_desc else ""
        if spec_verdict != "conflict" and source_deabb and alt_deabb and _cm._negation_conflict(source_deabb, alt_deabb):
            spec_verdict = "conflict"
            conf_f *= 0.5
        if (
            source_deabb
            and alt_deabb
            and (
                (
                    _cm._SCOPE_EXEC_RE.search(q_scored)
                    and re.search(r"\bдоставк\w*", q_scored)
                    and _cm._SCOPE_EXEC_RE.search(_cm._head_text(alt_deabb.lower()))
                    and not re.search(r"\bдоставк\w*", alt_deabb.lower())
                )
                or (
                    re.search(r"\b(?:теглен|изтеглян|опъван)\w*", q_scored)
                    and not re.search(r"\bдоставк\w*", q_scored)
                    and re.search(r"\bдоставк\w*", alt_deabb.lower())
                )
            )
        ):
            conf_f *= _cm._HEAD_MISS_FACTOR
        source_norm_exact = normalize_text(source_deabb)
        is_exact_text = (
            bool(source_norm_exact)
            and normalize_text(alt_deabb) == source_norm_exact
        )
        in_pool_flag = bool(alt.get("in_pool")) or is_exact_text
        object_agrees = "work_conflict" not in reasons_alt
        if not in_pool_flag and q_hstem is not None and q_head is not None and alt_deabb:
            from app.modules.cost_match.bulgarian import parse_work as _pw_check
            from app.modules.cost_match.work_catalog import material_covers as _mc_check

            q_pw = _pw_check(source_deabb)
            c_pw = _pw_check(alt_deabb)
            same_parsed_work = bool(
                (q_pw.object and q_pw.object == c_pw.object)
                or (q_pw.materials and (q_pw.materials & _mc_check(c_pw.materials)))
            )
            if not same_parsed_work:
                c_objs = _cm._object_stems(alt_deabb)
                shared_objs = {
                    lo for lo in q_objs
                    if lo in c_objs or any(_cm._stem_close(lo, ro) for ro in c_objs)
                }
                c_head = _cm._head_token(_cm._query_tokens(_cm._head_text(alt_deabb.lower())))
                head_ok = bool(
                    c_head is not None
                    and _cm._stem_close(_cm._head_stem(q_head), _cm._head_stem(c_head))
                )
                if not head_ok and len(shared_objs) < min(2, max(1, len(q_objs))):
                    object_agrees = False
                    conf_f *= _cm._HEAD_MISS_FACTOR
        strong_stems = in_pool_flag or conf_f >= 0.85

        canonized = bool(
            (
                in_pool_flag
                or conf_f >= 0.74
                or (conf_f >= _cm._CANON_SPEC_FLOOR and spec_verdict == "match")
                or (conf_f >= _cm._CANON_STEM_FLOOR and strong_stems)
            )
            and spec_verdict != "conflict"
            and rate_lu is not None
            and rate_lu > 0
            and object_agrees
            and "unit_mismatch" not in reasons_alt
            and "work_conflict" not in reasons_alt
        )
        # #2d (#CANON): Unrelated items (wrong object, incompatible unit,
        # conflicting spec/work, or demoted <= 0.35) cannot populate the
        # Candidates hub.
        if (
            not object_agrees
            or spec_verdict == "conflict"
            or "work_conflict" in reasons_alt
            or (position_unit and rate_lu is None)
            or (not canonized and conf_f <= 0.35)
        ):
            continue
        corpus_list.append(
            {
                "cost_item_id": str(alt.get("cost_item_id") or ""),
                "code": code,
                "description": str(alt.get("description") or "")[:200],
                "unit": alt_unit,
                "rate": str(alt.get("rate") or "0"),
                "currency": str(alt.get("currency") or "EUR"),
                "score": str(round(conf_f, 4)),
                "spec_verdict": spec_verdict,
                "canonized": canonized,
                "rate_line_unit": rate_lu,
                "price_as_of": str(alt.get("price_as_of") or ""),
                "_in_pool": in_pool_flag,
                "_is_exact": is_exact_text,
            }
        )
    non_conflict = [c for c in corpus_list if c["spec_verdict"] != "conflict"]
    conflict_rows = [c for c in corpus_list if c["spec_verdict"] == "conflict"]
    if non_conflict:
        if any(c["canonized"] for c in non_conflict):
            corpus_list = non_conflict
        else:
            corpus_list = non_conflict + conflict_rows[: max(0, ALTERNATIVES_KEPT - len(non_conflict))]
    for c in corpus_list:
        c.pop("_in_pool", None)
        c.pop("_is_exact", None)
    corpus_list.sort(
        key=lambda c: (
            0 if (c["canonized"] and float(c["score"]) >= 0.95) else (1 if c["canonized"] else 2),
            -float(c["score"]),
            c["code"],
        )
    )
    corpus_list = corpus_list[:ALTERNATIVES_KEPT]
    canon_init = [c for c in corpus_list if c["canonized"] and c["rate_line_unit"] and float(c["rate_line_unit"]) > 0]
    if len(canon_init) > 1:
        q_fold = normalize_text(_deabb(str(source_deabb or "").lower()))
        twins = [
            c for c in canon_init
            if normalize_text(_deabb(str(c.get("description") or "").lower())) == q_fold
        ]
        if twins:
            keep_ids = {id(c) for c in twins}
            for c in canon_init:
                if id(c) not in keep_ids:
                    c["canonized"] = False
    canon_members = [c for c in corpus_list if c["canonized"] and c["rate_line_unit"]]
    canon_rates = sorted(float(c["rate_line_unit"]) for c in canon_members)
    sek_norm = None
    sek_median = None
    sek_conflict = False
    # Hooked-consensus apply: canon members carrying norm_refs pin the price
    # to the norm's pool median (per-unit). One distinct norm across hooked
    # members -> apply; conflicting hooks -> vote-median stands, flagged.
    hooked_norms = sorted({str(nr) for c in canon_members for nr in (c.get("norm_refs") or [])})
    if len(hooked_norms) == 1:
        pools = _sek_pools()
        cand_unit = str(canon_members[0].get("unit") or "").strip().lower() if canon_members else ""
        unit_key = f"{hooked_norms[0]}|{cand_unit}"
        pool = pools.get(unit_key) or pools.get(hooked_norms[0])
        if not pool:
            for k, v in pools.items():
                if k.startswith(f"{hooked_norms[0]}|") and v.get("median"):
                    pool = v
                    break
        if pool and pool.get("median"):
            sek_norm = hooked_norms[0]
            sek_median = float(pool["median"])
    elif len(hooked_norms) > 1:
        sek_conflict = True
    if sek_median:
        med_val = sek_median
    elif len(canon_rates) < 2:
        med_val = None
    else:
        dice_k = f"{source_deabb}|" + "|".join(sorted(str(c.get("code") or "") for c in canon_members))
        med_val = _cm.compute_canon_price(canon_rates, seed_key=dice_k)
    prev_prec = (
        existing_suggestion.get("precedents")
        if isinstance(existing_suggestion, dict)
        and isinstance(existing_suggestion.get("precedents"), list)
        else []
    )
    return {
        "corpus": corpus_list,
        "median": {
            "median": med_val,
            "currency": project_currency or "EUR",
            "n_canonized": len(canon_members),
            "n_fresh": len(canon_members),
            "n_excluded_currency": 0,
            "stale": False,
            "codes": [c["code"] for c in canon_members],
            **({"basis": f"sek_norm:{sek_norm}", "sek_norm": sek_norm} if sek_norm else {}),
            **({"sek_norm_conflict": True} if sek_conflict else {}),
        },
        "precedents": prev_prec,
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def _same_quote_key(text: str | None, unit: str | None, rate) -> tuple[str, str, float | None]:
    """Echo-collapse key: same wording at the same rate is one observation.

    Echo dedupe is ``(normalized_desc, folded_unit, round(rate, 2))`` — the
    rate is part of the key so rival bids at different prices NEVER merge;
    they stay separate voters and separate reviewer options.
    """
    from app.modules.cost_match.matcher import _fold_unit_key

    r = _parse_rate(rate)
    rk = round(float(r), 2) if (r is not None and r > 0) else None
    desc = str(text or "")
    u = str(unit or "")
    return (
        normalize_text(desc) or re.sub(r"[\s.,;:-]+", " ", desc.strip().lower()),
        normalize_unit(u) or _fold_unit_key(u) or u.strip().lower(),
        rk,
    )


def _is_learned_echo(payload: dict) -> bool:
    """Whether a row's price is borrowed authority - a re-asserted ruling.

    Echoes (``estimate_confirmed`` CONF rows, and anything tagged
    ``match_confirmation``) re-declare another row's price, so they get
    checked against the book for divergence and are demoted on weak origin.
    One exception: an echo whose stored wording IS this line verbatim
    (``_learned_echo_is_verbatim`` -> ``learned_replay``) is authored
    evidence - a person's own prior ruling on exactly this work - and may
    claim the exact tier and vote like any corpus row. An
    ``operator_pricelist`` row carries ``learned_from`` only as ingest
    provenance (``manual_ruling``/``position_rate_edit`` record HOW the
    price entered) - the row IS the declaration, not an echo of one.
    """
    if str(payload.get("origin_kind") or "") == "match_confirmation":
        return True
    return (
        str(payload.get("source") or "") == "estimate_confirmed"
        and bool(payload.get("learned_from"))
    )


def _learned_echo_is_verbatim(
    description: str, unit: str | None, candidate: Any, payload: dict
) -> bool:
    """Whether a learned row IS this line - a person's prior ruling on it.

    The row's stored wording equals the line's own text after the same
    deabbreviation the learning path applied, and its measure converts to
    the line's at factor one - same words priced per another measure are
    another line. Only then is the echo an authored ruling on exactly this
    work rather than an approximate look-alike.
    """
    if not _is_learned_echo(payload):
        return False
    stored = str(payload.get("display_text") or "")
    if not stored:
        return False
    from app.modules.cost_match.bulgarian import deabbreviate

    if normalize_text(deabbreviate(description)) != normalize_text(stored):
        return False
    return unit_rate_factor(candidate.unit, unit) == Decimal(1)


def _prefer_own_declared(
    scored: dict[str, Any], position_id: uuid.UUID | None
) -> dict[str, Any]:
    """Anchor a tied verbatim cohort on the line's own declared price.

    A BOQ position the operator already priced mints ``OPR-<position_id>``:
    that row is this line's own declaration, not a suggestion. When several
    byte-identical twins carry different rates (two positions priced the same
    work at 35 and 65), input order would otherwise suggest the SIBLING's
    price - confirming it would silently overwrite this line's declared
    figure. The own row wins among verbatim equals; the disagreement flag
    still stands, so a person still arbitrates between the two prices.
    An own row that is not an ``exact_match`` twin of the current text is
    stale (the description drifted after the price was fed) and never
    overrides evidence.
    """
    if position_id is None:
        return scored
    own_code = f"OPR-{position_id}"
    if str(scored.get("suggested_code") or "") == own_code:
        return scored
    for alt in scored.get("alternatives") or []:
        if str(alt.get("code") or "") != own_code:
            continue
        if "exact_match" not in (alt.get("reason_codes") or []):
            return scored
        rate = _parse_rate(str(alt.get("rate") or ""))
        if rate is None or rate <= 0:
            return scored
        out = dict(scored)
        out["suggested_code"] = own_code
        out["suggested_description"] = str(alt.get("description") or "")
        out["suggested_unit"] = str(alt.get("unit") or scored.get("suggested_unit") or "")
        out["suggested_rate"] = rate
        out["suggested_currency"] = str(alt.get("currency") or scored.get("suggested_currency") or "")
        try:
            out["suggested_cost_item_id"] = (
                uuid.UUID(str(alt["cost_item_id"])) if alt.get("cost_item_id") else None
            )
        except (TypeError, ValueError):
            out["suggested_cost_item_id"] = scored.get("suggested_cost_item_id")
        reasons = list(out.get("reason_codes") or [])
        if "position_declared_price" not in reasons:
            reasons.append("position_declared_price")
        out["reason_codes"] = reasons
        return out
    return scored


def _is_book_voter(
    cand: Candidate,
    score: MatchScore,
    suggested_item: Candidate,
    q_work=None,
) -> bool:
    """Whether a pool row may vote on the corpus same-work price.

    A median only means something across the same work: the voter must
    fully answer the ask (no ``work_incomplete`` - it does not out-
    vocabulary the bill and is not missing a blocking spec) and carry no
    declared contradiction. Rows the bill out-specifies - a grille asked
    of a drain cover, an opening masonry asked of wall masonry - cannot
    impeach a declared rate they never priced. Neither can rows merely
    silent on a queried dimension ("refined"): a ф160-ask's silent row
    does not price ф160 work, it prices unlabelled work. Declared-price
    provenance (pricelist entry vs confirmed ruling) is not a vote
    qualification - every same-work corpus row votes once.
    """
    if not (
        cand is not suggested_item
        and isinstance(cand.payload, dict)
        and not score.factors.get("work_incomplete")
        and not score.factors.get("work_conflict")
        and not score.factors.get("spec_conflict")
        and not score.factors.get("domain_conflict")
        and not score.factors.get("unit_mismatch")
    ):
        return False
    if q_work is not None:
        if (
            cand.unit
            and suggested_item.unit
            and unit_rate_factor(cand.unit, suggested_item.unit) is None
        ):
            return False
        from app.modules.cost_match.matcher import _refine_dim_value
        from app.modules.cost_match.work_catalog import canonical_work
        c_work = canonical_work(cand.text)
        for item in score.reasons:
            if item.startswith(("unexplained:", "unexplained_extra:")):
                return False
            if not item.startswith("work_"):
                continue
            if _refine_dim_value(item, q_work) - _refine_dim_value(item, c_work):
                # Query declares a dimension the voter never answers.
                return False
    return True


def _book_price_median(
    scored_all: list[tuple[Candidate, MatchScore]],
    suggested_item: Candidate,
    q_work=None,
) -> tuple[Decimal, int] | None:
    """Median rate of the strongest same-work rows in the scored pool.

    Only evidence-grade rows count - confidence above zero, best five by
    score, and only rows that answer the ask (see ``_is_book_voter``) so
    conf=0 noise and foreign work cannot skew the median either. Returns
    ``(median, votes)`` or ``None`` when the pool holds no usable
    same-work evidence.
    """
    book: list[tuple[float, Decimal]] = []
    seen_tnd: set[str] = set()
    for cand, score in scored_all:
        if not _is_book_voter(cand, score, suggested_item, q_work):
            continue
        code = str((cand.payload or {}).get("code") or "")
        if code.startswith("TND-"):
            base_code = code[:-1] if code.endswith("n") else code
            if base_code in seen_tnd:
                continue
            seen_tnd.add(base_code)
        rate = suggestion_rate(cand)
        conf = score.confidence
        if rate is not None and rate > 0 and conf and float(conf) > 0:
            book.append((float(conf), rate))
    book.sort(key=lambda pair: (-pair[0], pair[1]))
    book_rates = sorted(rate for _, rate in book[:5])
    if not book_rates:
        return None
    mid = len(book_rates) // 2
    median = (
        book_rates[mid] if len(book_rates) % 2
        else (book_rates[mid - 1] + book_rates[mid]) / 2
    )
    return median, len(book_rates)


class CostMatchService:
    """Persisting, scoring and reviewing cost-match runs."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.run_repo = MatchRunRepository(session)
        self.result_repo = MatchResultRepository(session)
        self.decision_repo = MatchDecisionRepository(session)
        self.base_repo = CostBaseRepository(session)
        self._spread_cache: dict[tuple[str, str, str], dict[str, float] | None] = {}
        self._precedent_index: dict[tuple[str, str], list[dict[str, Any]]] | None = None
        self._precedent_indices: dict[Any, dict[tuple[str, str], list[dict[str, Any]]]] = {}
        self._precedent_lock: asyncio.Lock | None = None

    # ── creating and scoring a run ──────────────────────────────────────

    async def create_run(
        self,
        data: MatchRunCreate,
        *,
        created_by: uuid.UUID | None = None,
        on_line_done=None,
        scored_cache: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    ) -> MatchRun:
        """Score a submitted batch and persist the run with all its results.

        Identical lines are retrieved and scored once and the outcome is
        copied onto each of them. A pasted bill repeats itself constantly
        (the same "reinforced concrete C30/37" on eight floors), and scoring
        it eight times would multiply the database work for an answer that is
        deterministic anyway.

        Args:
            data: The batch, plus the cost base it is being priced against.
            created_by: The user submitting it, recorded on the run.

        Returns:
            The persisted run. Its results are queried through the repository,
            never through ``run.results`` - that relationship refuses lazy SQL
            by design.
        """
        run = MatchRun(
            project_id=data.project_id,
            name=data.name,
            source_label=data.source_label,
            source_locale=data.source_locale or "en",
            cost_source=data.cost_source,
            region=data.region,
            catalog_id=data.catalog_id,
            item_count=len(data.lines),
            candidate_limit=data.candidate_limit,
            created_by=created_by,
            tenant_id=data.tenant_id,
            notes=data.notes,
        )
        await self.run_repo.create(run)

        if scored_cache is None:
            scored_cache = {}
        # BOQ-driven runs pin their lines to positions in notes order, which
        # is what lets a verbatim twin minted from the line itself
        # (``OPR-<position_id>``) anchor its own suggestion.
        try:
            position_ids = (json.loads(data.notes or "{}") or {}).get("positions") or []
        except (TypeError, ValueError):
            position_ids = []
        rows: list[MatchResult] = []
        import os as _os_par

        if _os_par.environ.get("OE_MATCHER_V2") == "1":
            # Score distinct lines concurrently through the v2 process pool.
            # Content is unchanged by construction: identical text still lands
            # in scored_cache exactly once, and rows are rebuilt afterwards in
            # the bill's original order, so the result stream is
            # byte-identical to iterating serially - only wall time moves.
            keys = [
                (
                    normalize_text(line.description),
                    normalize_unit(line.unit) or normalize_text(line.unit),
                    (line.source_ref or "").strip().lower(),
                )
                for line in data.lines
            ]
            first_row: dict[tuple[str, str, str], Any] = {}
            todo: list[tuple[str, str, str]] = []
            for key, line in zip(keys, data.lines):
                if key in scored_cache or key in first_row:
                    continue
                first_row[key] = line
                todo.append(key)

            rows_of_key: dict[tuple[str, str, str], list[int]] = {}
            for idx0, key in enumerate(keys):
                rows_of_key.setdefault(key, []).append(idx0 + 1)

            if todo:
                from app.modules.accounts.pricing import allowed_catalog_keys

                pre_allowed = await allowed_catalog_keys(self.session)

                async def _score_distinct(key: tuple[str, str, str]) -> tuple[str, str, str]:
                    ln = first_row[key]
                    scored_cache[key] = await self._score_line(
                        description=ln.description,
                        unit=ln.unit,
                        source_ref=ln.source_ref,
                        run=run,
                        allowed_catalogs=pre_allowed,
                        skip_precedent=True,
                    )
                    return key

                is_bidder = bool(_run_bidder(run))
                tasks = [asyncio.ensure_future(_score_distinct(key)) for key in todo]
                for fut in asyncio.as_completed(tasks):
                    try:
                        key = await fut
                    except Exception:
                        # failure folded into the honest-unmatched sweep below;
                        # progress for its rows must not die with the task
                        continue
                    if on_line_done is not None:
                        scored = scored_cache[key]
                        will_rescue = (
                            not is_bidder
                            and (
                                scored.get("suggested_rate") is None
                                or scored.get("tier") == TIER_UNMATCHED
                            )
                        )
                        if not will_rescue:
                            for row_index in rows_of_key[key]:
                                on_line_done(row_index, scored)
                    await asyncio.sleep(0)
                for t, key in zip(tasks, todo):
                    res = t.exception()
                    if res is None:
                        continue
                    logger.error("v2 scoring failed for line %r: %r", key, res)
                    scored_cache[key] = {
                        "tier": TIER_UNMATCHED,
                        "confidence": Decimal("0").quantize(_CONFIDENCE_PLACES),
                        "tie": False,
                        "hint_code": "scoring_error",
                        "reason_codes": ["scoring_error"],
                        "factors": {"scoring_error": 1.0},
                        "alternatives": [],
                        "suggested_cost_item_id": None,
                        "suggested_code": "",
                        "suggested_description": "",
                        "suggested_unit": "",
                        "suggested_rate": None,
                        "suggested_currency": "",
                    }
                    if is_bidder and on_line_done is not None:
                        for row_index in rows_of_key[key]:
                            on_line_done(row_index, scored_cache[key])
                if not is_bidder:
                    unmatched_keys = [
                        k
                        for k in todo
                        if scored_cache[k].get("suggested_rate") is None
                        or scored_cache[k].get("tier") == TIER_UNMATCHED
                    ]
                    if unmatched_keys:
                        pre_currency = await self._project_currency(run.project_id)
                        for k in unmatched_keys:
                            ln = first_row[k]
                            scored_cache[k] = await self._with_operator_precedent(
                                scored_cache[k],
                                ln.description,
                                ln.unit,
                                run,
                                project_currency=pre_currency,
                            )
                            if on_line_done is not None:
                                for row_index in rows_of_key[k]:
                                    on_line_done(row_index, scored_cache[k])
            for index, line in enumerate(data.lines, start=1):
                scored = scored_cache[keys[index - 1]]
                if index <= len(position_ids):
                    try:
                        scored = _prefer_own_declared(scored, uuid.UUID(str(position_ids[index - 1])))
                    except (TypeError, ValueError):
                        pass
                if on_line_done is not None:
                    on_line_done(index, scored)
                if index % 8 == 0:
                    await asyncio.sleep(0)
                rows.append(
                    MatchResult(
                        run_id=run.id,
                        project_id=run.project_id,
                        line_no=index,
                        source_ref=line.source_ref,
                        source_description=line.description,
                        source_unit=line.unit,
                        source_quantity=line.quantity,
                        **scored,
                    )
                )
            await self.result_repo.bulk_create(rows)
            run._in_memory_results = rows  # type: ignore[attr-defined]
        else:
            for index, line in enumerate(data.lines, start=1):
                key = (
                    normalize_text(line.description),
                    normalize_unit(line.unit) or normalize_text(line.unit),
                    (line.source_ref or "").strip().lower(),
                )
                if key not in scored_cache:
                    scored_cache[key] = await self._score_line(
                        description=line.description,
                        unit=line.unit,
                        source_ref=line.source_ref,
                        run=run,
                    )
                scored = scored_cache[key]
                if index <= len(position_ids):
                    try:
                        scored = _prefer_own_declared(scored, uuid.UUID(str(position_ids[index - 1])))
                    except (TypeError, ValueError):
                        pass
                if on_line_done is not None:
                    on_line_done(index, scored)
                if index % 8 == 0:
                    await asyncio.sleep(0)
                rows.append(
                    MatchResult(
                        run_id=run.id,
                        project_id=run.project_id,
                        line_no=index,
                        source_ref=line.source_ref,
                        source_description=line.description,
                        source_unit=line.unit,
                        source_quantity=line.quantity,
                        **scored,
                    )
                )
            await self.result_repo.bulk_create(rows)
            run._in_memory_results = rows  # type: ignore[attr-defined]

        counts = _counts_from_rows(rows)
        event_bus.publish_detached(
            events.MATCH_COMPLETED,
            {
                "run_id": str(run.id),
                "project_id": str(run.project_id),
                "item_count": run.item_count,
                "exact": counts.exact,
                "high_confidence": counts.high_confidence,
                "needs_review": counts.needs_review,
                "unmatched": counts.unmatched,
                "tenant_id": str(run.tenant_id) if run.tenant_id else None,
            },
            source_module=events.SOURCE_MODULE,
        )
        return run

    # ── operator precedent lane ─────────────────────────────────────────
    #
    # A ruling dies at the BOQ boundary today: ``_propagate_to_duplicates``
    # carries a decision to identical lines of the SAME run only, and the
    # corpus write-freeze means a typed or confirmed price never becomes a
    # corpus row. The result is the measured failure this lane closes - a
    # bill re-imported with the same work asks every question again.
    #
    # The precedent lane reads the operator's own priced positions as
    # evidence: any position whose ``price_basis`` is a human-set value
    # (``_HUMAN_BASES`` - typed rates, confirmations, overrides, declared
    # bases) and whose rate is positive becomes a precedent for the
    # canonical signature + folded unit it was priced under. Corpus rows
    # are never written; the suggestion still lands ``needs_review`` so a
    # person rules, and the ruling itself is recorded ``manual`` - which
    # keeps it inside ``_HUMAN_BASES`` and lets the next bill inherit it.

    @staticmethod
    def _precedent_sig_key(description: str, unit: str) -> tuple[str, str]:
        """(signature hash, folded unit) - the "same work, same unit" key."""
        from app.modules.cost_match.sign import sign
        from app.modules.cost_match.vocab.units_bg import _fold_unit_key

        sig = sign(description, unit or None)
        payload = {
            k: v for k, v in sig.as_dict().items() if k != "dict_hash"
        }
        sig_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=list).encode()
        ).hexdigest()
        unit_key = (
            normalize_unit(unit)
            or _fold_unit_key(unit or "")
            or (unit or "").strip().lower()
        )
        return sig_hash, unit_key

    async def _operator_precedent_index(
        self, tenant_id: Any = None
    ) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """Human-priced positions grouped by canonical signature + unit.

        Built once per service instance (and tenant scope) on first unmatched line;
        the scan is one joined SELECT over ``oe_boq_position`` and ``sign`` is
        lru-cached, so a run pays the cost a single time. Tenant-scoping prevents
        another tenant's imported BOQs from leaking into this run's precedents.
        """
        if tenant_id is None and self._precedent_index is not None:
            return self._precedent_index
        cached = self._precedent_indices.get(tenant_id)
        if cached is not None:
            return cached
        if self._precedent_lock is None:
            self._precedent_lock = asyncio.Lock()
        async with self._precedent_lock:
            if tenant_id is None and self._precedent_index is not None:
                return self._precedent_index
            cached = self._precedent_indices.get(tenant_id)
            if cached is not None:
                return cached
            from app.modules.boq.models import BOQ, Position
            from app.modules.projects.models import Project

            stmt = (
                select(
                    Position.id,
                    Position.description,
                    Position.unit,
                    Position.unit_rate,
                    Position.price_basis,
                    Position.boq_id,
                    Project.currency,
                )
                .join(BOQ, Position.boq_id == BOQ.id)
                .join(Project, BOQ.project_id == Project.id)
                .where(Position.price_basis.in_(sorted(_HUMAN_BASES)))
            )
            if tenant_id is not None and hasattr(Project, "tenant_id"):
                stmt = stmt.where(Project.tenant_id == tenant_id)
            rows = (await self.session.execute(stmt)).all()
            index: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for pos_id, desc, unit, rate_raw, basis, boq_id, currency in rows:
                rate = _parse_rate(rate_raw)
                if rate is None or rate <= 0 or not (desc or "").strip():
                    continue
                try:
                    key = self._precedent_sig_key(desc, unit or "")
                except Exception:
                    continue
                index.setdefault(key, []).append(
                    {
                        "rate": rate,
                        "currency": (currency or "").strip().upper(),
                        "basis": basis or "",
                        "position_id": pos_id,
                        "boq_id": boq_id,
                        "description": desc,
                        "unit": unit or "",
                    }
                )
            self._precedent_indices[tenant_id] = index
            if tenant_id is None:
                self._precedent_index = index
            return index

    async def _project_currency(self, project_id: uuid.UUID) -> str:
        """Fetch only Project.currency without hydrating Project selectin relations."""
        try:
            from app.modules.projects.models import Project

            val = (
                await self.session.execute(
                    select(Project.currency).where(Project.id == project_id)
                )
            ).scalar_one_or_none()
            return val.strip().upper() if isinstance(val, str) else ""
        except Exception:
            return ""

    async def _operator_precedent(
        self,
        description: str,
        unit: str,
        run: MatchRun,
        *,
        project_currency: str | None = None,
    ) -> dict[str, Any] | None:
        """The best operator precedent for one line, or None.

        Currency is the honesty gate: a precedent priced in a currency the
        run's project cannot reach through the fixed BGN/EUR peg is not
        evidence for this bill. Divergent precedent rates are kept visible
        - the median is offered and ``precedent_price_spread`` flags that
        operators disagreed, so the reviewer sees the disagreement instead
        of inheriting whichever row sorted first.
        """
        index = await self._operator_precedent_index(
            tenant_id=getattr(run, "tenant_id", None)
        )
        entries = index.get(self._precedent_sig_key(description, unit or ""))
        if not entries:
            return None

        resolved_currency = (
            project_currency.strip().upper()
            if project_currency is not None
            else await self._project_currency(run.project_id)
        )

        usable = [
            e
            for e in entries
            if not e["currency"]
            or e["currency"] == resolved_currency
            or e["currency"] in _FIXED_CURRENCY_RATES
        ]
        if not usable:
            return None

        rates = sorted({e["rate"] for e in usable})
        if len(rates) == 1:
            chosen_rate = rates[0]
        else:
            mid = len(rates) // 2
            chosen_rate = (
                rates[mid]
                if len(rates) % 2
                else (rates[mid - 1] + rates[mid]) / 2
            )
        rep = min(usable, key=lambda e: abs(e["rate"] - chosen_rate))
        return {
            "rate": chosen_rate,
            "currency": rep["currency"] or resolved_currency or "EUR",
            "description": rep["description"],
            "unit": rep["unit"] or unit or "",
            "basis": rep["basis"],
            "position_id": rep["position_id"],
            "boq_id": rep["boq_id"],
            "count": len(usable),
            "contested": len(rates) > 1,
        }

    async def _with_operator_precedent(
        self,
        scored: dict[str, Any],
        description: str,
        unit: str,
        run: MatchRun,
        *,
        project_currency: str | None = None,
    ) -> dict[str, Any]:
        """Fill the void an unmatched line leaves with operator precedent.

        Only fires when the corpus offered nothing usable - a real
        suggestion is never displaced. The precedent rides the suggestion
        fields with ``suggested_cost_item_id=None`` (it is a position, not
        a corpus row) at ``needs_review`` tier: visible, confirmable as a
        manual-rate ruling, never auto-applied.
        """
        if scored.get("suggested_rate") is not None and scored.get("tier") != TIER_UNMATCHED:
            return scored
        try:
            prec = await self._operator_precedent(
                description, unit, run, project_currency=project_currency
            )
        except Exception:
            logger.warning("operator precedent lookup failed", exc_info=True)
            return scored
        if prec is None:
            return scored
        factors = dict(scored.get("factors") or {})
        reasons = list(scored.get("reason_codes") or [])
        factors.update(
            {
                "precedent_count": prec["count"],
                "precedent_position_id": str(prec["position_id"]),
                "precedent_boq_id": str(prec["boq_id"]),
                "precedent_basis": prec["basis"],
            }
        )
        reasons.append("operator_precedent")
        if prec["contested"]:
            factors["precedent_price_spread"] = 1.0
            reasons.append("precedent_price_spread")
        return {
            **scored,
            "tier": TIER_NEEDS_REVIEW,
            # One prior human ruling is real but unconfirmed evidence -
            # below the corpus bands, above honest silence.
            "confidence": Decimal("0.6000").quantize(_CONFIDENCE_PLACES),
            "hint_code": scored.get("hint_code") or "operator_precedent",
            "reason_codes": reasons,
            "factors": factors,
            "suggested_cost_item_id": None,
            "suggested_code": "",
            "suggested_description": prec["description"],
            "suggested_unit": prec["unit"],
            "suggested_rate": prec["rate"],
            "suggested_currency": prec["currency"],
        }

    async def _score_line(
        self,
        *,
        description: str,
        unit: str,
        source_ref: str,
        run: MatchRun,
        allowed_catalogs: Any = ...,
        project_currency: str | None = None,
        skip_precedent: bool = False,
    ) -> dict[str, Any]:
        """Retrieve, score and shape one distinct line into result columns.

        Retrieval is bounded by the run's ``candidate_limit``; the code
        lookup, when the foreign bill carried one, adds at most one more row
        and is placed first so a tie with a code hit resolves toward it. The
        code never decides the tier on its own - it only widens what the
        matcher gets to look at.
        """
        from app.modules.cost_match.bulgarian import is_bulgarian, is_structural
        from app.modules.cost_match.work_context import is_work_fragment

        if is_structural(description) or is_work_fragment(description):
            reason = 'work_context_missing' if is_work_fragment(description) else 'structural_row'
            return {
                "tier": TIER_UNMATCHED,
                "confidence": Decimal("0").quantize(_CONFIDENCE_PLACES),
                "tie": False,
                "hint_code": reason,
                "reason_codes": [reason],
                "factors": {reason: 1.0},
                "alternatives": [],
                "suggested_cost_item_id": None,
                "suggested_code": "",
                "suggested_description": "",
                "suggested_unit": "",
                "suggested_rate": None,
                "suggested_currency": "",
            }
        import os as _os_v2
        import time as _t_tele
        if _os_v2.environ.get("OE_MATCHER_V2") == "1":
            # V2 semantic lane: deterministic signatures + veto gates over the
            # whole signed corpus. The card's rung becomes the display tier;
            # unresolved stays unresolved - nothing is guessed. The proposal
            # goes to the process pool first (parallel CPU); a broken or
            # missing pool degrades to the in-process path, never an error.
            from app.modules.cost_match import v2_adapter, v2_pool

            pin = _run_bidder(run)
            pin_key = pin["key"] if pin else None
            # Audit phase 3: this account's catalogs (plus the shared market)
            # are the only voters; another account's confirmed prices never
            # enter this cell. None = unrestricted (platform admin / no request).
            if allowed_catalogs is ...:
                from app.modules.accounts.pricing import allowed_catalog_keys

                allowed = await allowed_catalog_keys(self.session)
            else:
                allowed = allowed_catalogs
            pooled = await v2_pool.propose_pooled(description, unit or None, pin_key, allowed)
            if pooled is None:
                await v2_adapter.ensure_loaded()
                card = await asyncio.to_thread(
                    v2_adapter.propose, description, unit or None, None, pin_key, allowed
                )
                pooled = v2_adapter.card_to_scored(card)
            if pin or skip_precedent:
                # A pinned run prices from that company's own offers only -
                # the operator's precedent is not the company's price.
                return pooled
            return await self._with_operator_precedent(
                pooled, description, unit, run, project_currency=project_currency
            )

        _lt = getattr(self, "_line_t", None)
        if _lt is None:
            self._line_t = _lt = {}
        _tt = _t_tele.perf_counter()

        def _stage(name: str, t0: float) -> float:
            rec = _lt.setdefault(name, [0, 0.0])
            now = _t_tele.perf_counter()
            rec[0] += 1
            rec[1] += now - t0
            return now

        items = await self.base_repo.find_candidates(
            description,
            cost_source=run.cost_source,
            region=run.region,
            catalog_id=run.catalog_id,
            unit=unit,
            limit=run.candidate_limit,
        )
        _tt = _stage("recall", _tt)
        # Semantic recall: the lexical predicate alone misses paraphrased or
        # differently-worded bill lines ("Разрушаване ... с багер-чук"). The
        # embedding index only widens the candidate pool - tiering stays
        # deterministic in best_match below, which is the same contract the
        # code lookup above follows.
        items = await self._vector_candidates(description, items, run=run)
        _tt = _stage("vector", _tt)
        # Semantic patterns are a per-(description, run) read - fetch once
        # here instead of once inside _remembered_candidates and again
        # inside _pattern_priors, which used to run the same 3-table join
        # up to three times per scored line.
        bg = is_bulgarian(description)
        patterns = await self._semantic_patterns(description, run) if bg else []
        _tt = _stage("patterns", _tt)
        remembered = await self._remembered_candidates(description, run, patterns)
        _tt = _stage("remembered", _tt)
        seen_items = {item.id for item in items}
        items.extend(item for item in remembered if item.id not in seen_items)
        if source_ref:
            coded = await self.base_repo.find_by_code(
                source_ref,
                cost_source=run.cost_source,
                region=run.region,
                catalog_id=run.catalog_id,
            )
            _tt = _stage("code", _tt)
            if coded is not None and all(existing.id != coded.id for existing in items):
                from app.modules.cost_match.retrieval_bg import retrieval_plan

                evidence = _to_candidate(coded, 'bg' if is_bulgarian(description) else run.source_locale)
                if not is_bulgarian(description) or retrieval_plan(description).matches(evidence.text):
                    items = [coded, *items]

        cand_locale = 'bg' if is_bulgarian(description) else run.source_locale
        cand_cache = getattr(self, "_cand_obj_cache", None)
        if cand_cache is None:
            cand_cache = {}
            self._cand_obj_cache = cand_cache
        candidates: list[Candidate] = []
        for item in items:
            ck = (item.id, cand_locale)
            c_obj = cand_cache.get(ck)
            if c_obj is None:
                c_obj = _to_candidate(item, cand_locale)
                cand_cache[ck] = c_obj
            candidates.append(c_obj)
        priors = await self._pattern_priors(
            description, candidates, run, patterns=patterns
        )
        _tt = _stage("priors", _tt)
        for cand in candidates:
            prior = priors.get(cand.ref, 1.0)
            if prior != 1.0 and isinstance(cand.payload, dict):
                cand.payload["pattern_prior"] = prior
        outcome = await asyncio.to_thread(
            best_match,
            description,
            candidates,
            query_unit=unit,
            locale=run.source_locale,
            top_n=ALTERNATIVES_KEPT,
        )
        _stage("score", _tt)

        scored_all = outcome.scored_all or outcome.alternatives
        # The review queue shows a decision, not the phone book: at most
        # ALTERNATIVES_KEPT rows, and only ones a person could plausibly
        # confirm. Hard-zeroed rows carry a declared contradiction (domain,
        # object, spec) - they are evidence of what the line is NOT, and
        # the picker is no place for them.
        # Identical text at an identical rate is a corpus copy, not a second
        # option - collapse it so distinct evidence is not pushed out of the
        # kept slots. Same text at a DIFFERENT rate stays: canonical price
        # disagreement must remain visible to the reviewer.

        alt_groups: dict[tuple[str, str, float | None], list[tuple[Candidate, MatchScore]]] = {}
        alt_order: list[tuple[str, str, float | None]] = []
        for cand, score in scored_all:
            # A unit-vetoed row is quarantined evidence, not a review
            # option - a pattern prior must not pull it back into the
            # picker (the ruling lane is the only authority that may still
            # pair across dimensions).
            if "unit_veto" in score.reasons:
                continue
            if not (score.confidence > 0 or score.factors.get("pattern_prior")):
                continue
            key = _same_quote_key(cand.text, cand.unit, suggestion_rate(cand))
            if key not in alt_groups:
                alt_groups[key] = []
                alt_order.append(key)
            alt_groups[key].append((cand, score))
        plausible = [alt_groups[key][0] for key in alt_order]
        seen_alt_keys: set[tuple[str, str]] = {(k[0], k[1]) for k in alt_groups.keys()}
        # When no confident match exists, surface same-object/same-material
        # candidates whose only work_conflict was a numeric spec difference
        # (e.g. PVC ф16 for PVC ф15, or 2см vs 5см joint filler) as advisory
        # spec_conflict rows so the operator sees the closest size in the
        # family rather than unrelated noise.
        if len(plausible) < ALTERNATIVES_KEPT:
            import dataclasses
            import re as _re_alt

            from app.modules.cost_match.bulgarian import parse_work as _pw_alt
            from app.modules.cost_match.work_catalog import material_covers as _mc_alt

            q_pw_alt = _pw_alt(description)
            q_nums_alt = [float(x) for x in _re_alt.findall(r"\d+(?:\.\d+)?", description)]
            adv_pool = []
            for cand, score in scored_all:
                if score.confidence > 0:
                    continue
                w_conflicts = [r for r in score.reasons if r.startswith("work_") and "conflict" in r]
                if not w_conflicts or not all(r.startswith("work_spec_conflict:") for r in w_conflicts):
                    continue
                c_pw_alt = _pw_alt(cand.text or "")
                if not (
                    (q_pw_alt.object and q_pw_alt.object == c_pw_alt.object)
                    or (q_pw_alt.materials and (q_pw_alt.materials & _mc_alt(c_pw_alt.materials)))
                ):
                    continue
                c_nums_alt = [float(x) for x in _re_alt.findall(r"\d+(?:\.\d+)?", cand.text or "")]
                num_dist = (
                    min(abs(qn - cn) for qn in q_nums_alt for cn in c_nums_alt)
                    if (q_nums_alt and c_nums_alt)
                    else 999.0
                )
                unit_ok = "unit_mismatch" not in score.reasons
                adv_pool.append((-len(score.shared_tokens), not unit_ok, num_dist, cand, score))
            adv_pool.sort(key=lambda t: (t[0], t[1], t[2]))
            for _, _, _, cand, score in adv_pool:
                if len(plausible) >= ALTERNATIVES_KEPT:
                    break
                key = _same_quote_key(cand.text, cand.unit, suggestion_rate(cand))[:2]
                if key in seen_alt_keys:
                    continue
                seen_alt_keys.add(key)
                adv_reasons = [r for r in score.reasons if not r.startswith("work_spec_conflict:")]
                if "spec_conflict" not in adv_reasons:
                    adv_reasons.append("spec_conflict")
                adv_factors = {k: v for k, v in score.factors.items() if k != "work_conflict"}
                adv_factors["spec_conflict"] = 1.0
                adv_score = dataclasses.replace(
                    score,
                    confidence=0.48 if "unit_mismatch" not in adv_reasons else 0.36,
                    band="low",
                    factors=adv_factors,
                    reasons=adv_reasons,
                )
                plausible.append((cand, adv_score))
        # Comma-head agreement: a candidate stating the same work phrase the
        # line states before its first clause comma ("…стълб до H=5,5 м." vs
        # "…стълб", вclusions tail stripped) is the same job at first read -
        # it leads the review list. Ordering only: the score is untouched,
        # so a head twin never pretends confidence it did not earn. The
        # partition runs before the kept-slots cap so a head twin can never
        # be crowded out by tail-noise rows.
        plausible.sort(
            key=lambda cs: 0 if comma_heads_match(description, cs[0].text) else 1,
        )
        alternatives = []
        for idx_alt, (cand, score) in enumerate(plausible[:ALTERNATIVES_KEPT]):
            snapshot = _candidate_snapshot(cand, score, in_pool=cand.ref in outcome.pool_refs)
            if comma_heads_match(description, cand.text):
                snapshot['head_match'] = True
            if idx_alt < 3:
                snapshot['semantic_links'] = semantic_links(description, cand.text)
            alternatives.append(snapshot)
        if outcome.candidate is None or outcome.score is None:
            return await self._with_operator_precedent(
                {
                    "tier": TIER_UNMATCHED,
                    "confidence": Decimal("0").quantize(_CONFIDENCE_PLACES),
                    "tie": outcome.tie,
                    "hint_code": _hint_code(outcome.hint, description, candidates),
                    "reason_codes": [],
                    "factors": {},
                    "alternatives": alternatives,
                    "suggested_cost_item_id": None,
                    "suggested_code": "",
                    "suggested_description": "",
                    "suggested_unit": "",
                    "suggested_rate": None,
                    "suggested_currency": "",
                },
                description,
                unit,
                run,
            )

        confidence = _quantise_confidence(outcome.score.confidence)
        payload = outcome.candidate.payload or {}
        factors = {name: float(value) for name, value in outcome.score.factors.items()}
        reasons = list(outcome.score.reasons)

        # Scope intent: the line's verb prefix declares which price kind it
        # needs. A candidate whose stored scope contradicts it keeps its
        # evidence but pays a soft penalty, marked on the result.
        intent = query_scope_intent(description)
        scope = str(payload.get("scope") or "")
        scope_conflicted = scopes_conflict(intent, scope)
        if scope_conflicted:
            factors["scope_alignment"] = 0.0
            confidence = _quantise_confidence(confidence * _SCOPE_MISMATCH_PENALTY)
            reasons.append("scope_mismatch")
        elif intent != SCOPE_ANY and scope:
            factors["scope_alignment"] = 1.0

        # Reference-priced rows price as flagged REF: the rate stays
        # visible but the result can never sit in an auto-trusted tier.
        is_reference = (
            payload.get("provenance_status") == "pending_review"
            or payload.get("origin_kind") in _REFERENCE_ORIGINS
        )
        if is_reference:
            reasons.append("reference_price")
        tier = _tier_for(confidence, factors, has_candidate=True)
        # Reference rows apply flagged: ``corpus_reference`` basis records
        # the provenance at write time, but the auto-trusted ``exact`` label
        # is still reserved for operator-class evidence.
        if is_reference and tier == TIER_EXACT:
            tier = TIER_HIGH_CONFIDENCE
        # A confirmed ruling is a corpus row like any other: it stores the
        # line's own description plus the price a person stood behind, and
        # it contests the next identical line on the same evidence footing
        # as a pricelist entry. The tag is provenance for the reviewer,
        # not a lower class - contradictory corpus prices are what the
        # disagreement flags and the review tier exist for.
        is_learned = _is_learned_echo(payload)
        # A learned row whose stored wording IS this line - a person already
        # stood behind this exact work at this price - is authored evidence,
        # not an echo to re-judge. Weak-origin and the price-disagreement
        # guards below answer questions the person's ruling already
        # answered. The flag is re-judged on the final suggestion after a
        # pooled-median swap: it must describe the row actually offered.
        learned_replay = _learned_echo_is_verbatim(
            description, unit, outcome.candidate, payload
        )
        if is_learned:
            reasons.append("learned_ruling")
            # Self-correcting echo: a CONF row minted by rubber-stamping a
            # weak suggestion (confirm on a needs_review/unmatched line,
            # match_confirmation basis) is secondhand machine evidence, not
            # an authored ruling - it replays at review band so a person
            # re-judges it, and a better ruling can supersede. Authored
            # prices keep full strength: manual rulings, operator-declared
            # bases, and overrides are affirmative choices, not stamps.
            # A verbatim replay is the exception: the person's prior ruling
            # on this exact wording IS the re-judgement.
            if (
                not learned_replay
                and payload.get("learned_from") == "match_confirmation"
                and payload.get("learned_decision") == "confirmed"
                and str(payload.get("learned_tier") or "")
                in (TIER_NEEDS_REVIEW, TIER_UNMATCHED)
                and not payload.get("adjudicated")
            ):
                reasons.append("learned_weak_origin")
                if tier != TIER_UNMATCHED:
                    tier = TIER_NEEDS_REVIEW
        # A cross-scope price is evidence, never auto-trust: the material
        # rate that priced a work line stays needs_review so a person sees
        # the substitution instead of inheriting it silently.
        if scope_conflicted and tier != TIER_UNMATCHED:
            tier = TIER_NEEDS_REVIEW

        # Pooled composite pricing: a "доставка и монтаж" line is priced by
        # the median of its same-scope same-unit candidate pool, reported
        # against the pool member nearest the median. A diverged pool
        # (spread > 3x) likely still mixes items, so the row stays in review.
        suggested_item = outcome.candidate
        suggested_unit = outcome.candidate.unit or ""
        suggested_rate = suggestion_rate(outcome.candidate)
        suggested_payload = payload
        if outcome.median_rate is not None and outcome.median_candidate is not None:
            suggested_item = outcome.median_candidate
            suggested_payload = suggested_item.payload or {}
            suggested_unit = unit
            suggested_rate = outcome.median_rate
            factors["pool_size"] = float(outcome.pool_size)
            factors["pool_min"] = float(outcome.pool_min or 0)
            factors["pool_max"] = float(outcome.pool_max or 0)
            factors["pool_median"] = float(outcome.median_rate)
            reasons.append("pooled_median")
            # A pooled suggestion is a different corpus row than the
            # retrieval winner - re-judge the verbatim-echo ruling on the
            # row actually being offered before any demotion reads it.
            learned_replay = _learned_echo_is_verbatim(
                description, unit, suggested_item, suggested_payload
            )
            if outcome.pool_diverged:
                factors["pool_divergence"] = 1.0
                reasons.append("pool_divergence")
                if tier != TIER_UNMATCHED and not learned_replay:
                    tier = TIER_NEEDS_REVIEW
        elif outcome.pool_diverged:
            # Diverged pools produce no median (a blended figure would be no
            # supplier's real price), but the divergence itself is review
            # evidence: the corpus carries two price regimes for this line.
            factors["pool_divergence"] = 1.0
            reasons.append("pool_divergence")
            if tier != TIER_UNMATCHED and not learned_replay:
                tier = TIER_NEEDS_REVIEW

        # Duplicate-price evidence: rows sharing the winner's name and unit
        # carry a rate spread the reviewer should see rather than
        # silently inheriting whichever row won the ordering.
        spread = await self._price_spread(
            str(suggested_payload.get("display_text") or suggested_item.text),
            unit=suggested_item.unit,
            winner_source=str(suggested_payload.get("source") or ""),
        )
        if spread is not None:
            factors.update(spread)
            if spread["dup_count"] > 1:
                reasons.append("price_spread")

        if suggested_rate is not None and suggested_rate > 0:
            from app.modules.cost_match.work_catalog import canonical_work
            q_work = canonical_work(description)
            book = _book_price_median(scored_all, suggested_item, q_work)
            if book is not None:
                median, votes = book
                if not (median / Decimal("1.5") <= suggested_rate <= median * Decimal("1.5")):
                    factors["book_rate_median"] = float(median)
                    factors["book_rate_count"] = votes
                    reasons.append("corpus_rate_divergence" if not is_learned
                                   else "learned_price_divergence")

        # Semantic guard (optional, detachable): when the embedding backend
        # is enabled and the suggestion sits below the calibrated similarity
        # floor, the two texts do not mean the same thing whatever the shared
        # tokens say - demote to the review tier with the measured similarity
        # on the record. Two silences are deliberate: exact (word-for-word)
        # pairs carry the strongest possible evidence, and pairs where every
        # content concept of the line appears in the candidate head ("Pinus
        # mugo pumilio" inside "Pinus mugo pumilio. Планински бор джудже...")
        # are diluted in embedding space precisely because the candidate is
        # MORE complete - a vector must not veto lexical identity.
        if tier in (TIER_EXACT, TIER_HIGH_CONFIDENCE) and not factors.get("exact") and not is_bulgarian(description):
            from app.modules.cost_match import semantic
            from app.modules.cost_match.matcher import (
                _GENERIC_TERMS,
                _PROCESS_CONCEPTS,
                canonical_tokens,
            )

            cand_display = str(suggested_payload.get("display_text") or suggested_item.text)
            q_content = set(canonical_tokens(description)) - _PROCESS_CONCEPTS - _GENERIC_TERMS
            c_content = set(canonical_tokens(cand_display)) - _PROCESS_CONCEPTS - _GENERIC_TERMS
            if not (q_content and q_content <= c_content):
                sim = await semantic.veto(description, cand_display)
                if sim is not None:
                    factors["semantic_similarity"] = round(sim, 4)
                    reasons.append("low_semantic_similarity")
                    tier = TIER_NEEDS_REVIEW

        # Role-by-role bridges the reviewer judges before confirming: the
        # pairs are evidence, not a score - they never move a tier.
        factors['semantic_links'] = semantic_links(description, suggested_item.text)
        if suggested_payload.get('human_semantic_links'):
            factors['human_semantic_links'] = suggested_payload['human_semantic_links']

        # Verbatim replay promotion: a learned row whose stored wording IS
        # this line's text is a person's prior ruling on exactly this work
        # - it replays applied, never held at review band forever. Only a
        # scope conflict or a semantic veto (the row is the wrong WORK,
        # not the wrong price) still holds it back.
        if (
            learned_replay
            and tier != TIER_UNMATCHED
            and not scope_conflicted
            and "low_semantic_similarity" not in reasons
        ):
            factors["learned_replay"] = 1.0
            reasons.append("learned_replay")
            tier = TIER_EXACT

        return await self._with_operator_precedent(
            {
                "tier": tier,
                "confidence": confidence,
                "tie": outcome.tie,
                "hint_code": _hint_code(outcome.hint, description, candidates),
                "reason_codes": reasons,
                "factors": factors,
                "alternatives": alternatives,
                # ``ref`` is ``str(item.id)`` - an ``mpg-<sha256>`` corpus id is
                # not parseable as UUID but is a legal value for the varchar
                # column, so non-UUID refs pass through verbatim instead of
                # crashing the whole scoring lane.
                "suggested_cost_item_id": _uuid_or_str(suggested_item.ref),
                "suggested_code": str(suggested_payload.get("code") or ""),
                "suggested_description": str(
                    suggested_payload.get("display_text") or suggested_item.text
                ),
                "suggested_unit": suggested_unit,
                "suggested_rate": suggested_rate,
                "suggested_currency": str(suggested_payload.get("currency") or ""),
            },
            description,
            unit,
            run,
        )

    async def _pattern_priors(
        self,
        description: str,
        candidates: list[Candidate],
        run: MatchRun | None = None,
        patterns: list[MatchPattern] | None = None,
    ) -> dict[str, float]:
        """Per-candidate prior from past rulings on the same evidence.

        Two lessons count: the same cost item adopted for a related line
        before (``confirmed``/``overridden``), and the same token bridge
        appearing in an earlier pattern - confirmed or refused. A refused
        bridge outweighs any confirmations: a person already ruled that
        overlap wrong once. Priors stay bounded - they move ranking inside a
        plausible set; they can never manufacture overlap that isn't there.
        """
        # Only a pattern about one of this pool's items can ever produce a
        # prior - the same_item filter below discards everything else, so
        # fetching the whole table per scored line only bought I/O. The
        # column is indexed; the pattern store grows with every ruling.
        refs_set: set[uuid.UUID] = set()
        for cand in candidates:
            try:
                refs_set.add(uuid.UUID(str(cand.ref)))
            except (AttributeError, TypeError, ValueError):
                continue
        all_pats = getattr(self, "_all_patterns_list", None)
        if all_pats is None:
            all_pats = list((await self.session.execute(select(MatchPattern))).scalars().all())
            self._all_patterns_list = all_pats
            self._all_patterns_by_item = None
        by_item = getattr(self, "_all_patterns_by_item", None)
        if by_item is None:
            by_item = {}
            for p in all_pats:
                if p.cost_item_id is not None:
                    by_item.setdefault(p.cost_item_id, []).append(p)
            self._all_patterns_by_item = by_item
        rows: list[MatchPattern] = (
            [p for ref in refs_set for p in by_item.get(ref, ())] if refs_set else []
        )
        q_toks = set(canonical_tokens(description))
        # A ruling only teaches about its own query class: the pattern's
        # line tokens must share at least one token with this line, else a
        # ruling on a concrete-wall line would demote a rebar answer.
        related = [p for p in rows if set(p.query_tokens or []) & q_toks]
        priors: dict[str, float] = {}
        for cand in candidates:
            confirmed = rejected = 0
            for p in related:
                # Priors key on the item alone: "this row was adopted for
                # this class of line" / "this row was refused for it". A
                # shared token bridge is too weak a link - one generic word
                # like "door" boosted every обръщане-row in the base to the
                # cap and the confirmed item drowned in its own peers.
                # Cross-item bridge evidence needs token roles (head vs
                # component), which the pattern store does not model yet.
                same_item = p.cost_item_id is not None and str(p.cost_item_id) == cand.ref
                if not same_item:
                    continue
                if p.verdict == DECISION_REJECTED:
                    rejected += 1
                else:
                    confirmed += 1
            if rejected:
                priors[cand.ref] = 0.5
            elif confirmed:
                priors[cand.ref] = round(min(1.0 + 0.05 * confirmed, 1.25), 4)

        # Role-level rulings replay only on the exact line they were made
        # for - lessons are not base-scoped: a "different" verdict written by
        # a refusal marks the quotation human_semantic_rejection outright;
        # "same" verdicts give a bounded prior, never a price.
        if run is not None:
            if patterns is None:
                patterns = await self._semantic_patterns(description, run)
            if patterns:
                for cand in candidates:
                    if not isinstance(cand.payload, dict):
                        continue
                    payload = cand.payload
                    payload.pop('human_semantic_rejection', None)
                    payload.pop('human_semantic_links', None)
                    links = {link['id']: link for link in semantic_links(description, cand.text)}
                    accepted: dict[str, tuple[dict[str, str], str]] = {}
                    for pattern in patterns:
                        if pattern.candidate_text != payload.get('display_text', cand.text):
                            continue
                        for value in pattern.shared_tokens or []:
                            lesson = decode_link(value)
                            if (lesson is None or lesson['id'] not in links
                                    or lesson['unit'] != (cand.unit or '')
                                    or lesson['code'] != payload.get('code')):
                                continue
                            accepted[lesson['role']] = (lesson, pattern.verdict)
                    if not accepted:
                        continue
                    # A 'different' lesson vetoes only when it was written by a
                    # refusal: on a ruling that adopted this very quotation the
                    # reviewer saw the difference and took the price anyway, so
                    # the adoption is the stronger signal and the lesson stays
                    # as record, never as a veto against itself.
                    if any(link['verdict'] == 'different'
                           for link, ruling in accepted.values()
                           if ruling == DECISION_REJECTED):
                        payload['human_semantic_rejection'] = True
                        priors.pop(cand.ref, None)
                        continue
                    validated = [link for link, _ in accepted.values() if link['verdict'] == 'same']
                    payload['human_semantic_links'] = [links[link['id']] for link in validated]
                    priors[cand.ref] = round(min(1.0 + 0.05 * len(validated), 1.25), 4)
        return priors

    async def _semantic_patterns(self, description: str, run: MatchRun) -> list[MatchPattern]:
        sem_cache = getattr(self, "_sem_patterns_by_q", None)
        cache_scope = (run.region, run.catalog_id, getattr(run, "tenant_id", None))
        if sem_cache is None or getattr(self, "_sem_patterns_scope", None) != cache_scope:
            stmt = (
                select(MatchPattern)
                .join(MatchDecision, MatchDecision.id == MatchPattern.decision_id)
                .join(MatchRun, MatchRun.id == MatchPattern.run_id)
                .where(
                    MatchRun.region == run.region,
                    MatchRun.catalog_id == run.catalog_id,
                    MatchRun.tenant_id == getattr(run, "tenant_id", None),
                )
                .order_by(MatchDecision.created_at, MatchDecision.seq, MatchDecision.id)
            )
            all_sem = list((await self.session.execute(stmt)).scalars().all())
            sem_cache = {}
            for p in all_sem:
                sem_cache.setdefault(p.query_text or "", []).append(p)
            self._sem_patterns_by_q = sem_cache
            self._sem_patterns_scope = cache_scope
        return list(sem_cache.get(description, ()))

    async def _remembered_candidates(
        self,
        description: str,
        run: MatchRun,
        patterns: list[MatchPattern] | None = None,
    ) -> list[CostItem]:
        from app.modules.cost_match.bulgarian import is_bulgarian

        if not is_bulgarian(description):
            return []
        if patterns is None:
            patterns = await self._semantic_patterns(description, run)
        ids = list(dict.fromkeys(pattern.cost_item_id for pattern in patterns
                                 if pattern.cost_item_id is not None and any(
                                     (lesson := decode_link(value)) is not None
                                     and lesson['verdict'] == 'same'
                                     for value in pattern.shared_tokens or [])))
        if not ids:
            return []
        items = await self.base_repo.find_by_ids(
            ids, cost_source=run.cost_source, region=run.region, catalog_id=run.catalog_id,
        )
        codes = {lesson['code'] for pattern in patterns for value in pattern.shared_tokens or []
                 if (lesson := decode_link(value)) is not None and lesson['verdict'] == 'same'}
        for code in sorted(codes - {item.code for item in items}):
            active = await self.base_repo.find_by_code(
                code, cost_source=run.cost_source, region=run.region, catalog_id=run.catalog_id,
            )
            if active is not None:
                items.append(active)
        candidates = [_to_candidate(item, 'bg') for item in items]
        priors = await self._pattern_priors(
            description, candidates, run, patterns=patterns
        )
        return [item for item, candidate in zip(items, candidates, strict=True)
                if candidate.ref in priors]

    async def links_for_item(
        self, run: MatchRun, result: MatchResult, item_id: str | uuid.UUID,
    ) -> list[dict[str, str]]:
        """Role-by-role word bridges for one result↔quotation pair."""
        active = await self.base_repo.get_active(
            item_id, cost_source=run.cost_source, region=run.region, catalog_id=run.catalog_id,
        )
        if active is None:
            # A criteria-search candidate can live in another base; previewing
            # its links is reading, not deciding, so the unscoped row serves.
            active = await self.base_repo.get_active(item_id)
        if active is None:
            raise LookupError(item_id)
        query = ((result.factors or {}).get('effective_work_description')
                 or result.source_description)
        return semantic_links(query, _to_candidate(active, 'bg').text)

    async def _record_pattern(
        self, run: MatchRun, result: MatchResult, decision: MatchDecision,
        chosen_links: list[tuple[dict[str, str], str, CostItem]] | None = None,
    ) -> None:
        """Persist the token-level lesson one ruling teaches.

        Confirmed/overridden rulings teach the bridge to the adopted item; a
        rejection teaches the bridge that was refused. A rejection of a line
        that offered nothing records nothing - there is no bridge to unlearn.
        """
        cand_text = decision.decided_description or ""
        item_id = decision.decided_cost_item_id
        if decision.decision == DECISION_REJECTED:
            cand_text = result.suggested_description or ""
            item_id = result.suggested_cost_item_id
        if not cand_text:
            return
        q_toks = list(canonical_tokens(result.source_description))
        rows: list[MatchPattern] = [
            MatchPattern(
                decision_id=decision.id,
                result_id=result.id,
                run_id=result.run_id,
                project_id=result.project_id,
                verdict=decision.decision,
                query_text=result.source_description,
                query_tokens=q_toks,
                candidate_text=cand_text,
                candidate_tokens=list(canonical_tokens(cand_text)),
                shared_tokens=sorted(set(q_toks) & set(canonical_tokens(cand_text))),
                cost_item_id=item_id,
            )
        ]
        # An override (or a manual price, which adopts nothing from the base)
        # is two lessons in one ruling: the adopted bridge, and the refusal of
        # whatever the machine offered. Without the second half a
        # wrong-but-confident suggestion is never demoted.
        if (
            decision.decision in (DECISION_OVERRIDDEN, DECISION_MANUAL)
            and result.suggested_cost_item_id is not None
            and result.suggested_cost_item_id != decision.decided_cost_item_id
            and result.suggested_description
        ):
            s_toks = list(canonical_tokens(result.suggested_description))
            rows.append(
                MatchPattern(
                    decision_id=decision.id,
                    result_id=result.id,
                    run_id=result.run_id,
                    project_id=result.project_id,
                    verdict=DECISION_REJECTED,
                    query_text=result.source_description,
                    query_tokens=q_toks,
                    candidate_text=result.suggested_description,
                    candidate_tokens=s_toks,
                    shared_tokens=sorted(set(q_toks) & set(s_toks)),
                    cost_item_id=result.suggested_cost_item_id,
                )
            )
        # Expressly judged role bridges ride inside shared_tokens as encoded
        # lessons: the bridge strings sort among ordinary tokens and only
        # ``decode_link`` ever reads them back out.
        for link, verdict, item in chosen_links or []:
            encoded = encode_link(link, verdict, item.code, item.unit)
            target = next(
                (row for row in rows if row.cost_item_id == item.id), None
            )
            if target is not None:
                target.shared_tokens = [*target.shared_tokens, encoded]
                continue
            rows.append(
                MatchPattern(
                    decision_id=decision.id,
                    result_id=result.id,
                    run_id=result.run_id,
                    project_id=result.project_id,
                    verdict=decision.decision,
                    query_text=result.source_description,
                    query_tokens=q_toks,
                    candidate_text=_localized_description(item, 'bg'),
                    candidate_tokens=list(canonical_tokens(_localized_description(item, 'bg'))),
                    shared_tokens=[encoded],
                    cost_item_id=item.id,
                )
            )
        self.session.add_all(rows)

    async def _price_spread(
        self, description: str, *, unit: str | None, winner_source: str = ""
    ) -> dict[str, float] | None:
        """Rate spread across corpus rows sharing the winner's name+unit.

        Duplicate-named items at different rates are a price lottery: today
        input order picks the winner. The factors carry count/min/max so the
        reviewer sees the spread instead of inheriting one arbitrary rate.
        Only numeric rates count; non-numeric strings are skipped.

        The contest obeys the corpus doctrine: a suggestion is judged by
        rows of its own class - reference evidence never vetoes an operator
        ruling and a pricelist twin never vetoes a confirmed line ruling -
        and when every peer carries a declared day the newest cohort stands
        alone, since a superseded ruling cannot veto its successor.
        """
        if not description.strip():
            return None
        from app.modules.cost_match.matcher import _fold_unit_key

        cache = self._spread_cache
        cache_key = (description.strip().lower(), _fold_unit_key(unit or ""), winner_source)
        if cache_key in cache:
            cached = cache[cache_key]
            return dict(cached) if cached is not None else None
        if self.base_repo._item_cache:
            spread_idx = getattr(self.base_repo, "_spread_desc_index", None)
            if spread_idx is None or getattr(self.base_repo, "_spread_idx_len", 0) != len(self.base_repo._item_cache):
                spread_idx = {}
                for it in self.base_repo._item_cache.values():
                    dk = (it.description or "").strip().lower()
                    if dk:
                        spread_idx.setdefault(dk, []).append(
                            (
                                it.rate,
                                it.currency,
                                it.unit,
                                it.source,
                                it.price_as_of,
                                it.created_at,
                            )
                        )
                self.base_repo._spread_desc_index = spread_idx
                self.base_repo._spread_idx_len = len(self.base_repo._item_cache)
            rows = spread_idx.get(description.strip().lower(), [])
        else:
            stmt = (
                select(CostItem.rate, CostItem.currency, CostItem.unit,
                       CostItem.source, CostItem.price_as_of, CostItem.created_at)
                .where(CostItem.is_active.is_(True))
                .where(
                    func.lower(_folded(func.btrim(CostItem.description)))
                    == description.strip().lower()
                )
                .where(CostItem.rate.op("~")("^[0-9]+(\\.[0-9]+)?$"))
            )
            rows = (await self.session.execute(stmt)).all()
        # Rates are restated in EUR before comparing - a BGN figure is the
        # same money at the statutory peg, a foreign denomination is left
        # out of the spread rather than mixed in as if it were euros.
        peers: list[tuple[Decimal, str, str]] = []
        for rate_raw, currency, row_unit, source, as_of, created in rows:
            factor = unit_rate_factor(row_unit, unit) if unit else Decimal(1)
            if factor is None:
                continue
            parsed = _parse_rate(rate_raw)
            if parsed is None:
                continue
            cur = (currency or "").strip().upper()
            if cur == "BGN":
                parsed = legacy_bgn_to_eur(parsed)  # evidence rule (BUGHUNT F25)
            elif cur != "EUR":
                continue
            day = str(as_of or "")[:10] or str(created or "")[:10]
            peers.append((parsed * factor, str(source or ""), day))
        if not peers:
            return None
        from app.modules.cost_match.matcher import _OPERATOR_PRICE_SOURCES
        winner_operator = winner_source in _OPERATOR_PRICE_SOURCES
        peers = [p for p in peers
                 if (p[1] in _OPERATOR_PRICE_SOURCES) == winner_operator]
        confirmed = [p for p in peers if p[1] == "estimate_confirmed"]
        if confirmed:
            peers = confirmed
        if peers and all(day for _, _, day in peers):
            newest = max(day for _, _, day in peers)
            peers = [p for p in peers if p[2] == newest]
        rates = [rate for rate, _, _ in peers]
        if not rates:
            if cache is not None:
                cache[cache_key] = None
            return None
        out = {
            "dup_count": float(len(rates)),
            "dup_rate_min": float(min(rates)),
            "dup_rate_max": float(max(rates)),
        }
        if cache is not None:
            cache[cache_key] = out
        return dict(out)

    async def _vector_candidates(
        self,
        description: str,
        items: list,
        *,
        run: MatchRun,
    ) -> list:
        """Append embedding-index hits the lexical recall missed.

        Returns ``items`` unchanged whenever the vector path is unavailable
        (no embedder, no index) - lexical-only scoring is the documented
        fallback and a run must never fail on a missing optional index.
        The pool stays capped at ``run.candidate_limit``; semantic hits are
        appended after the lexical ones so a full lexical pool is unchanged.
        """
        from app.modules.cost_match.bulgarian import is_bulgarian

        # Vector recall is a top-up for thin lexical recall: a pool already
        # saturated with lexical hits (>= the parallel-scoring batch size)
        # gains nothing but still pays ~40ms of embedding per line.
        if (
            is_bulgarian(description)
            or (getattr(run, "region", None) or "").upper() == "BG"
            or (getattr(run, "source_locale", None) or "").lower().startswith("bg")
            or not description.strip()
            or len(items) >= min(run.candidate_limit, 24)
        ):
            return items
        try:
            from app.modules.costs import vector_adapter
        except Exception:  # optional extra not installed
            return items
        try:
            hits = await vector_adapter.search(
                description,
                limit=run.candidate_limit,
                region=run.region,
                # The vector index stores raw source tags, not named bases -
                # a base key would filter every hit out, so it passes None and
                # ``find_by_ids`` re-applies the base scope on the way back.
                source=(
                    None
                    if run.cost_source in (None, "all", "*") or is_named_base(run.cost_source)
                    else run.cost_source
                ),
            )
        except Exception:
            return items
        ids = []
        for h in hits:
            try:
                ids.append(uuid.UUID(str(h.get("id"))))
            except (ValueError, TypeError):
                continue
        if not ids:
            return items
        extra = await self.base_repo.find_by_ids(
            ids,
            cost_source=run.cost_source,
            region=run.region,
            catalog_id=run.catalog_id,
        )
        seen = {item.id for item in items}
        merged = list(items)
        for item in extra:
            if item.id not in seen:
                merged.append(item)
                seen.add(item.id)
                if len(merged) >= run.candidate_limit:
                    break
        return merged

    # ── BOQ-driven matching ─────────────────────────────────────────────

    async def run_boq_match(
        self,
        *,
        boq_id: uuid.UUID,
        data: BoqMatchRunCreate,
        created_by: uuid.UUID | None = None,
        on_progress=None,
        job_run_id: uuid.UUID | None = None,
    ) -> BoqMatchRunResponse:
        """The one-click whole-BOQ match, serialized per BOQ across processes.

        See :meth:`_run_boq_match_locked` for the contract. Two bulk writers
        updating ``oe_boq_position`` in different row orders deadlock on row
        locks (measured: concurrent match run vs. pricing lane,
        DeadlockDetectedError 2026-10-28), so every bulk write lane takes the
        per-BOQ advisory lock first - a second run queues behind the first
        instead of interleaving.
        """
        from app.core.db_locks import BoqWriteLock

        lock = BoqWriteLock(self.session, boq_id)
        await lock.acquire()
        try:
            return await self._run_boq_match_locked(
                boq_id=boq_id,
                data=data,
                created_by=created_by,
                on_progress=on_progress,
                job_run_id=job_run_id,
            )
        finally:
            await lock.release()

    async def _run_boq_match_locked(
        self,
        *,
        boq_id: uuid.UUID,
        data: BoqMatchRunCreate,
        created_by: uuid.UUID | None = None,
        on_progress=None,
        job_run_id: uuid.UUID | None = None,
    ) -> BoqMatchRunResponse:
        """Match a whole BOQ against the cost base and price it in one pass.

        The submitted lines are the bill's own positions - description, unit,
        quantity and the position's ``reference_code`` as ``source_ref``, which
        is exactly the field's documented use. Runs are created through
        :meth:`create_run` in ``MAX_BATCH_LINES`` chunks, so the whole audit
        trail (results, tiers, review queue, decisions) is the ordinary one.

        Write-back is deliberately the reverse of the review-queue contract:
        a suggestion the matcher offered goes onto the position immediately
        with the tier recorded as ``price_basis`` (``corpus_*``), and a line
        with no offer stays untouched - unresolved, not guessed. Every ruling
        a person then records through :meth:`record_decision` re-syncs the
        position (confirmed price, override, or cleared on rejection), so the
        estimate and the queue cannot disagree.

        ``data.unpriced_only`` narrows the run to gap-filling: only positions
        carrying no usable rate are scored, so already-priced lines keep
        their values untouched instead of being re-matched.
        """
        from app.modules.boq.models import BOQ, Position
        from app.modules.cost_match.bulgarian import is_structural
        from app.modules.projects.models import Project

        boq = await self.session.get(BOQ, boq_id)
        if boq is None:
            raise LookupError(f"BOQ {boq_id} not found")
        if boq.is_locked:
            raise BoqLockedError(boq.id)
        # Snapshot the run-scope constants: after a mid-chunk StaleDataError
        # rollback (below) every session object expires and attribute access
        # lazy-loads - illegal in async. The chunks re-read these every pass.
        _boq_name = boq.name
        _boq_project_id = boq.project_id

        # The corpus is mixed-currency; a suggestion in a different currency
        # than the project's must be flagged, never applied as if converted.
        project = await self.session.get(Project, boq.project_id)
        project_currency = (project.currency or "").strip().upper() if project else ""

        from app.modules.cost_match.work_context import effective_work, position_contexts

        contexts = position_contexts(boq.positions)
        # Sections and header rows are not priceable lines - same filter the
        # import-side callers apply. Subordinate dimension fragments ("40",
        # "Ф25") are evaluated after resolving their parent heading context.
        for position in boq.positions:
            eff_desc = effective_work(position.description or "", contexts.get(position.id, []))
            if is_structural(eff_desc) and (position.price_basis or "") in _AUTO_WRITTEN_BASES:
                position.unit_rate = "0"
                position.total = "0"
                position.price_basis = BOQ_BASIS_NO_MATCH
        positions = [
            p
            for p in boq.positions
            if (p.unit or "").strip().lower() not in ("", "section")
            and (p.description or "").strip()
            and not is_structural(effective_work(p.description or "", contexts.get(p.id, [])))
            # ``unpriced_only`` keeps a re-run to gap-filling: a row that
            # already carries a rate - machine-written or human - is left
            # alone instead of being re-scored (and possibly retracted).
            and (not data.unpriced_only or not _parse_rate(p.unit_rate))
        ]
        if not positions:
            return BoqMatchRunResponse(
                boq_id=boq.id,
                run_ids=[],
                lines=0,
                counts=MatchRunCounts(),
                positions_priced=0,
                positions_unpriced=0,
            )

        run_ids: list[uuid.UUID] = []
        tier_counts = dict.fromkeys((TIER_EXACT, TIER_HIGH_CONFIDENCE, TIER_NEEDS_REVIEW, TIER_UNMATCHED), 0)
        priced = 0
        unpriced = 0

        # Base cascade: ``bases`` lists the databases to try in order, and
        # each stage only receives the positions the earlier stages left
        # without a rate - a line priced by SEK never reaches the operator
        # stage, so the most authoritative base always wins first. A stage is
        # an ordinary run pinned to that base, so the review queue and the
        # audit trail keep the same shape as a single-base match.
        base_list = (
            [b.strip() for b in data.bases if (b or "").strip()]
            if data.bases
            else [data.cost_source or "all"]
        )
        # Company pin: every stage's run carries it, so each line is priced
        # from that company's own offers or left unpriced.
        pin = bidder_pin(data.bidder) if data.bidder else None
        remaining = list(positions)
        settled: set[uuid.UUID] = set()
        if on_progress is not None:
            on_progress(0, len(positions))

        def _settle_progress(position, scored, last_stage) -> None:
            if position.id in settled or on_progress is None:
                return
            offered = (scored.get('suggested_rate') is not None
                       and scored.get('tier') != TIER_UNMATCHED)
            if offered or last_stage or len(base_list) == 1:
                settled.add(position.id)
                on_progress(len(settled), len(positions))

        import time as _t_tele
        from datetime import UTC as _UTC_tele
        from datetime import datetime as _dt_tele
        from pathlib import Path as _PathTele

        _run_t0 = _t_tele.perf_counter()
        import os as _os_tele
        _tele_root = _PathTele(
            _os_tele.environ.get("OE_DATA_DIR")
            or (_PathTele(__file__).resolve().parents[4].parent / "erp-data")
        )
        _tele_path = _tele_root / "matcher-telemetry.log"

        def _log_tele(msg: str) -> None:
            try:
                with _tele_path.open("a", encoding="utf-8") as _tf:
                    _tf.write(f"[{_dt_tele.now(_UTC_tele).isoformat()}] {msg}\n")
            except Exception as _tele_exc:
                logging.getLogger(__name__).warning(
                    "matcher telemetry write failed: %r", _tele_exc
                )

        _log_tele(f"START boq_id={boq_id} name={boq.name!r} lines={len(positions)} bases={base_list}")

        if (
            (data.region or "").upper() != "BG"
            and not (data.source_locale or "").lower().startswith("bg")
        ):
            async def _warm_vector() -> None:
                try:
                    from app.core.vector import encode_texts_async
                    await encode_texts_async(["warmup"])
                except Exception:
                    pass
            asyncio.get_running_loop().create_task(_warm_vector())

        for base_index, base in enumerate(base_list):
            if not remaining:
                break
            last_stage = base_index == len(base_list) - 1
            stage_priced: set[uuid.UUID] = set()
            stage_positions = remaining
            stage_scored_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
            for start in range(0, len(stage_positions), MAX_BATCH_LINES):
                _chunk_t0 = _t_tele.perf_counter()
                chunk = stage_positions[start : start + MAX_BATCH_LINES]
                if start > 0:
                    # The run commits per chunk (below), which is what lets an
                    # operator delete/edit this BOQ while it runs - the price
                    # is that position objects now outlive their row: a row
                    # deleted mid-run stays a usable Python object
                    # (expire_on_commit=False) and writing onto it dies at
                    # flush with StaleDataError. One cheap id probe per chunk
                    # drops the dead rows; a deletion is honored, never
                    # resurrected by the run's stale snapshot.
                    _live_ids = set(
                        (
                            await self.session.execute(
                                select(Position.id).where(
                                    Position.id.in_([p.id for p in chunk])
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if len(_live_ids) != len(chunk):
                        dropped = len(chunk) - len(_live_ids)
                        chunk = [p for p in chunk if p.id in _live_ids]
                        stage_positions = [
                            p for p in stage_positions if p.id in _live_ids
                        ]
                        _log_tele(
                            f"CHUNK-GUARD boq_id={boq_id} dropped {dropped} "
                            f"positions deleted mid-run"
                        )
                    if not chunk:
                        continue
                # Snapshot stage ids while object state is still valid: a
                # flush failure below expires EVERY session object, so
                # ``p.id`` read post-failure lazy-loads - illegal in async.
                _stage_ids = [p.id for p in stage_positions]
                lines = [
                    MatchLineInput(
                        description=effective_work(p.description or '', contexts.get(p.id, []))[:4000],
                        unit=(p.unit or "")[:40],
                        quantity=_parse_rate(p.quantity),
                        source_ref=(p.reference_code or "")[:100],
                    )
                    for p in chunk
                ]
                try:
                    run = await self.create_run(
                        MatchRunCreate(
                            project_id=_boq_project_id,
                            name=(
                                f"{_boq_name} - {base}"
                                f"{' unpriced' if data.unpriced_only else ''}"
                                f" match {start + 1}-{start + len(chunk)}"
                            ),
                            source_label=_boq_name or f"BOQ {boq_id}",
                            source_locale=data.source_locale or "bg",
                            cost_source=base,
                            region=data.region,
                            catalog_id=data.catalog_id,
                            candidate_limit=data.candidate_limit,
                            notes=json.dumps({"boq_id": str(boq_id), "base": base,
                                              **({"bidder": pin} if pin else {}),
                                              "positions": [str(p.id) for p in chunk],
                                              "work_context": {str(p.id): {'original': p.description,
                                                                          'parents': contexts.get(p.id, [])}
                                                               for p in chunk if contexts.get(p.id)}}),
                            lines=lines,
                        ),
                        created_by=created_by,
                        on_line_done=(
                            (lambda n, scored, _chunk=chunk, _last=last_stage:
                                _settle_progress(_chunk[n - 1], scored, _last))
                            if on_progress is not None
                            else None
                        ),
                        scored_cache=stage_scored_cache,
                    )
                    run_ids.append(run.id)

                    results = getattr(run, "_in_memory_results", None)
                    if results is None:
                        results = await self.result_repo.list_all_for_run(run.id)
                    for r_idx, result in enumerate(results):
                        if r_idx % 20 == 0:
                            await asyncio.sleep(0)
                        tier_counts[result.tier] = tier_counts.get(result.tier, 0) + 1
                        index = result.line_no - 1
                        if not (0 <= index < len(chunk)):
                            continue
                        position = chunk[index]
                        if base_index == 0:
                            _pmeta = dict(position.metadata_ or {})
                            _pmeta["cost_match_work_context"] = contexts.get(position.id, [])
                            if not data.unpriced_only and (position.price_basis or "") not in _HUMAN_BASES:
                                _pmeta.pop("cost_match", None)
                            position.metadata_ = _pmeta
                        if result.suggested_rate is None or result.tier == TIER_UNMATCHED:
                            # A vetoed suggestion is evidence too: when the scorer
                            # killed an offer on a unit conflict (or the declared
                            # currency can't be proven against the project's), the
                            # line must carry the withhold basis + the offer block -
                            # "suggestion existed, withheld" - not silent None.
                            _rc = result.reason_codes or []
                            _vetoed_unit = (
                                result.suggested_rate is not None
                                and ("unit_mismatch" in _rc or "unit_veto" in _rc)
                            )
                            _sugg_ccy = (result.suggested_currency or "").strip().upper()
                            _vetoed_fx = bool(
                                result.suggested_rate is not None
                                and project_currency
                                and _sugg_ccy
                                and _sugg_ccy != project_currency
                                and {project_currency, _sugg_ccy} - _FIXED_CURRENCY_RATES
                            )
                            if (position.price_basis or "") in _AUTO_WRITTEN_BASES:
                                position.unit_rate = "0"
                                position.total = "0"
                            if (position.price_basis or "") not in _HUMAN_BASES:
                                if _vetoed_unit or _vetoed_fx:
                                    position.price_basis = (
                                        BOQ_BASIS_UNIT if _vetoed_unit else BOQ_BASIS_FX
                                    )
                                    _vmeta = dict(position.metadata_ or {})
                                    _vmeta["cost_match"] = {
                                        "run_id": str(run.id),
                                        "result_id": str(result.id),
                                        "cost_item_id": (
                                            str(result.suggested_cost_item_id)
                                            if result.suggested_cost_item_id
                                            else None
                                        ),
                                        "code": result.suggested_code,
                                        "description": result.suggested_description,
                                        "unit": result.suggested_unit,
                                        "suggested_rate": format(
                                            Decimal(str(result.suggested_rate)).quantize(
                                                _CONFIDENCE_PLACES
                                            ),
                                            "f",
                                        ),
                                        "currency": result.suggested_currency,
                                        "currency_mismatch": _vetoed_fx,
                                        "unit_mismatch": _vetoed_unit,
                                        "tier": result.tier,
                                        "confidence": format(result.confidence, "f"),
                                        "state": "pending_review",
                                        **({"bidder": pin} if pin else {}),
                                    }
                                    position.metadata_ = _vmeta
                                elif (position.price_basis or "") in _AUTO_WRITTEN_BASES:
                                    position.price_basis = BOQ_BASIS_NO_MATCH
                            if last_stage and position.id not in settled:
                                settled.add(position.id)
                                if on_progress is not None:
                                    on_progress(len(settled), len(positions))
                            continue
                        if self._price_position_from_result(
                            position, run, result, project_currency=project_currency
                        ):
                            priced += 1
                            stage_priced.add(position.id)
                            if position.id not in settled:
                                settled.add(position.id)
                                if on_progress is not None:
                                    on_progress(len(settled), len(positions))
                    await self.session.flush()
                    for _res_obj in results:
                        try:
                            self.session.expunge(_res_obj)
                        except Exception:
                            pass
                    run._in_memory_results = None  # type: ignore[attr-defined]
                    # Commit per chunk, not once per run: the whole-run
                    # transaction held every scored position's row lock until
                    # the last line, so a delete/edit on this BOQ queued behind
                    # the entire run (measured: "idle in transaction" sessions
                    # 60-80s, UI delete dead). The advisory BoqWriteLock rides
                    # a dedicated connection and survives commits, so writer
                    # serialization is unchanged. Committed chunks also stay
                    # durable across a mid-run crash instead of being rolled
                    # back whole.
                    if job_run_id is not None:
                        # Mirror progress onto the durable oe_job_run row so a
                        # poll after an app restart can answer from the row -
                        # rides this chunk commit, no extra transaction.
                        from app.core.job_run import JobRun

                        _jr = await self.session.get(JobRun, job_run_id)
                        if _jr is not None:
                            _jr.progress_percent = int(
                                100 * len(settled) / max(len(positions), 1)
                            )
                            _jr.result_jsonb = {
                                "lines_done": len(settled),
                                "lines_total": len(positions),
                            }
                    await self.session.commit()
                except (StaleDataError, PendingRollbackError):
                    # The operator deleted positions mid-chunk - a legitimate
                    # concurrent op, not a run failure. (PendingRollbackError:
                    # bulk_create's per-row fallback surfaces the same dead
                    # transaction under a different name.) ``_stage_ids`` was
                    # snapshotted at chunk top - post-rollback every session
                    # object is expired and ``p.id`` access lazy-loads,
                    # illegal in async (MissingGreenlet). Re-fetch the
                    # survivors fresh: dead rows simply do not come back.
                    await self.session.rollback()
                    stage_positions = list(
                        (
                            await self.session.execute(
                                select(Position).where(
                                    Position.id.in_(_stage_ids)
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if run_ids:
                        run_ids.pop()
                    _log_tele(
                        f"CHUNK-ROLLBACK boq_id={boq_id} base={base} "
                        f"chunk={start+1}..{start+len(chunk)} - positions "
                        f"deleted mid-chunk; remaining {len(stage_positions)}"
                    )
                    continue
                _chunk_dt = _t_tele.perf_counter() - _chunk_t0
                _tot_dt = _t_tele.perf_counter() - _run_t0
                _lps = len(settled) / max(_tot_dt, 0.001)
                _log_tele(
                    f"CHUNK boq_id={boq_id} base={base} chunk={start+1}..{start+len(chunk)} "
                    f"chunk_s={_chunk_dt:.2f} total_s={_tot_dt:.2f} settled={len(settled)}/{len(positions)} "
                    f"priced={priced} speed={_lps:.1f}_lines/s"
                )
                _lt = getattr(self, "_line_t", None)
                if _lt:
                    _log_tele(
                        "LINE-STAGES " + " ".join(
                            f"{k}={v[1] * 1000 / max(v[0], 1):.1f}ms×{v[0]}"
                            for k, v in sorted(_lt.items())
                        )
                    )
            remaining = [p for p in stage_positions if p.id not in stage_priced]

        # Global Context-Semantic Fallback (Doctrine #1a / #1b / #2b):
        # Single-pass top-up now runs inside CostBaseRepository.find_candidates,
        # so here we only run _cwicr_match on any position still left unpriced
        # in `remaining` (zero second pass over already-priced positions).
        # Under OE_MATCHER_V2 the semantic engine already interrogated the full
        # corpus - unpriced is a deliberate verdict (unresolved/diverged), and a
        # weaker second engine must not overwrite it.
        if remaining and _os_tele.environ.get("OE_MATCHER_V2") != "1":
            from sqlalchemy import or_ as _sa_or

            from app.modules.cost_match.bases import base_clause as _base_clause
            from app.modules.costs.matcher import (
                _rate_in_currency,
            )
            from app.modules.costs.matcher import (
                canonized_median as _cwicr_med,
            )
            from app.modules.costs.matcher import (
                match_cwicr_items as _cwicr_match,
            )

            # The run's declared bases are the fallback's ceiling too:
            # match_cwicr_items scans the whole catalogue, so a run pinned
            # to "sek" could price a line from a cwicr row it was told not
            # to see. Resolve the base universe once; "all"/"*" leaves the
            # fallback unrestricted, as before.
            _base_preds: list = []
            _base_scoped = True
            for _b in base_list:
                if (_b or "all").strip().lower() in ("all", "*", ""):
                    _base_scoped = False
                    break
                _bp = _base_clause(_b)
                _base_preds.append(
                    _bp if _bp is not None else CostItem.source == _b
                )
            base_scope = _sa_or(*_base_preds) if (_base_scoped and _base_preds) else None

            cwicr_cache: dict[tuple[str, str], tuple[list, dict]] = {}
            still_unpriced = []
            # Same mid-run deletion guard as the chunk lane: committed
            # chunks released their locks, so a row removed since then is a
            # dead Python object here - skip it before any write.
            _rem_live = set(
                (
                    await self.session.execute(
                        select(Position.id).where(
                            Position.id.in_([p.id for p in remaining])
                        )
                    )
                )
                .scalars()
                .all()
            )
            remaining = [p for p in remaining if p.id in _rem_live]
            for p_idx, p in enumerate(remaining):
                if p_idx % 10 == 0:
                    await asyncio.sleep(0)
                meta = dict(p.metadata_ or {})
                ps = dict(meta.get("price_suggestion") or {})
                existing_corpus = list(ps.get("corpus") or [])
                eff_d = effective_work(p.description or "", contexts.get(p.id, []))
                ck = (eff_d.strip().lower(), (p.unit or "").strip().lower())
                if ck not in cwicr_cache:
                    m_res = await _cwicr_match(self.session, eff_d, unit=p.unit or None, top_k=10)
                    if base_scope is not None:
                        _mids = [str(m.cost_item_id) for m in m_res if m.cost_item_id]
                        if _mids:
                            _allowed = {
                                str(v)
                                for v in (
                                    await self.session.execute(
                                        select(CostItem.id).where(
                                            CostItem.id.in_(_mids), base_scope
                                        )
                                    )
                                ).scalars().all()
                            }
                            m_res = [
                                m for m in m_res if str(m.cost_item_id) in _allowed
                            ]
                        else:
                            m_res = []
                    m_kept = [
                        m for m in m_res
                        if (not p.unit or m.rate_line_unit is not None)
                        and (m.canonized or m.score > 0.35)
                    ]
                    non_conf = [m for m in m_kept if m.spec_verdict != "conflict"]
                    if non_conf:
                        m_kept = non_conf
                    # Drawer hygiene: a candidate whose work conflicts the line
                    # (typed by compare_work: material/bundle/object conflicts)
                    # is evidence for a different work and never an option.
                    if m_kept:
                        from app.modules.cost_match.bulgarian import compare_work as _cmp_w2
                        m_kept = [
                            m for m in m_kept
                            if not (_cmp_w2(eff_d, m.description or "")[0] if eff_d and m.description else [])
                        ]
                    # Identity-driven admission: rows whose objects overlap the
                    # line strongly (>= 2 distinct shared object stems, nothing
                    # conflicting) are appropriate operator options even when
                    # fuzzy surface score is diluted by extra qualifiers; they
                    # never enter the median (canonized stays False).
                    kept_codes = {m.code for m in m_kept}
                    if len(m_kept) < 10:
                        from app.modules.cost_match.bulgarian import compare_work as _cmp_w3
                        from app.modules.costs.matcher import (
                            _desc_tokens as _dt2,
                        )
                        from app.modules.costs.matcher import (
                            _object_stems as _os2,
                        )
                        from app.modules.costs.matcher import (
                            _stem_close as _sc2,
                        )
                        line_objs: list[str] = []
                        for lo_ in sorted(_os2(eff_d.lower()), key=len):
                            if not any(_sc2(lo_, pv) for pv in line_objs):
                                line_objs.append(lo_)
                        if len(line_objs) >= 2:
                            for m in m_res:
                                if m.code in kept_codes or len(m_kept) >= 10:
                                    continue
                                if p.unit and m.rate_line_unit is None:
                                    continue
                                if m.spec_verdict == "conflict":
                                    continue
                                rs_ = _dt2(m.description or "")
                                shared_ = {
                                    lo_ for lo_ in line_objs
                                    if lo_ in rs_ or any(_sc2(lo_, r_) for r_ in rs_)
                                }
                                if len(shared_) >= 2 and not (_cmp_w3(eff_d, m.description or "")[0]):
                                    m_kept.append(m)
                                    kept_codes.add(m.code)
                    m_med = _cwicr_med(m_kept, currency=project_currency or "EUR")
                    cwicr_cache[ck] = (m_kept, m_med)
                m_kept, m_med = cwicr_cache[ck]
                if m_kept:
                    # Do not let Stage 2 canonize a candidate that Stage 1 already evaluated and rejected with low score (< 0.65)
                    stage1_rejected_codes = {
                        c.get("code")
                        for c in existing_corpus
                        if c.get("code") and not c.get("canonized") and float(c.get("score") or 0) < 0.65
                    }
                    for m in m_kept:
                        if m.code in stage1_rejected_codes:
                            m.canonized = False
                    # Recompute Stage 2 median after respecting Stage 1 rejections;
                    # Core Rule #3: A median requires >= 2 distinct items (or ONE
                    # identity twin pricing the line directly at its own rate).
                    canon_s2 = [m for m in m_kept if m.canonized]
                    if len(canon_s2) == 1 and float(canon_s2[0].score or 0) < 0.85 and not getattr(canon_s2[0], "id_twin", False):
                        canon_s2[0].canonized = False
                    m_med = _cwicr_med(m_kept, currency=project_currency or "EUR")

                    by_mk = {
                        ((c.get("description", "").strip().lower()), round(float(c.get("rate") or 0), 2)): c
                        for c in existing_corpus
                    }
                    for m in m_kept:
                        mk = ((m.description or "").strip().lower(), round(float(m.unit_rate or 0), 2))
                        if mk in by_mk:
                            if m.canonized:
                                by_mk[mk]["canonized"] = True
                                by_mk[mk]["score"] = str(max(float(by_mk[mk].get("score") or 0), float(m.score or 0)))
                            if getattr(m, "id_twin", False):
                                by_mk[mk]["id_twin"] = True
                            continue
                        new_entry = {
                            "cost_item_id": m.cost_item_id,
                            "code": m.code,
                            "description": (m.description or "")[:200],
                            "unit": m.unit,
                            "rate": str(m.unit_rate),
                            "currency": m.currency,
                            "score": str(m.score),
                            "spec_verdict": m.spec_verdict or "",
                            "canonized": m.canonized,
                            "rate_line_unit": m.rate_line_unit,
                            "price_as_of": m.price_as_of,
                            "id_twin": bool(getattr(m, "id_twin", False)),
                        }
                        by_mk[mk] = new_entry
                        existing_corpus.append(new_entry)
                    existing_corpus.sort(
                        key=lambda c: (not c.get("canonized"), -float(c.get("score") or 0))
                    )
                    ps["corpus"] = existing_corpus[:ALTERNATIVES_KEPT]
                    if not (ps.get("median") or {}).get("median") and m_med.get("median"):
                        ps["median"] = m_med
                    meta["price_suggestion"] = ps
                    p.metadata_ = meta
                med_obj = ps.get("median") or {}
                med_val = med_obj.get("median")
                n_can = int(med_obj.get("n_canonized") or 0)
                canon_rows = [c for c in existing_corpus if c.get("canonized")]
                apply_rate = None
                fx_withheld: dict | None = None
                if med_val is not None and float(med_val) > 0 and n_can >= 2:
                    apply_rate = med_val
                elif len(canon_rows) == 1 and (canon_rows[0].get("id_twin") or float(canon_rows[0].get("score") or 0) >= 0.85):
                    s_rate = _parse_rate(canon_rows[0].get("rate_line_unit") or canon_rows[0].get("rate"))
                    if s_rate is not None and s_rate > 0:
                        # The lone-canon apply reads the row directly, so it
                        # must honor the currency veto stage-1 enforces:
                        # convert through the BGN/EUR peg or withhold + flag -
                        # a 185 EUR figure is not a 185 USD rate. _cwicr_med
                        # already excludes unprovable currencies from the
                        # median pool; this path must not bypass that.
                        row_ccy = (canon_rows[0].get("currency") or "").strip().upper()
                        proj_ccy = (project_currency or "").strip().upper()
                        conv = (
                            _rate_in_currency(float(s_rate), row_ccy, proj_ccy)
                            if row_ccy and proj_ccy
                            else float(s_rate)
                        )
                        if conv is not None and conv > 0:
                            apply_rate = Decimal(str(conv))
                        elif row_ccy and proj_ccy and row_ccy != proj_ccy:
                            fx_withheld = dict(canon_rows[0])
                            fx_withheld["raw_rate"] = s_rate
                declared_rate = _parse_rate(p.unit_rate)
                declared = (
                    declared_rate is not None
                    and declared_rate > 0
                    and (p.price_basis or "") not in _AUTO_WRITTEN_BASES
                )
                if declared:
                    # A rate no machine lane wrote is operator-declared
                    # evidence - the fallback must never move it (same
                    # contract stage-1's human_basis early-return encodes).
                    priced += 1
                elif apply_rate is not None:
                    prior_r = _parse_rate(p.unit_rate)
                    r_dec = Decimal(str(apply_rate)).quantize(_CONFIDENCE_PLACES)
                    p.unit_rate = format(r_dec, "f")
                    qty = _parse_rate(p.quantity)
                    if qty is not None:
                        p.total = str((qty * r_dec).quantize(_CONFIDENCE_PLACES))
                    p.price_basis = BOQ_BASIS_HIGH
                    p.confidence = "0.8500"
                    # The applied rate is the canonized median - the offer row
                    # that represents it is the canonized candidate closest to
                    # the median, not whatever happens to sit in slot 0.
                    canon_rows = [c for c in existing_corpus if c.get("canonized")]
                    if canon_rows:
                        # Anchor on the applied rate, not med_val: the
                        # single-twin path (rule #3) applies a rate while
                        # med_val stays None, so float(med_val) would crash
                        # here. Nearest-to-applied is the same pick when a
                        # median exists (apply_rate == med_val then).
                        top_c = min(
                            canon_rows,
                            key=lambda c: abs(float(c.get("rate") or 0) - float(apply_rate)),
                        )
                    else:
                        top_c = existing_corpus[0] if existing_corpus else {}
                    # The applied median REPLACES the stale stage-1 offer in
                    # metadata.cost_match - otherwise the Кандидати drawer and
                    # the cost-db picker badge a needs_review row while the line
                    # carries the fallback median price.
                    prev_cm = dict(meta.get("cost_match") or {})
                    if prev_cm.get("state") not in ("confirmed", "overridden", "manual", "rejected"):
                        meta["cost_match"] = {
                            "run_id": prev_cm.get("run_id"),
                            "result_id": prev_cm.get("result_id"),
                            "cost_item_id": str(top_c.get("cost_item_id") or "") or None,
                            "code": top_c.get("code"),
                            "description": top_c.get("description"),
                            "unit": top_c.get("unit") or p.unit,
                            "suggested_rate": format(r_dec, "f"),
                            "applied_rate": format(r_dec, "f"),
                            "currency": top_c.get("currency") or project_currency or prev_cm.get("currency"),
                            "currency_mismatch": False,
                            "unit_mismatch": False,
                            "tier": TIER_HIGH_CONFIDENCE,
                            "confidence": "0.8500",
                            "state": "pending_review",
                        }
                    carrier = _lone_carrier_row(meta.get("resources"), prior_r)
                    if carrier is not None or not meta.get("resources"):
                        meta["resources"] = [
                            _carrier_replacement(
                                carrier or {},
                                rate=r_dec,
                                code=str(top_c.get("code") or ""),
                                description=str(top_c.get("description") or p.description or ""),
                                unit=p.unit,
                                currency=project_currency or None,
                            )
                        ]
                    p.metadata_ = meta
                    priced += 1
                    if tier_counts[TIER_NEEDS_REVIEW] > 0:
                        tier_counts[TIER_NEEDS_REVIEW] -= 1
                    tier_counts[TIER_HIGH_CONFIDENCE] += 1
                else:
                    if fx_withheld is not None:
                        # Foreign-currency evidence: the offer stays visible
                        # (suggested_rate/currency recorded for the drawer and
                        # the price report) but never writes the line's rate.
                        if (p.price_basis or "") in _AUTO_WRITTEN_BASES:
                            p.unit_rate = "0"
                            p.total = "0"
                        p.price_basis = BOQ_BASIS_FX
                        prev_cm = dict(meta.get("cost_match") or {})
                        if prev_cm.get("state") not in ("confirmed", "overridden", "manual", "rejected"):
                            fxr = Decimal(str(fx_withheld["raw_rate"])).quantize(_CONFIDENCE_PLACES)
                            meta["cost_match"] = {
                                "run_id": prev_cm.get("run_id"),
                                "result_id": prev_cm.get("result_id"),
                                "cost_item_id": str(fx_withheld.get("cost_item_id") or "") or None,
                                "code": fx_withheld.get("code"),
                                "description": fx_withheld.get("description"),
                                "unit": fx_withheld.get("unit") or p.unit,
                                "suggested_rate": format(fxr, "f"),
                                "currency": (fx_withheld.get("currency") or "").strip().upper() or None,
                                "currency_mismatch": True,
                                "unit_mismatch": False,
                                "tier": TIER_HIGH_CONFIDENCE,
                                "confidence": "0.8500",
                                "state": "pending_review",
                            }
                            p.metadata_ = meta
                    still_unpriced.append(p)
            remaining = still_unpriced
            await self.session.flush()

        unpriced = len(remaining)
        _tot_dt = _t_tele.perf_counter() - _run_t0
        _log_tele(
            f"DONE boq_id={boq_id} total_s={_tot_dt:.2f} priced={priced}/{len(positions)} "
            f"unpriced={unpriced} speed={len(positions)/max(_tot_dt,0.001):.1f}_lines/s"
        )

        # History prune once per whole-BOQ run - not inside bulk_create's
        # insert path, where it used to re-sweep the project's full result
        # history on every chunk (~8.6s tail measured). The end-state is
        # identical: newest-3 runs kept, decision-protected rows survive.
        await self.result_repo.prune_superseded_results(_boq_project_id)
        await self.session.flush()
        return BoqMatchRunResponse(
            boq_id=boq_id,
            run_ids=run_ids,
            lines=len(positions),
            counts=MatchRunCounts(
                total=len(positions),
                exact=tier_counts[TIER_EXACT],
                high_confidence=tier_counts[TIER_HIGH_CONFIDENCE],
                needs_review=tier_counts[TIER_NEEDS_REVIEW],
                unmatched=tier_counts[TIER_UNMATCHED],
                pending=len(positions),
                queue_length=tier_counts[TIER_NEEDS_REVIEW] + tier_counts[TIER_UNMATCHED],
            ),
            positions_priced=priced,
            positions_unpriced=unpriced,
        )

    def _price_position_from_result(
        self,
        position,
        run: MatchRun,
        result: MatchResult,
        *,
        project_currency: str = "",
    ) -> bool:
        """Write one suggestion onto its BOQ position, evidence attached.

        ``unit_rate`` gets the corpus figure, ``price_basis`` the tier it was
        found at, and the full provenance (run, result, code, currency, item)
        goes to ``metadata_["cost_match"]`` so the price report can trace
        every populated line back to its evidence row.

        A suggestion quoted in a different currency than the project's is NOT
        applied - a 185 BGN figure is not a 185 EUR figure and there is no
        conversion here to make it one. The exception is the BGN/EUR pair,
        joined at the irrevocable peg ``BGN_PER_EUR``: conversion is a fixed
        statutory constant, so the corpus figure lands converted and the
        original rate is kept in the evidence block. Any other pair is
        withheld and flagged ``currency_mismatch``.

        A suggestion whose unit cannot honestly convert to the position's is
        likewise withheld - an exact-description row priced per piece does
        not price a line measured in cubic metres, and a catalogue row priced
        per "комплект" does not price a per-kg line. Conversion goes through
        :func:`unit_rate_factor`, so bulk units ("100 м3", "10 броя") and
        magnitude gaps (per tonne vs per kg) land at the right scale. The
        line counts as unresolved until a person rules; a stale rate written
        by an earlier corpus run is cleared when the new suggestion is
        withheld, so an unsupported price never lingers under a mismatch
        flag. Returns ``True`` when the rate was applied, ``False`` when it
        was withheld.
        """
        rate = result.suggested_rate
        suggestion_currency = (result.suggested_currency or "").strip().upper()
        factor = unit_rate_factor(result.suggested_unit, position.unit)
        if factor is None and "unit_mismatch" not in (result.reason_codes or []):
            factor = Decimal(1)
        # No honest conversion is a conflict whenever either side carries a
        # recognisable unit; two unknown units simply carry no signal.
        unit_conflict = factor is None and (
            normalize_unit(position.unit) is not None
            or normalize_unit(result.suggested_unit) is not None
        )
        currency_mismatch = bool(
            project_currency and suggestion_currency and suggestion_currency != project_currency
        )
        fx_rate: Decimal | None = None
        applied_rate = rate * factor if factor is not None else rate
        fx_pair: str | None = None
        if currency_mismatch and {suggestion_currency, project_currency} <= _FIXED_CURRENCY_RATES:
            # 1 EUR = 1.95583 BGN: an EUR position divides a BGN figure by the
            # peg, a BGN position multiplies an EUR figure by it.
            fx_rate = Decimal(1) / BGN_PER_EUR if project_currency == "EUR" else BGN_PER_EUR
            fx_pair = f"{suggestion_currency}->{project_currency}@{BGN_PER_EUR}"
            applied_rate = applied_rate * fx_rate
            currency_mismatch = False
        meta = dict(position.metadata_ or {})
        prior_offer = dict(meta.get("cost_match") or {})
        offer = {
            "run_id": str(run.id),
            "result_id": str(result.id),
            "cost_item_id": str(result.suggested_cost_item_id) if result.suggested_cost_item_id else None,
            "code": result.suggested_code,
            "description": result.suggested_description,
            "unit": result.suggested_unit,
            "suggested_rate": format(rate, "f"),
            "currency": suggestion_currency or result.suggested_currency,
            "currency_mismatch": currency_mismatch,
            "unit_mismatch": unit_conflict,
            "tier": result.tier,
            "confidence": format(result.confidence, "f"),
            "state": "pending_review",
        }
        pin = _run_bidder(run)
        if pin:
            # The drawer reads this to show the same company-only evidence
            # the price was taken from.
            offer["bidder"] = pin
        # Cascade authority: an unpriced line is offered to every base, and
        # without this guard the LAST stage rewrites the offer regardless of
        # quality - an operator латекс row ends up masked by a sek "блажна
        # боя". A later stage may only replace the stored offer when it is
        # strictly better: a higher tier, or higher confidence at the same
        # tier; a unit/currency-conflicted offer ranks below every clean
        # one. On ties the earlier base keeps the line - that is the order
        # the operator declared by listing bases first.
        prior_conflict = bool(
            prior_offer.get("unit_mismatch") or prior_offer.get("currency_mismatch")
        )
        _TIER_RANK = {
            TIER_EXACT: 4,
            TIER_HIGH_CONFIDENCE: 3,
            TIER_NEEDS_REVIEW: 2,
            TIER_UNMATCHED: 0,
        }

        def _offer_key(tier: str, confidence: object, conflicted: bool) -> tuple:
            rank = -1 if conflicted else _TIER_RANK.get(tier, 1)
            try:
                conf = float(confidence or 0)
            except (TypeError, ValueError):
                conf = 0.0
            return (rank, conf)

        new_key = _offer_key(
            result.tier, result.confidence, unit_conflict or currency_mismatch
        )
        prior_key = _offer_key(
            str(prior_offer.get("tier") or ""),
            prior_offer.get("confidence"),
            prior_conflict,
        )
        keep_prior = bool(prior_offer) and new_key <= prior_key
        # An offer that never wrote leaves nothing to protect: its stored
        # rank cannot ratchet an empty cell shut forever. keep_prior only
        # bars a write when the earlier stage actually left a rate on the
        # line - or when the fresh offer cannot write either, in which case
        # the better stored suggestion stays for the reviewer.
        if keep_prior and (_parse_rate(position.unit_rate) or Decimal(0)) <= 0:
            new_writeable = (
                not unit_conflict
                and not currency_mismatch
                and result.tier not in (TIER_NEEDS_REVIEW, TIER_UNMATCHED)
            )
            keep_prior = not new_writeable
        # "Human" is the vocabulary basis OR a positive rate no machine lane
        # claims: bulk/import paths can land a typed price with basis=None,
        # and an unstamped declared rate is still operator evidence - a
        # re-match must never write a suggestion over it.
        human_basis = (position.price_basis or "") in _HUMAN_BASES or (
            (position.price_basis or "") not in _AUTO_WRITTEN_BASES
            and (_parse_rate(position.unit_rate) or Decimal(0)) > 0
        )
        if not keep_prior or human_basis:
            meta["cost_match"] = offer
            if factor is not None and factor != 1:
                meta["cost_match"]["unit_factor"] = format(factor, "f")
            if fx_rate is not None:
                meta["cost_match"]["fx"] = fx_pair
            if applied_rate != rate:
                meta["cost_match"]["applied_rate"] = format(applied_rate, "f")
            meta["price_suggestion"] = _build_price_suggestion_from_result(
                result,
                position_unit=position.unit or "",
                project_currency=project_currency or "EUR",
                existing_suggestion=meta.get("price_suggestion"),
            )
        elif not meta.get("price_suggestion"):
            meta["price_suggestion"] = _build_price_suggestion_from_result(
                result,
                position_unit=position.unit or "",
                project_currency=project_currency or "EUR",
                existing_suggestion=None,
            )
        if human_basis:
            # Keep the ruling already recorded on this line: the fresh offer
            # stays on the result row, the metadata keeps the human's
            # decision fields, and rate/total/basis are left alone.
            prior = dict((position.metadata_ or {}).get("cost_match") or {})
            for key in ("decision", "state", "decided_code", "decided_currency", "applied_rate"):
                if key in prior:
                    meta["cost_match"][key] = prior[key]
            meta["cost_match"]["state"] = prior.get("state", "pending_review")
        position.metadata_ = meta
        if human_basis:
            return True
        if unit_conflict or currency_mismatch:
            if (position.price_basis or "") in _AUTO_WRITTEN_BASES:
                position.unit_rate = "0"
                position.total = "0"
            position.price_basis = BOQ_BASIS_UNIT if unit_conflict else BOQ_BASIS_FX
            if not keep_prior:
                position.confidence = _stamp_confidence(result.confidence, meta)
            return False
        _rc_set = {str(rc) for rc in (result.reason_codes or ())}
        if (
            result.tier == TIER_NEEDS_REVIEW
            and "v2_single_voter" in _rc_set
            and "operator_precedent" not in _rc_set
        ):
            # V2 single_voter: the lone gate-verified voter's observed rate is
            # the suggestion - no second-opinion median applies. Never fires for
            # diverged lines carrying an unconfirmed operator_precedent.
            prior_rate_sv = _parse_rate(position.unit_rate)
            applied_rate = (result.suggested_rate or Decimal(0)).quantize(_CONFIDENCE_PLACES)
            if applied_rate > 0:
                position.unit_rate = format(applied_rate, "f")
                qty = _parse_rate(position.quantity)
                if qty is not None:
                    position.total = str((qty * applied_rate).quantize(_CONFIDENCE_PLACES))
                position.price_basis = BOQ_BASIS_HIGH
                position.confidence = _stamp_confidence(result.confidence, meta)
                if isinstance(meta.get("cost_match"), dict):
                    meta["cost_match"]["applied_rate"] = format(applied_rate, "f")
                carrier_sv = _lone_carrier_row(meta.get("resources"), prior_rate_sv)
                if carrier_sv is not None or not meta.get("resources"):
                    meta["resources"] = [
                        _carrier_replacement(
                            carrier_sv or {},
                            rate=applied_rate,
                            code=result.suggested_code,
                            description=result.suggested_description,
                            unit=position.unit,
                            currency=project_currency or None,
                        )
                    ]
                position.metadata_ = meta
                return True
            if (position.price_basis or "") in _AUTO_WRITTEN_BASES:
                position.unit_rate = "0"
                position.total = "0"
            position.price_basis = BOQ_BASIS_REVIEW
            return False
        if result.tier == TIER_NEEDS_REVIEW:
            # Unconfirmed operator_precedent or diverged corpus pools stay in
            # review for a human click — never auto-applied.
            if "operator_precedent" in _rc_set or "v2_diverged" in _rc_set:
                if (position.price_basis or "") in _AUTO_WRITTEN_BASES:
                    position.unit_rate = "0"
                    position.total = "0"
                position.price_basis = BOQ_BASIS_REVIEW
                if not keep_prior:
                    position.confidence = _stamp_confidence(result.confidence, meta)
                return False
            # Doctrine #1a / #2: when no literal match exists, if we have
            # verified semantic/hybrid canonized candidates (>=74–80%, same
            # object, no spec or unit conflict), price the line with their
            # trimmed canonized median rather than leaving it 0.00.
            ps_med_review = ((meta.get("price_suggestion") or {}).get("median") or {}).get("median")
            ps_rev_dec = _parse_rate(ps_med_review) if ps_med_review is not None else None
            if ps_rev_dec is not None and ps_rev_dec > 0 and not unit_conflict and not currency_mismatch:
                prior_rate_rev = _parse_rate(position.unit_rate)
                applied_rate = ps_rev_dec.quantize(_CONFIDENCE_PLACES)
                position.unit_rate = format(applied_rate, "f")
                qty = _parse_rate(position.quantity)
                if qty is not None:
                    position.total = str((qty * applied_rate).quantize(_CONFIDENCE_PLACES))
                position.price_basis = BOQ_BASIS_HIGH
                position.confidence = _stamp_confidence(result.confidence, meta)
                if isinstance(meta.get("cost_match"), dict):
                    meta["cost_match"]["applied_rate"] = format(applied_rate, "f")
                carrier_rev = _lone_carrier_row(meta.get("resources"), prior_rate_rev)
                if carrier_rev is not None or not meta.get("resources"):
                    meta["resources"] = [
                        _carrier_replacement(
                            carrier_rev or {},
                            rate=applied_rate,
                            code=result.suggested_code,
                            description=result.suggested_description,
                            unit=position.unit,
                            currency=project_currency or None,
                        )
                    ]
                position.metadata_ = meta
                return True
            if (position.price_basis or "") in _AUTO_WRITTEN_BASES:
                position.unit_rate = "0"
                position.total = "0"
            position.price_basis = BOQ_BASIS_REVIEW
            if not keep_prior:
                position.confidence = _stamp_confidence(result.confidence, meta)
            return False
        if keep_prior:
            # The earlier base's offer stands; the rejected result stays on
            # its own run row for the audit trail, and the position keeps
            # the rate/basis/confidence the better stage already set.
            return False
        prior_rate = _parse_rate(position.unit_rate)
        # V2 results already carry the gate-verified observed median in
        # suggested_rate - re-deriving a median from the snapshots would be a
        # second opinion overriding the veto-cell verdict.
        v2_lane = any(str(rc).startswith("v2_") for rc in (result.reason_codes or []))
        ps_med_raw = None if v2_lane else ((meta.get("price_suggestion") or {}).get("median") or {}).get("median")
        if ps_med_raw is None and not v2_lane:
            canon_one = [
                c for c in ((meta.get("price_suggestion") or {}).get("corpus") or [])
                if c.get("canonized") and c.get("rate_line_unit")
            ]
            if len(canon_one) == 1:
                ps_med_raw = canon_one[0].get("rate_line_unit")
        if (
            ps_med_raw is not None
            and result.tier in (TIER_EXACT, TIER_HIGH_CONFIDENCE)
            and not unit_conflict
            and not currency_mismatch
            # The statutory peg already resolved the currency cross on
            # ``applied_rate``; the suggestion median converted the same
            # figure under the era-uplift display doctrine - letting it
            # override here would double-convert the written rate.
            and fx_rate is None
        ):
            ps_dec = _parse_rate(ps_med_raw)
            if ps_dec is not None and ps_dec > 0:
                applied_rate = ps_dec
        applied_rate = applied_rate.quantize(_CONFIDENCE_PLACES)
        if isinstance(meta.get("cost_match"), dict) and applied_rate != rate:
            meta["cost_match"]["applied_rate"] = format(applied_rate, "f")
        position.unit_rate = format(applied_rate, "f")
        qty = _parse_rate(position.quantity)
        if qty is not None:
            position.total = str((qty * applied_rate).quantize(_CONFIDENCE_PLACES))
        basis = _TIER_BASIS.get(result.tier, BOQ_BASIS_REFERENCE)
        if "reference_price" in (result.reason_codes or []):
            basis = BOQ_BASIS_REFERENCE
        position.price_basis = basis
        position.confidence = _stamp_confidence(result.confidence, meta)
        carrier = _lone_carrier_row(meta.get("resources"), prior_rate)
        existing_resources = meta.get("resources")
        if carrier is not None or not existing_resources:
            # Two cases share the one stamp: a parked carrier carried the
            # superseded price and must be re-stamped so a later resource
            # edit cannot resurrect it; an empty/absent resources list
            # means the system wrote this price, and the matched row lands
            # as the line's carrier so its provenance expands in the grid
            # exactly like an operator-picked price does. A real multi-row
            # decomposition is left alone - it already discloses the
            # build-up. The applied figure is position-unit / project-
            # currency here, so the carrier tags that (not the suggestion's
            # own unit+currency, which would double-convert on a FX cross).
            meta["resources"] = [
                _carrier_replacement(
                    carrier or {},
                    rate=applied_rate,
                    code=result.suggested_code,
                    description=result.suggested_description,
                    unit=position.unit,
                    currency=project_currency or None,
                )
            ]
            position.metadata_ = meta
        return True

    async def _sync_position_from_decision(
        self,
        run: MatchRun,
        result: MatchResult,
        decision: MatchDecision,
        *,
        learn_ruling: bool = True,
        learned_out: list[str] | None = None,
    ) -> None:
        """Keep a BOQ-priced line in step with the ruling on its result.

        Only fires for runs raised by :meth:`run_boq_match` - their notes
        carry the submitted position ids in line order, so ``line_no`` maps
        straight back. A pasted-bill run has no positions to touch. A
        rejection clears the rate: keeping the offered number on a line a
        person just ruled wrong would resurrect the suggestion under their
        own authority.
        """
        position = await self._position_for_result(run, result)
        if position is None:
            return
        # A locked bill is frozen: the ruling stays recorded on the run but
        # the position's numbers do not move behind the lock.
        from app.modules.boq.models import BOQ

        # One column, not the whole bill (hunt 2026-11-23): a cold session.get(BOQ) loads every
        # position and markup through the selectin relationships.
        # ``boq`` is a header row (is_locked, project_id) - both are read below.
        boq = (
            await self.session.execute(
                select(BOQ.is_locked, BOQ.project_id).where(BOQ.id == position.boq_id)
            )
        ).first()
        if boq is not None and boq.is_locked:
            return
        meta = dict(position.metadata_ or {})
        cm = dict(meta.get("cost_match") or {})
        prior_rate = _parse_rate(position.unit_rate)
        if decision.decision == DECISION_REJECTED:
            position.unit_rate = "0"
            position.total = "0"
            position.price_basis = BOQ_BASIS_REJECTED
            cm["decision"] = DECISION_REJECTED
            cm["state"] = "rejected"
            if _lone_carrier_row(meta.get("resources"), prior_rate) is not None:
                # The rejected price may not linger as a parked carrier row
                # for the next resource-triggered edit to resurrect.
                meta["resources"] = []
        elif decision.decided_rate is not None:
            # The ruling adopts a corpus figure, so it passes through the same
            # normalisation the auto write-back applies: units convert at the
            # honest rate factor and BGN/EUR cross at the fixed peg. A unit
            # with no honest conversion keeps the reviewer's number - the
            # human explicitly ruled it, unlike a machine suggestion.
            decided_factor = unit_rate_factor(decision.decided_unit, position.unit)
            applied_rate = (
                decision.decided_rate * decided_factor
                if decided_factor is not None
                else decision.decided_rate
            )
            decided_currency = (decision.decided_currency or "").strip().upper()
            project_currency = ""
            if boq is not None:
                from app.modules.projects.models import Project

                project = await self.session.get(Project, boq.project_id)
                project_currency = (project.currency or "").strip().upper() if project else ""
            if (
                project_currency
                and decided_currency
                and decided_currency != project_currency
                and {decided_currency, project_currency} <= _FIXED_CURRENCY_RATES
            ):
                applied_rate = applied_rate * (
                    Decimal(1) / BGN_PER_EUR if project_currency == "EUR" else BGN_PER_EUR
                )
            position.unit_rate = format(applied_rate, "f")
            carrier = _lone_carrier_row(meta.get("resources"), prior_rate)
            existing_resources = meta.get("resources")
            if carrier is not None or not existing_resources:
                # Same stamp as the auto write-back: re-stamp a superseded
                # carrier, and when the line carries no resources at all the
                # ruled rate lands as its carrier so the row expands to show
                # where the price came from - operator and system
                # allocations expose the same ">" affordance.
                meta["resources"] = [
                    _carrier_replacement(
                        carrier or {},
                        rate=applied_rate,
                        code=decision.decided_code,
                        description=position.description,
                        unit=position.unit,
                        currency=project_currency or None,
                    )
                ]
            qty = _parse_rate(position.quantity)
            if qty is not None:
                position.total = str((qty * applied_rate).quantize(_CONFIDENCE_PLACES))
            declared_basis = (position.price_basis or "")
            position.price_basis = {
                DECISION_CONFIRMED: BOQ_BASIS_CONFIRMED,
                DECISION_OVERRIDDEN: BOQ_BASIS_OVERRIDDEN,
                DECISION_MANUAL: BOQ_BASIS_MANUAL,
            }.get(decision.decision, BOQ_BASIS_OVERRIDDEN)
            cm.update(
                {
                    "decision": decision.decision,
                    "decided_code": decision.decided_code,
                    "decided_currency": decision.decided_currency,
                    "state": decision.decision,
                }
            )
            if format(applied_rate, "f") != format(decision.decided_rate, "f"):
                cm["applied_rate"] = format(applied_rate, "f")
            # Learn-on-ruling: a deliberate ruling (``learn_ruling``) mints
            # the decided price as durable ``operator_pricelist`` evidence
            # through the sanitized promote writer - deduped, tombstone-
            # checked, signed at mint. The v64 freeze killed the implicit
            # garbage lane; this lane mints only what a person ruled, and
            # the row survives the bill it was made on. Bulk confirmation
            # passes learn_ruling=False unless the caller explicitly opts in.
            if learn_ruling:
                minted = await self._learn_ruling_price(run, result, decision)
                if minted is not None and learned_out is not None:
                    learned_out.append(minted)
        else:
            return
        meta["cost_match"] = cm
        position.metadata_ = meta
        await self.session.flush()

    async def _position_for_result(self, run: MatchRun, result: MatchResult) -> Any | None:
        """The BOQ position a result was scored for, or ``None``.

        ``run_boq_match`` stores the submitted position ids on ``run.notes``
        in line order; anything else returns ``None`` and callers no-op.
        """
        try:
            meta = json.loads(run.notes or "")
        except (TypeError, ValueError):
            return None
        ids = meta.get("positions") if isinstance(meta, dict) else None
        if not ids or not (1 <= result.line_no <= len(ids)):
            return None
        try:
            position_id = uuid.UUID(ids[result.line_no - 1])
        except (TypeError, ValueError):
            return None
        from app.modules.boq.models import Position

        return await self.session.get(Position, position_id)

    async def pending_queue(
        self, run: MatchRun, *, offset: int, limit: int
    ) -> tuple[int, list[MatchResult]]:
        """The run's pending queue rows whose line still has no rate.

        A pending result leaves the queue the moment its line earns a rate
        by ANY path - corpus apply, a sibling confirm, a manual edit, a
        different run's offer. The result row itself keeps
        ``decision_state='pending'`` so the audit trail stays honest; the
        queue is a view of work still owed, not of rows never touched.
        Results with no position mapping (paste/upload runs) can never be
        priced elsewhere, so they stay queue-visible.
        """
        results = [
            r for r in await self.result_repo.list_all_for_run(run.id)
            if r.tier in QUEUE_TIERS and r.decision_state == DECISION_PENDING
        ]
        ids = self._run_boq_meta(run).get("positions") or []
        if not ids:
            return len(results), results[offset : offset + limit]
        position_by_result: dict[uuid.UUID, uuid.UUID] = {}
        for r in results:
            index = r.line_no - 1
            if not (0 <= index < len(ids)):
                continue
            try:
                position_by_result[r.id] = uuid.UUID(str(ids[index]))
            except (TypeError, ValueError):
                continue
        priced: set[uuid.UUID] = set()
        if position_by_result:
            from app.modules.boq.models import Position

            rows = (
                await self.session.execute(
                    select(Position.id, Position.unit_rate).where(
                        Position.id.in_(set(position_by_result.values()))
                    )
                )
            ).all()
            priced = {pid for pid, rate in rows if not self._rate_empty(rate)}
        live = [
            r for r in results if position_by_result.get(r.id) not in priced
        ]
        return len(live), live[offset : offset + limit]

    # ── reading ─────────────────────────────────────────────────────────

    async def counts_for_runs(self, run_ids: list[uuid.UUID]) -> dict[uuid.UUID, MatchRunCounts]:
        """Aggregated tier and decision counts for several runs at once."""
        grouped = await self.result_repo.tier_decision_counts(run_ids)
        counts = {run_id: _counts_from_groups(buckets) for run_id, buckets in grouped.items()}
        # ``queue_length`` is the badge the reviewer reads next to the queue:
        # both must count the same rows, so the same live-position filter
        # ``pending_queue`` applies overrides the raw pending tally.
        live = await self._live_queue_lengths(run_ids)
        for run_id, bucket in counts.items():
            bucket.queue_length = live.get(run_id, 0)
        return counts

    async def _live_queue_lengths(self, run_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
        """Pending queue rows per run whose line still has no rate.

        The same rule ``pending_queue`` enforces, batched into three queries
        across every run so a run-list of badges costs the same as one.
        """
        if not run_ids:
            return {}
        runs = list(
            (
                await self.session.execute(
                    select(MatchRun).where(MatchRun.id.in_(run_ids))
                )
            ).scalars().all()
        )
        pending = list(
            (
                await self.session.execute(
                    select(MatchResult).where(
                        MatchResult.run_id.in_(run_ids),
                        MatchResult.tier.in_(QUEUE_TIERS),
                        MatchResult.decision_state == DECISION_PENDING,
                    )
                )
            ).scalars().all()
        )
        pid_by_result: dict[uuid.UUID, uuid.UUID] = {}
        for run in runs:
            ids = self._run_boq_meta(run).get("positions") or []
            for r in pending:
                if r.run_id != run.id:
                    continue
                index = r.line_no - 1
                if not (0 <= index < len(ids)):
                    continue
                try:
                    pid_by_result[r.id] = uuid.UUID(str(ids[index]))
                except (TypeError, ValueError):
                    continue
        priced: set[uuid.UUID] = set()
        if pid_by_result:
            from app.modules.boq.models import Position

            rows = (
                await self.session.execute(
                    select(Position.id, Position.unit_rate).where(
                        Position.id.in_(set(pid_by_result.values()))
                    )
                )
            ).all()
            priced = {pid for pid, rate in rows if not self._rate_empty(rate)}
        out: dict[uuid.UUID, int] = {}
        for r in pending:
            if pid_by_result.get(r.id) in priced:
                continue
            out[r.run_id] = out.get(r.run_id, 0) + 1
        return out

    async def positions_context(
        self, run: MatchRun, results: list[MatchResult]
    ) -> dict[uuid.UUID, tuple[uuid.UUID, str | None]]:
        """result.id -> (position_id, ordinal) for one page of results.

        The run's ``notes.positions`` list maps ``line_no`` onto the bill's
        position ids; one ``IN`` query resolves the page's ordinals so a
        queue row can show which grid line it rules on.
        """
        ids = self._run_boq_meta(run).get("positions") or []
        position_by_result: dict[uuid.UUID, uuid.UUID] = {}
        for r in results:
            index = r.line_no - 1
            if not (0 <= index < len(ids)):
                continue
            try:
                position_by_result[r.id] = uuid.UUID(str(ids[index]))
            except (TypeError, ValueError):
                continue
        if not position_by_result:
            return {}
        from app.modules.boq.models import Position

        rows = (
            await self.session.execute(
                select(Position.id, Position.ordinal).where(
                    Position.id.in_(set(position_by_result.values()))
                )
            )
        ).all()
        ordinal_by_id = {pid: ordinal for pid, ordinal in rows}
        return {
            rid: (pid, ordinal_by_id.get(pid))
            for rid, pid in position_by_result.items()
        }

    async def run_response(self, run: MatchRun) -> MatchRunResponse:
        """One run header with its counts filled in."""
        counts = await self.counts_for_runs([run.id])
        response = MatchRunResponse.model_validate(run)
        response.counts = counts.get(run.id, MatchRunCounts())
        return response

    def result_response(
        self,
        result: MatchResult,
        *,
        locale: str,
        web_estimate: WebEstimate | None = None,
    ) -> MatchResultResponse:
        """Shape one result for the API, rendered in ``locale``.

        The explanation is rendered here rather than stored: the reason codes
        are the durable record and the sentence is a view of them, so the same
        row reads in German for one reviewer and in Russian for the next.
        """
        response = MatchResultResponse.model_validate(result)
        if web_estimate is not None:
            estimate = WebEstimateResponse.model_validate(web_estimate)
            # A record earns ``web_verified`` only when real pages were
            # fetched behind it; model-knowledge answers stay ``ai_estimate``.
            estimate.source = "web_verified" if web_estimate.sources else "ai_estimate"
            response.web_estimate = estimate
        codes = list(result.reason_codes or [])
        if codes:
            score = MatchScore(
                confidence=float(result.confidence),
                band=_band(result.confidence),
                factors={name: float(value) for name, value in (result.factors or {}).items()
                         if isinstance(value, (int, float))},
                reasons=codes,
            )
            response.explanation = explain(score, locale=locale)
        if result.hint_code:
            response.hint = no_match_hint(result.hint_code, locale=locale)
        return response

    # ── the bill-level review hub ─────────────────────────────────────
    #
    # ``run_boq_match`` fans one bill out into one run per cost base per
    # 500-line chunk, which is why the run list could show a dozen cards for
    # a single workbook. The hub reverses that: one card per bill holding
    # every position that still has no rate, and on each position the single
    # most useful result across every base it was offered to.

    @staticmethod
    def _run_boq_meta(run: MatchRun) -> dict[str, Any]:
        try:
            meta = json.loads(run.notes or "")
        except (TypeError, ValueError):
            return {}
        return meta if isinstance(meta, dict) else {}

    async def _bill_runs(self, boq_id: uuid.UUID) -> list[MatchRun]:
        """Every run raised for this bill, oldest first."""
        stmt = (
            select(MatchRun)
            .where(MatchRun.notes.like(f'%"{boq_id}"%'))
            .order_by(MatchRun.created_at, MatchRun.id)
        )
        runs = list((await self.session.execute(stmt)).scalars().all())
        return [
            run for run in runs
            if self._run_boq_meta(run).get("boq_id") == str(boq_id)
        ]

    @staticmethod
    def _position_results(
        runs: list[MatchRun], results_by_run: dict[uuid.UUID, list[MatchResult]]
    ) -> dict[uuid.UUID, list[tuple[MatchRun, MatchResult]]]:
        """Map each submitted position to every (run, result) that scored it.

        ``run.notes`` carries the submitted position ids in line order, so
        ``line_no - 1`` is the index - the same contract
        :meth:`_position_for_result` applies per result.
        """
        covered: dict[uuid.UUID, list[tuple[MatchRun, MatchResult]]] = {}
        for run in runs:
            ids = CostMatchService._run_boq_meta(run).get("positions") or []
            for result in results_by_run.get(run.id, []):
                index = result.line_no - 1
                if not (0 <= index < len(ids)):
                    continue
                try:
                    position_id = uuid.UUID(str(ids[index]))
                except (TypeError, ValueError):
                    continue
                covered.setdefault(position_id, []).append((run, result))
        return covered

    @staticmethod
    def _pick_queue_result(
        entries: list[tuple[MatchRun, MatchResult]],
    ) -> MatchResult:
        """The one result of many a reviewer should see first.

        An open ruling outranks a settled one, an offer outranks a silent
        row, and a scored offer outranks a zeroed one. Among scored offers
        the card follows the contract ``best_match`` already applies inside
        a run: a verbatim row leads unconditionally, declared-spec agreement
        outranks generic overlap, and raw shared-content evidence beats the
        confidence number - which saturates at the review-band ceiling and
        cannot tell two partial rows apart. The newest run wins what is
        left - one card per line means something has to choose, and "the
        strongest live offer" is the choice a person would make.
        """
        def _key(entry: tuple[MatchRun, MatchResult]) -> tuple:
            run, result = entry
            factors = result.factors or {}
            return (
                result.decision_state == DECISION_PENDING,
                result.suggested_cost_item_id is not None or result.suggested_rate is not None,
                float(result.confidence or 0) > 0,
                float(factors.get("exact", 0.0)),
                float(factors.get("spec_match", 0.0)),
                float(factors.get("matched_tokens", 0.0)),
                float(result.confidence or 0),
                run.created_at,
            )

        return max(entries, key=_key)[1]

    async def _bill_positions(
        self, boq_id: uuid.UUID, runs: list[MatchRun]
    ) -> tuple[Any, dict[uuid.UUID, Any], dict[uuid.UUID, list[tuple[MatchRun, MatchResult]]]]:
        """The bill, its result-covered positions in order, and the result map."""
        from app.modules.boq.models import BOQ, Position

        # Header columns only (hunt 2026-11-23): callers read boq.name; session.get(BOQ) loaded
        # the whole bill through the selectin relationships per bill card / queue page.
        boq = (
            await self.session.execute(
                select(BOQ.id, BOQ.name, BOQ.project_id, BOQ.is_locked).where(BOQ.id == boq_id)
            )
        ).first()
        if boq is None:
            raise LookupError(f"BOQ {boq_id} not found")
        # One IN-fetch across the bill's runs replaces N per-run selects -
        # list_bills was issuing a full result-table read per run per bill.
        all_rows = list(
            (
                await self.session.execute(
                    select(MatchResult)
                    .where(MatchResult.run_id.in_([run.id for run in runs]))
                    .order_by(MatchResult.run_id, MatchResult.line_no, MatchResult.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        results_by_run: dict[uuid.UUID, list[MatchResult]] = {run.id: [] for run in runs}
        for row in all_rows:
            results_by_run.setdefault(row.run_id, []).append(row)
        covered = self._position_results(runs, results_by_run)
        if not covered:
            return boq, {}, {}
        stmt = (
            select(Position)
            .where(Position.id.in_(list(covered)))
            .order_by(Position.sort_order, Position.id)
        )
        positions = list((await self.session.execute(stmt)).scalars().all())
        return boq, {position.id: position for position in positions}, covered

    @staticmethod
    def _rate_empty(value: Any) -> bool:
        """True while a position's rate cell holds no usable number."""
        rate = _parse_rate(value)
        return rate is None or rate <= 0

    async def list_bills(self, project_id: uuid.UUID) -> list[BillSummary]:
        """One review card per bill: all unpriced lines, bases merged."""
        stmt = (
            select(MatchRun)
            .where(MatchRun.project_id == project_id)
            .order_by(MatchRun.created_at, MatchRun.id)
        )
        runs = list((await self.session.execute(stmt)).scalars().all())
        grouped: dict[uuid.UUID, list[MatchRun]] = {}
        for run in runs:
            raw = self._run_boq_meta(run).get("boq_id")
            if not raw:
                continue
            try:
                grouped.setdefault(uuid.UUID(str(raw)), []).append(run)
            except (TypeError, ValueError):
                continue
        # Live pending counts across every run in one batch - the same rule
        # the run queue enforces, so a card cannot claim a queue that is
        # empty when opened.
        all_run_ids = [run.id for group in grouped.values() for run in group]
        live_pending = await self._live_queue_lengths(all_run_ids)

        bills: list[BillSummary] = []
        for boq_id, group in grouped.items():
            try:
                boq, positions, _ = await self._bill_positions(boq_id, group)
            except LookupError:
                continue
            # The card reports the whole bill, not only the lines a run
            # covered - covered misses every never-matched leaf, so its
            # denominator reads smaller than the bill really is.
            from app.modules.boq.models import Position
            from app.modules.boq.service import SECTION_UNITS, _str_to_float

            leaf_rows = (
                await self.session.execute(
                    select(Position.unit, Position.quantity, Position.unit_rate).where(
                        Position.boq_id == boq_id
                    )
                )
            ).all()
            # Same leaf rule as boq.service._is_section: a header is a
            # section-unit row carrying neither quantity nor rate.
            leaves = [
                row for row in leaf_rows
                if not (
                    (row.unit or "").strip().lower() in SECTION_UNITS
                    and _str_to_float(row.quantity) == 0.0
                    and _str_to_float(row.unit_rate) == 0.0
                )
            ]
            unpriced = sum(1 for leaf in leaves if self._rate_empty(leaf.unit_rate))
            bills.append(BillSummary(
                boq_id=boq_id,
                name=(boq.name or group[0].source_label) or str(boq_id),
                run_ids=[run.id for run in group],
                positions_total=len(leaves),
                unpriced=unpriced,
                pending_results=sum(live_pending.get(run.id, 0) for run in group),
            ))
        bills.sort(key=lambda bill: bill.boq_id.hex)
        bills.sort(key=lambda bill: -bill.unpriced)
        return bills

    async def bill_queue(
        self, boq_id: uuid.UUID, *, locale: str, offset: int = 0, limit: int = 200
    ) -> BillQueueResponse:
        """The unified pending queue for one bill.

        A position enters while its rate cell is empty - every review-tier,
        unmatched, unit- or currency-withheld line, in whatever base saw it
        last. It leaves the moment any path writes a rate: corpus apply,
        human ruling, manual price. What a person sees per line is the
        single strongest open offer across all the bases it visited.
        """
        runs = await self._bill_runs(boq_id)
        boq, positions, covered = await self._bill_positions(boq_id, runs)
        unpriced_positions = [
            (position_id, position)
            for position_id, position in positions.items()
            if self._rate_empty(position.unit_rate)
        ]
        total_unpriced = len(unpriced_positions)
        if not total_unpriced:
            return BillQueueResponse(
                boq_id=boq_id,
                name=boq.name or "",
                total=0,
                offset=offset,
                limit=limit,
                items=[],
            )
        page_positions = unpriced_positions[offset:offset + limit]
        # A duplicate sibling the reviewer already priced is the strongest
        # evidence for the line - surface it ahead of every corpus offer.
        siblings: dict[uuid.UUID, dict[str, str]] = {}
        if page_positions:
            for group in await self.duplicate_groups(boq_id):
                priced_members = [m for m in group.members if m.priced]
                for member in group.members:
                    if member.priced or not priced_members or member.position_id in siblings:
                        continue
                    priced_sibling = priced_members[0]
                    siblings[member.position_id] = {
                        "position_id": str(priced_sibling.position_id),
                        "source_ref": priced_sibling.source_ref,
                        "description": priced_sibling.description,
                        "unit_rate": priced_sibling.unit_rate,
                        "kind": group.kind,
                    }
        items: list[BillQueueItem] = []
        for position_id, position in page_positions:
            entries = covered.get(position_id, [])
            pick = self._pick_queue_result(entries) if entries else None
            items.append(BillQueueItem(
                position_id=position_id,
                source_ref=(position.reference_code or ""),
                description=position.description or "",
                unit=position.unit or "",
                quantity=_parse_rate(position.quantity),
                unit_rate=position.unit_rate or "0",
                price_basis=position.price_basis,
                result=(self.result_response(pick, locale=locale) if pick is not None else None),
                sibling=siblings.get(position_id),
                coverage=[
                    {
                        "run_id": str(run.id),
                        "base": run.cost_source,
                        "tier": result.tier,
                        "decision_state": result.decision_state,
                    }
                    for run, result in entries
                ],
            ))
        return BillQueueResponse(
            boq_id=boq_id,
            name=boq.name or "",
            total=total_unpriced,
            offset=offset,
            limit=limit,
            items=items,
        )

    async def duplicate_groups(self, boq_id: uuid.UUID) -> list[DuplicateGroup]:
        """Cluster the bill's repeated lines by how repeatable they are.

        ``identical`` - same normalized description + folded unit: the bill
        literally asks the same question twice, so one ruling legitimately
        answers every member. ``similar`` - the canonical signature agrees
        (same object, same operations, same spec values) but the wording
        differs: probably the same item rephrased, a person confirms.
        ``variant`` - same object and operations but the spec bundle or
        residual vocabulary differs: the template family (doors, cable
        sections, rack sizes) - legitimately separate prices, grouped only
        so several can be selected together.

        The report is read-only: detection never writes a rate. Pricing
        flows through the ordinary per-position path so every applied row
        earns its own audit and corpus-learned evidence.
        """
        from app.modules.boq.models import BOQ
        from app.modules.boq.models import Position as _PosModel
        from app.modules.cost_match.bulgarian import is_structural
        from app.modules.cost_match.matcher import _fold_unit_key, normalize_text
        from app.modules.cost_match.work_catalog import canonical_work

        boq_exists = await self.session.scalar(select(BOQ.id).where(BOQ.id == boq_id))
        if boq_exists is None:
            raise LookupError(f"BOQ {boq_id} not found")
        raw_positions = (
            await self.session.execute(
                select(
                    _PosModel.id,
                    _PosModel.reference_code,
                    _PosModel.description,
                    _PosModel.unit,
                    _PosModel.quantity,
                    _PosModel.unit_rate,
                    _PosModel.price_basis,
                ).where(_PosModel.boq_id == boq_id)
            )
        ).all()
        eligible = [
            p
            for p in raw_positions
            if (p.unit or "").strip().lower() not in ("", "section")
            and (p.description or "").strip()
            and not is_structural(p.description)
        ]

        def _member(position: Any) -> DuplicateGroupMember:
            return DuplicateGroupMember(
                position_id=position.id,
                source_ref=position.reference_code or "",
                description=position.description or "",
                unit=position.unit or "",
                quantity=_parse_rate(position.quantity),
                unit_rate=position.unit_rate or "0",
                price_basis=position.price_basis,
                priced=not self._rate_empty(position.unit_rate),
            )

        def _sort_key(position: Any) -> tuple[str, str]:
            return ((position.reference_code or ""), str(position.id))

        # A - identical: byte-for-byte the same ask under unit folding.
        identical_buckets: dict[tuple[str, str], list[Any]] = {}
        for position in eligible:
            key = (
                normalize_text(position.description or ""),
                _fold_unit_key(position.unit or ""),
            )
            identical_buckets.setdefault(key, []).append(position)
        identical = [sorted(g, key=_sort_key) for g in identical_buckets.values() if len(g) > 1]
        identical_ids = {p.id for group in identical for p in group}

        # Signature keys for the remaining lines (memoized by normalized description).
        work_by_desc: dict[str, Any] = {}
        works: dict[uuid.UUID, Any] = {}
        for p in eligible:
            d_str = p.description or ""
            w = work_by_desc.get(d_str)
            if w is None:
                w = canonical_work(d_str)
                work_by_desc[d_str] = w
            works[p.id] = w

        def _sig_key(pid: uuid.UUID) -> tuple[Any, ...]:
            work = works[pid]
            return (
                work.object,
                work.operations,
                tuple(sorted((k, tuple(v)) for k, v in work.specs.items())),
            )

        def _fam_key(pid: uuid.UUID) -> tuple[Any, ...]:
            work = works[pid]
            return (work.object, work.operations)

        # B - similar: signature-equal, wording differs (the identical
        # members are already claimed above).
        sig_buckets: dict[tuple[Any, ...], list[Any]] = {}
        for position in eligible:
            if position.id in identical_ids:
                continue
            sig_buckets.setdefault(_sig_key(position.id), []).append(position)
        similar = [sorted(g, key=_sort_key) for g in sig_buckets.values() if len(g) > 1]

        # C - variant: every family holding more than one distinct
        # signature. The whole family lists - an identical subgroup inside
        # a variant family still belongs to the family, or the reviewer
        # loses the siblings when pricing the variant. Object-less
        # families only group when a residual term is shared, so "чела
        # стълби" clusters without lumping every unparsed line into one
        # bucket.
        fam_buckets: dict[tuple[Any, ...], list[Any]] = {}
        for position in eligible:
            fam_buckets.setdefault(_fam_key(position.id), []).append(position)
        variant: list[list[Any]] = []
        for (obj, _ops), members in fam_buckets.items():
            if len({_sig_key(member.id) for member in members}) < 2:
                continue
            if obj is None:
                shared = set(works[members[0].id].residual_terms)
                for member in members[1:]:
                    shared &= set(works[member.id].residual_terms)
                if not shared:
                    continue
            variant.append(sorted(members, key=_sort_key))

        groups = (
            [DuplicateGroup(kind="identical", members=[_member(p) for p in g]) for g in identical]
            + [DuplicateGroup(kind="similar", members=[_member(p) for p in g]) for g in similar]
            + [DuplicateGroup(kind="variant", members=[_member(p) for p in g]) for g in variant]
        )
        groups.sort(key=lambda g: (-len(g.members), g.members[0].source_ref))
        return groups

    async def record_review_event(
        self,
        result: MatchResult,
        *,
        event_type: str,
        payload: dict[str, Any],
        actor: uuid.UUID | None = None,
    ) -> ReviewEvent:
        """Persist one review-hub interaction; the stream replays a pass."""
        event = ReviewEvent(
            result_id=result.id,
            run_id=result.run_id,
            project_id=result.project_id,
            event_type=event_type,
            payload=payload,
            actor=actor,
        )
        self.session.add(event)
        await self.session.flush()
        return event

    async def list_review_events(self, result_id: uuid.UUID) -> list[ReviewEvent]:
        stmt = (
            select(ReviewEvent)
            .where(ReviewEvent.result_id == result_id)
            .order_by(ReviewEvent.created_at, ReviewEvent.id)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def criteria_search(
        self,
        result: MatchResult,
        data: CriteriaSearchRequest,
        *,
        actor: uuid.UUID | None = None,
    ) -> CriteriaSearchResponse:
        """Re-search the whole corpus under the roles the reviewer confirmed.

        The selected pairs become hard constraints on the corpus row's
        stored ``canonical_work``: "action" demands the line's operation in
        the row's operations, "object" demands the same object family, and so
        on. Nothing else filters - every source contributes, which is what
        "match against all cost db" means. Scoring then ranks the survivors
        by how well each answers the whole line, so the pick list stays
        honest rather than alphabetical.

        When the request carries the confirmed links themselves, the ``—``
        placeholders steer the constraint: both sides declared unions the
        two values (synonym pairs like Полагане/Направа stay legal), a
        query-side ``—`` adopts the candidate's declared value, and a
        candidate-side ``—`` is the reviewer saying "that detail need not
        be proved" - which must not turn into a hard equality on a field
        the suggestion never stated. ``terms`` adds clicked word filters on
        top: each term has to show up in the row's searchable text.
        """
        from sqlalchemy import String, and_, cast, func
        from sqlalchemy.dialects.postgresql import ARRAY, JSONB

        from app.modules.cost_match.retrieval_bg import quotation_text
        from app.modules.cost_match.work_catalog import canonical_work

        query = (
            (result.factors or {}).get("effective_work_description")
            or result.source_description
        )
        q = canonical_work(query)
        c = canonical_work(result.suggested_description) if result.suggested_description else None
        work = cast(CostItem.metadata_["canonical_work"]["work"], JSONB)

        # The line's measurement axis travels with the request: a reviewer-
        # corrected unit overrides the stored one, and the line's final
        # price becomes a band that flags hits whose rates cannot plausibly
        # price this line - visibility law holds, they sort below in-band
        # rows rather than disappearing.
        eff_unit = (data.unit or "").strip() or result.source_unit or ""
        constraints: dict[str, Any] = {}
        target_rate = data.target_rate_eur
        rate_band: tuple[Decimal, Decimal] | None = None
        if target_rate is not None and target_rate > 0:
            window = data.rate_window if data.rate_window > 0 else Decimal("0.5")
            rate_band = (
                target_rate * (Decimal(1) - window),
                target_rate * (Decimal(1) + window),
            )
            constraints["target_rate_eur"] = str(target_rate)
            constraints["rate_window"] = str(window)

        def _price_in_band(item: CostItem) -> bool | None:
            """Rate inside the line's price band; None when no rate exists."""
            if rate_band is None:
                return None
            rate = _parse_rate(item.rate)
            if rate is None:
                return None
            return rate_band[0] <= rate <= rate_band[1]

        def _shared(path: str, wanted: set[str]) -> Any:
            if not wanted:
                return None
            elem = work[path]
            return and_(
                func.jsonb_typeof(elem) == "array",
                elem.op("?|")(cast(sorted(wanted), ARRAY(String))),
            )

        conjuncts: list[Any] = []
        spec_wanted: set[str] = set()
        link_by_role = {
            link.role: link for link in data.links if link.role
        }
        roles = list(
            dict.fromkeys(
                [link.role for link in data.links if link.role]
                or [role for role in data.roles if role]
            )
        )

        def _vec(value: Any) -> tuple[str, ...]:
            if value is None:
                return ()
            if isinstance(value, str):
                return (value,) if value else ()
            return tuple(value)

        def _wanted(role: str, q_vec: Any, c_vec: Any) -> set[str]:
            """Values the confirmed pair legitimately constrains on.

            Link-aware calls read the displayed pair: a candidate-side `—`
            means the reviewer accepted silence, so nothing constrains; a
            query-side `—` adopts the candidate's declared value; two
            declared sides union. Roles-only calls (scripts/tests) keep the
            old contract - the line's value with the suggestion's standing
            in when the line is silent.
            """
            link = link_by_role.get(role)
            q_set, c_set = set(_vec(q_vec)), set(_vec(c_vec))
            if link is None:
                return q_set | c_set
            q_declared = link.query.strip() not in ("", "—")
            c_declared = link.candidate.strip() not in ("", "—")
            if q_declared and c_declared:
                return q_set | c_set
            return c_set if c_declared else set()

        for role in roles:
            if role == "action":
                wanted = _wanted(role, q.operations[:1], c.operations[:1] if c else ())
                cond = _shared("operations", wanted)
            elif role == "object":
                wanted = _wanted(role, q.object, c.object if c else None)
                cond = work["object"].as_string().in_(sorted(wanted)) if wanted else None
            elif role == "material":
                wanted = _wanted(role, q.materials, c.materials if c else ())
                cond = _shared("materials", wanted)
            elif role == "location":
                wanted = _wanted(role, q.locations, c.locations if c else ())
                cond = _shared("locations", wanted)
            elif role == "scope":
                wanted = _wanted(role, q.scope, c.scope if c else None)
                cond = work["scope"].as_string().in_(sorted(wanted)) if wanted else None
            elif role == "inclusions":
                wanted = _wanted(role, q.inclusions, c.inclusions if c else ())
                cond = _shared("inclusions", wanted)
            elif role == "exclusions":
                wanted = _wanted(role, q.exclusions, c.exclusions if c else ())
                cond = _shared("exclusions", wanted)
            elif role == "details":
                # spec values live in a JSONB object keyed by spec class; a
                # share-any-value test is cheaper in Python than in SQL.
                wanted = _wanted(
                    role,
                    {v for values in q.specs.values() for v in values},
                    {v for values in (c.specs if c else {}).values() for v in values},
                )
                spec_wanted |= wanted
                cond = None
            else:
                continue
            if wanted:
                constraints[role] = sorted(wanted)
            if cond is not None:
                conjuncts.append(cond)

        # Clicked word chips: every selected term must literally appear in
        # the row's searchable text. ``search_text`` carries the normalized
        # description used for retrieval, so a substring test against it
        # matches what the reviewer read off the line.
        terms = [term.strip() for term in data.terms if term and term.strip()]
        if terms:
            constraints["terms"] = terms
        term_lower = [term.casefold() for term in terms]

        stmt = select(CostItem).where(CostItem.is_active.is_(True))
        for cond in conjuncts:
            stmt = stmt.where(cond)
        stream = await self.session.stream_scalars(stmt.execution_options(yield_per=512))
        rows = [item async for item in stream]

        def _signature(item: CostItem) -> dict[str, Any]:
            return ((item.metadata_ or {}).get("canonical_work") or {}).get("work") or {}

        def _spec_shares(item: CostItem) -> bool:
            if not spec_wanted:
                return True
            specs = _signature(item).get("specs") or {}
            have = {v for values in specs.values() for v in (values or [])}
            return bool(have & spec_wanted)

        def _terms_hit(item: CostItem) -> list[str]:
            """Clicked terms literally present in the row's searchable text."""
            if not term_lower:
                return []
            haystack = " ".join(
                (
                    quotation_text(item),
                    str(item.code or ""),
                    str((item.metadata_ or {}).get("search_text") or ""),
                )
            ).casefold()
            return [term for term in term_lower if term in haystack]

        rows = [item for item in rows if _spec_shares(item)]
        # Terms are a soft word filter on top of the hard role constraints:
        # every selected term must appear when some row satisfies them all,
        # but an empty AND must not blank the pick list - the reviewer then
        # sees the closest coverage first, with the missed terms flagged on
        # each hit rather than hidden.
        term_hits: dict[Any, list[str]] = {}
        terms_mode = "all"
        if term_lower:
            hit_map = {item.id: _terms_hit(item) for item in rows}
            full = [item for item in rows if len(hit_map[item.id]) == len(term_lower)]
            if full:
                rows = full
            else:
                terms_mode = "partial"
                partial = [(item, hit_map[item.id]) for item in rows if hit_map[item.id]]
                partial.sort(key=lambda pair: (-len(pair[1]), pair[0].code or "", str(pair[0].id)))
                rows = [item for item, _ in partial]
                term_hits = {item.id: hits for item, hits in partial}
                constraints["terms_mode"] = "partial"
        scanned = len(rows)

        # score_match reparses every row's Bulgarian text, so an unbounded
        # survivor set costs seconds per thousand rows. A signature-overlap
        # pre-rank keeps the expensive parse for the rows that can actually
        # make the pick list.
        max_scored = max(data.limit * 5, 250)
        if len(rows) > max_scored:
            q_sets = {
                "operations": set(q.operations),
                "materials": set(q.materials),
                "locations": set(q.locations),
                "inclusions": set(q.inclusions),
                "exclusions": set(q.exclusions),
            }
            q_specs = {v for values in q.specs.values() for v in values}

            def _pre_rank(item: CostItem) -> tuple[int, int, str, str]:
                signature = _signature(item)
                shared = 0
                for key, wanted in q_sets.items():
                    values = signature.get(key)
                    if wanted and isinstance(values, list) and set(values) & wanted:
                        shared += 1
                if q.object and signature.get("object") == q.object:
                    shared += 1
                if q.scope and signature.get("scope") == q.scope:
                    shared += 1
                specs = signature.get("specs") or {}
                have = {v for values in specs.values() for v in (values or [])}
                shared += len(have & q_specs)
                unit_hit = 1 if item.unit == eff_unit else 0
                return (shared, unit_hit, item.code or "", str(item.id))

            rows.sort(key=_pre_rank, reverse=True)
            rows = rows[:max_scored]

        scored: list[tuple[CostItem, MatchScore]] = []
        for item in rows:
            score = score_match(
                query,
                quotation_text(item),
                query_unit=eff_unit,
                candidate_unit=item.unit,
            )
            scored.append((item, score))
        # The pick list is a constraint satisfaction list, not a similarity
        # list: a row dimensionally unable to price the line (бр/kg against
        # an м² ask) fails the unit constraint regardless of text overlap.
        # It stays visible - flagged unmatched - but never outranks a row
        # that can actually carry the line's measurement.
        def _unit_ok(item: CostItem, score: MatchScore) -> bool:
            if "unit_mismatch" in score.reasons:
                return False
            return units_compatible(eff_unit, item.unit) is not False

        scored.sort(
            key=lambda pair: (
                not _unit_ok(pair[0], pair[1]),
                _price_in_band(pair[0]) is False,
                -len(term_hits.get(pair[0].id, term_lower)),
                -pair[1].confidence,
                pair[0].code,
                str(pair[0].id),
            )
        )

        hits = []
        for item, score in scored[: data.limit]:
            codes = list(score.reasons)
            in_band = _price_in_band(item)
            if in_band is True:
                codes.append("price_in_band")
            elif in_band is False:
                codes.append("price_out_of_band")
            if terms_mode == "partial":
                covered = term_hits.get(item.id, [])
                codes.append(f"terms_matched:{len(covered)}/{len(term_lower)}")
                codes.extend(f"term_missed:{t}" for t in term_lower if t not in covered)
            hits.append(
                CriteriaSearchHit(
                    cost_item_id=item.id,
                    code=item.code or "",
                    description=quotation_text(item),
                    unit=item.unit or "",
                    rate=_parse_rate(item.rate),
                    currency=item.currency or "",
                    cost_source=item.source or "",
                    confidence=Decimal(str(score.confidence)).quantize(_CONFIDENCE_PLACES),
                    band=score.band,
                    matched=_unit_ok(item, score),
                    reason_codes=codes,
                )
            )
        await self.record_review_event(
            result,
            event_type=REVIEW_EVENT_CRITERIA_SEARCH,
            actor=actor,
            payload={
                "roles": roles,
                "links": [
                    {"role": link.role, "query": link.query, "candidate": link.candidate}
                    for link in data.links
                ],
                "terms": terms,
                "constraints": constraints,
                "scanned": scanned,
                "hits": [
                    {
                        "cost_item_id": str(hit.cost_item_id),
                        "code": hit.code,
                        "cost_source": hit.cost_source,
                        "confidence": str(hit.confidence),
                        "band": hit.band,
                    }
                    for hit in hits[:20]
                ],
            },
        )
        return CriteriaSearchResponse(
            result_id=result.id,
            roles=roles,
            constraints=constraints,
            scanned=scanned,
            items=hits,
        )

    # ── deciding ────────────────────────────────────────────────────────

    def _seq_cache(self) -> dict[uuid.UUID, int]:
        """Per-service-instance ledger of next ruling seqs.

        Read-through to ``decision_repo.next_seq`` on a miss; bulk lanes
        prefetch the whole cohort in one GROUP BY. The uniqueness guard
        is untouched - ``(result_id, seq)`` still rejects a concurrent
        writer, the cache only removes re-reads inside this transaction.
        """
        cache = getattr(self, "_decision_seq_cache", None)
        if cache is None:
            cache = self._decision_seq_cache = {}
        return cache

    async def _next_seq(self, result_id: uuid.UUID) -> int:
        cache = self._seq_cache()
        nxt = cache.get(result_id)
        if nxt is None:
            nxt = await self.decision_repo.next_seq(result_id)
        cache[result_id] = nxt + 1
        return nxt

    async def _prefetch_decision_seqs(self, result_ids: list[uuid.UUID]) -> None:
        cache = self._seq_cache()
        missing = [r for r in result_ids if r not in cache]
        if missing:
            cache.update(await self.decision_repo.max_next_seqs(missing))
        for rid in result_ids:
            cache.setdefault(rid, 1)

    async def record_decision(
        self,
        run: MatchRun,
        result: MatchResult,
        data: MatchDecisionCreate,
        *,
        decided_by: uuid.UUID | None,
        run_results: list[MatchResult] | None = None,
        learn_ruling: bool = True,
        learned_out: list[str] | None = None,
    ) -> MatchDecision:
        """Record one person's ruling on one result.

        Appends to the ruling history rather than overwriting it, so changing
        your mind is visible instead of invisible, and moves the result's
        ``decision_state`` to match. The confidence and tier the machine was
        showing at that moment are frozen onto the ruling, because the point
        of the record is what the reviewer was looking at, not what the row
        says today.

        Args:
            run: The run the result belongs to, used to scope an override
                target to the same cost base and to refuse rulings on a
                closed run.
            result: The line being ruled on.
            data: The ruling.
            decided_by: The reviewer. Recorded on the row; a ruling without
                one is an ERROR from ``cost_match.decision_has_reviewer``.
            learn_ruling: Whether the ruling may mint learned corpus
                evidence. Deliberate per-line rulings keep it on; bulk
                confirmation passes the caller's explicit
                ``learn_to_corpus`` opt-in - off by default, because one
                click standing behind hundreds of suggestions must never
                silently manufacture corpus authority.
            learned_out: Optional sink that collects the corpus codes this
                ruling actually minted (``OPR-L-*``); callers that report a
                learned count pass a list, everyone else omits it.

        Returns:
            The persisted ruling.

        Raises:
            RunClosedError: The run's review has been closed.
            NoSuggestionToConfirmError: Confirming a line that got no
                suggestion.
            DecisionPayloadError: The payload contradicts the ruling.
            LookupError: The override target is not an active item of this
                run's cost base.
        """
        if run.status == RUN_STATUS_CLOSED:
            raise RunClosedError(run.id)

        snapshot: dict[str, Any] = {
            "decided_cost_item_id": None,
            "decided_code": "",
            "decided_description": "",
            "decided_unit": "",
            "decided_rate": None,
            "decided_currency": "",
        }
        note_marker = ""

        if data.decision == DECISION_CONFIRMED:
            if data.cost_item_id is not None and str(data.cost_item_id) != str(
                result.suggested_cost_item_id
            ):
                raise DecisionPayloadError(
                    "a confirmation adopts the suggestion as it stands; use 'overridden' to choose another item"
                )
            if result.suggested_cost_item_id is None:
                raise NoSuggestionToConfirmError(result.id)
            pooled = "pooled_median" in (result.reason_codes or []) or (
                (result.factors or {}).get("pool_median") is not None
            )
            if pooled:
                # The suggested rate is a synthetic pool median - no single
                # corpus row ever carried it, so the ruling must not pair
                # one member's identity with a price that member never had.
                snapshot.update(
                    decided_cost_item_id=None,
                    decided_code="",
                    decided_description=result.suggested_description,
                    decided_unit=result.suggested_unit,
                    decided_rate=result.suggested_rate,
                    decided_currency=result.suggested_currency,
                )
            else:
                snapshot.update(
                    decided_cost_item_id=result.suggested_cost_item_id,
                    decided_code=result.suggested_code,
                    decided_description=result.suggested_description,
                    decided_unit=result.suggested_unit,
                    decided_rate=result.suggested_rate,
                    decided_currency=result.suggested_currency,
                )
        elif data.decision == DECISION_OVERRIDDEN:
            if data.cost_item_id is None:
                raise DecisionPayloadError("an override must name the cost item to adopt")
            item = await self.base_repo.get_active(
                data.cost_item_id,
                cost_source=run.cost_source,
                region=run.region,
                catalog_id=run.catalog_id,
            )
            cross_base_pick = item is None
            if cross_base_pick:
                # A criteria-search pick may come from any base - the whole
                # corpus is what the reviewer searched. The run's pin scopes
                # what the machine offers, not what a person may rule on;
                # the note marker keeps the foreign price level visible.
                item = await self.base_repo.get_active(data.cost_item_id)
            if item is None:
                raise LookupError("cost item is not an active corpus entry")
            if cross_base_pick:
                note_marker = (
                    f"[cross-base pick: {item.source or '?'}"
                    f"{('/' + item.region) if item.region else ''}]"
                )
            snapshot.update(
                decided_cost_item_id=item.id,
                decided_code=item.code,
                decided_description=_localized_description(item, run.source_locale),
                decided_unit=item.unit,
                decided_rate=_parse_rate(item.rate),
                decided_currency=item.currency,
            )
        elif data.decision == DECISION_MANUAL:
            if data.rate is None or data.rate <= 0:
                raise DecisionPayloadError("a manual ruling must carry a positive rate")
            if data.cost_item_id is not None:
                raise DecisionPayloadError("a manual ruling names no cost item - that is what makes it manual")
            # The price stands on the reviewer, so the snapshot describes the
            # line itself: no borrowed corpus code, no borrowed description.
            snapshot.update(
                decided_description=result.source_description,
                decided_unit=result.source_unit,
                decided_rate=data.rate,
                decided_currency=(data.currency or "EUR").strip().upper() or "EUR",
            )
        elif data.cost_item_id is not None:
            raise DecisionPayloadError("a rejection adopts no cost item, so it must not name one")
        if data.decision != DECISION_MANUAL and data.rate is not None:
            raise DecisionPayloadError("a rate is only meaningful on a manual ruling")

        chosen_links: list[tuple[dict[str, str], str, CostItem]] = []
        if data.semantic_choices:
            if data.decision == DECISION_MANUAL:
                raise DecisionPayloadError('a manually supplied price has no corpus work link to verify')
            target_id = (data.cost_item_id if data.decision == DECISION_OVERRIDDEN
                         else result.suggested_cost_item_id)
            query = ((result.factors or {}).get('effective_work_description')
                     or result.source_description)
            items: dict[uuid.UUID, CostItem] = {}
            seen: set[tuple[uuid.UUID, str]] = set()
            for choice in data.semantic_choices:
                item_id = choice.cost_item_id or target_id
                if item_id is None or item_id not in {target_id, result.suggested_cost_item_id}:
                    raise DecisionPayloadError('semantic link belongs to a different quotation')
                if item_id not in items:
                    active = await self.base_repo.get_active(
                        item_id, cost_source=run.cost_source, region=run.region,
                        catalog_id=run.catalog_id,
                    )
                    if active is None:
                        active = await self.base_repo.get_active(item_id)
                    if active is None:
                        raise LookupError('semantic feedback needs an active quotation')
                    items[item_id] = active
                evidence = _to_candidate(items[item_id], 'bg').text
                by_id = {link['id']: link for link in semantic_links(query, evidence)}
                if (item_id, choice.link_id) in seen or choice.link_id not in by_id:
                    raise DecisionPayloadError('unknown or repeated semantic link for this quotation')
                seen.add((item_id, choice.link_id))
                chosen_links.append((by_id[choice.link_id], choice.verdict, items[item_id]))

        decision = MatchDecision(
            result_id=result.id,
            run_id=result.run_id,
            seq=await self._next_seq(result.id),
            decision=data.decision,
            tier_at_decision=result.tier,
            confidence_at_decision=result.confidence,
            decided_by=decided_by,
            note='; '.join(filter(None, [data.note, note_marker, *(
                f"[{item.code}] {link['label']}: {link['query']} ↔ {link['candidate']} = "
                f"{'същото' if verdict == 'same' else 'различно'}"
                for link, verdict, item in chosen_links
            )])) or None,
            **snapshot,
        )
        await self.decision_repo.create(decision)
        await self.session.flush()
        await self._record_pattern(run, result, decision, chosen_links)
        result.decision_state = data.decision
        await self.session.flush()
        await self._sync_position_from_decision(
            run, result, decision, learn_ruling=learn_ruling,
            learned_out=learned_out,
        )
        await self._propagate_to_duplicates(
            run,
            result,
            decision,
            decided_by,
            run_results=run_results,
            learn_ruling=learn_ruling,
            learned_out=learned_out,
        )
        if data.decision == DECISION_OVERRIDDEN:
            # The pick that closes a criteria-search trail: replaying reads
            # search → pick → decision on one result without joining tables.
            await self.record_review_event(
                result,
                event_type=REVIEW_EVENT_PICK,
                actor=decided_by,
                payload={
                    "cost_item_id": str(decision.decided_cost_item_id or ""),
                    "code": decision.decided_code,
                    "decision_id": str(decision.id),
                },
            )

        event_bus.publish_detached(
            events.MATCH_REVIEWED,
            {
                "result_id": str(result.id),
                "run_id": str(result.run_id),
                "project_id": str(result.project_id),
                "decision": data.decision,
                "decided_by": str(decided_by) if decided_by else None,
                "tenant_id": str(run.tenant_id) if run.tenant_id else None,
            },
            source_module=events.SOURCE_MODULE,
        )
        return decision

    async def promote_operator_price(
        self,
        run: MatchRun,
        result: MatchResult,
        *,
        decided_by: uuid.UUID | None,
    ) -> dict[str, Any]:
        """The sanctioned 'promote to corpus' lane: an admin's manual ruling
        price becomes a declared ``operator_pricelist`` corpus row.

        Why this exists: the v64 write-freeze amputated every *implicit*
        mint (rulings and typed rates never auto-enter the corpus - 1,913
        garbage rows proved why). Promotion is the deliberate counterpart:
        an explicit admin act that says "this typed price IS evidence",
        written with full provenance so it can be audited and tombstoned
        like any corpus row.

        Guards (anti-poison, all mechanism-level):
          - only a ``manual`` decision's decided_rate is promotable - the
            price a person actually typed, never a machine suggestion
          - rate must be positive; unit must fold and may not be ``%``
            (markup coefficient, never a comparable price)
          - description must be real work text (>=3 chars, not boilerplate)
          - ``tombstone_blocks_write`` honoured - an operator-deleted claim
            stays dead
          - idempotent: code is deterministic (``OPR-M-{result.id}``) and an
            existing identical claim returns 'already_evidence', so a second
            click can never fork a row

        The row lands active and sig-terms synced (searchable immediately);
        the v2 index pool sees it after the next index bake - the response
        says so explicitly.
        """
        from app.modules.accounts.scope import current_scope
        from app.modules.cost_match.bulgarian import is_boilerplate
        from app.modules.cost_match.vocab.units_bg import canonical_unit

        _scope = current_scope()
        if _scope is None or _scope.is_platform_admin is not True:
            raise DecisionPayloadError(
                "Only the platform administrator may write to the price corpus."
            )

        decision = (
            await self.session.execute(
                select(MatchDecision)
                .where(MatchDecision.result_id == result.id)
                .where(MatchDecision.decision == DECISION_MANUAL)
                .order_by(MatchDecision.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if decision is None:
            raise DecisionPayloadError(
                "no manual ruling on this line - there is no typed price to promote"
            )
        rate = decision.decided_rate
        if rate is None or Decimal(str(rate)) <= 0:
            raise DecisionPayloadError("the manual ruling carries no positive rate")

        description = (
            (result.factors or {}).get("effective_work_description")
            or result.source_description
            or ""
        ).strip()
        if len(description) < 3 or is_boilerplate(description):
            raise DecisionPayloadError(
                "the line's text is not priceable work (boilerplate or fragment)"
            )
        # The unit column stores a unit spelling every downstream gate can
        # parse - ``normalize_unit`` returns the DIMENSION ("volume"), which
        # mints an unparseable unit: units_compatible -> None, no veto, and
        # the row applies across dimensions at factor 1. canonical_unit keeps
        # the real spelling ("м3"); unknown spellings fall back to verbatim.
        unit = canonical_unit(result.source_unit or "") or (result.source_unit or "").strip()
        if not unit:
            raise DecisionPayloadError("the line carries no usable unit of measurement")
        if unit.rstrip(".").lower() == "%":
            raise DecisionPayloadError(
                "a percent unit is a markup coefficient, never a corpus price"
            )

        # Promotion target (audit phase 3): a PLATFORM admin promotes to the
        # shared market base (catalog None); anyone else - account admins
        # included - promotes into the account's own catalog. "Потвърди"
        # confirms for the account, not for the DB.
        from app.modules.accounts.pricing import account_price_catalog_id
        from app.modules.accounts.scope import is_platform_admin_request

        _target_catalog = (
            None
            if is_platform_admin_request()
            else await account_price_catalog_id(self.session, currency=str(decision.decided_currency or "EUR"))
        )
        return await self._mint_operator_price_claim(
            code=f"OPR-M-{result.id}",
            catalog_id=_target_catalog,
            description=description,
            unit=unit,
            rate=Decimal(str(rate)),
            currency=str(decision.decided_currency or "EUR"),
            region=str(run.region or "BG"),
            metadata={
                "learned_from": "manual_ruling",
                "origin_kind": "operator_promotion",
                "origin_ref": str(decision.id),
                "origin_note": "admin-promoted manual ruling price",
                "seed_file": "operator_promotion",
                "source_record": {
                    "result_id": str(result.id),
                    "run_id": str(result.run_id),
                    "decision_id": str(decision.id),
                    "promoted_by": str(decided_by) if decided_by else None,
                    "line_text": description,
                    "line_unit": unit,
                },
            },
        )

    async def _mint_claim_in_savepoint(self, **kwargs: Any) -> dict[str, Any]:
        """``_mint_operator_price_claim`` inside a SAVEPOINT (hunt 2026-11-23).

        Per-line learn loops catch a failed mint and ``continue``. Without a savepoint a
        DB-level failure (deadlock, gate refusal) leaves the shared session in a failed
        transaction - every later line then dies with PendingRollbackError and the whole
        confirm job fails (log: 170 PendingRollbackError lines, confirm job 2026-11-17 05:47).
        The savepoint rolls back only the failed mint; a success is released into the outer
        transaction unchanged.
        """
        async with self.session.begin_nested():
            return await self._mint_operator_price_claim(**kwargs)

    async def _mint_operator_price_claim(
        self,
        *,
        code: str,
        description: str,
        unit: str,
        rate: Decimal,
        currency: str,
        region: str,
        metadata: dict[str, Any],
        catalog_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Mint one ``operator_pricelist`` corpus row - the shared writer.

        ``catalog_id`` (audit phase 3, operator ruling "Потвърди confirms for
        the account, not for the DB"): the account's own catalog for every
        learned / confirmed price; ``None`` ONLY for a platform admin's
        explicit promotion to the shared market base.

        One code path for every lane that turns an operator price into
        corpus evidence (explicit promotion, learn-on-ruling): same-claim
        dedupe across ALL corpus sources, deterministic-code idempotency,
        tombstone honours, canonical signatures stamped at mint, sig-terms
        synced in the same armed block. Raises ``DecisionPayloadError`` when
        a tombstone or a dead code forbids the write; callers that must not
        fail a ruling over a claim catch it.
        """
        from app.modules.accounts.scope import current_scope

        _scope = current_scope()
        if _scope is None or _scope.is_platform_admin is not True:
            raise DecisionPayloadError(
                "Only the platform administrator may write to the price corpus."
            )
        from app.modules.cost_match.hash_lane import hash_lane_signature
        from app.modules.cost_match.matcher import _fold_unit_key
        from app.modules.cost_match.retrieval_bg import (
            sig_terms_for_work,
            signature_for_text,
            sync_sig_terms,
        )
        from app.modules.costs.corpus_gate import corpus_write_armed
        from app.modules.costs.repository import claim_tombstoned, tombstone_blocks_write

        # Read-only evidence scans first (no arming needed for reads), then
        # every corpus write — tombstone check, mint, sig sync — inside one
        # armed block, mirroring the feed lane's armed-session semantics.
        existing = await self.session.scalar(
            select(CostItem).where(
                CostItem.code == code,
                CostItem.source == "operator_pricelist",
                CostItem.region == region,
            )
        )
        if existing is not None:
            if not existing.is_active:
                raise DecisionPayloadError(
                    "this promotion was operator-deleted before "
                    f"({existing.code}) - a killed claim stays dead; undelete it first"
                )
            return {
                "promoted": False,
                "already_promoted": True,
                "cost_item_id": str(existing.id),
                "code": existing.code,
                "rate": str(existing.rate),
                "currency": existing.currency,
            }

        # Identical live claim (same work, same price) is already evidence;
        # the spread report below shows the pool the promoted row will join.
        # The DB-side prefilter narrows to rows sharing the longest content
        # token; the Python fold then decides exact same-work identity.
        q = normalize_text(description) or description.strip().lower()
        uf = _fold_unit_key(unit) or unit.lower()
        # Same-work pool narrowing: a row with an identical normalized
        # description carries the identical signature term set, so one
        # indexed term posting is a guaranteed superset of the pool - the
        # Python fold below decides equality. The folded-ILIKE path stays as
        # fallback for texts that yield no signature terms at all.
        _q_terms = [
            t
            for c, t in sig_terms_for_work(
                (signature_for_text(description, []) or {}).get("work") or {}
            )
            if c == "t" and len(t) >= 3
        ]
        active_rows: list[CostItem] = []
        if _q_terms:
            from sqlalchemy import text as _sa_text

            _probe_t = max(_q_terms, key=len)
            _ids = (
                await self.session.execute(
                    _sa_text(
                        "SELECT DISTINCT item_id FROM oe_costs_sig_terms "
                        "WHERE cls = 't' AND term = :t"
                    ),
                    {"t": _probe_t},
                )
            ).scalars().all()
            if _ids:
                active_rows = (
                    await self.session.execute(
                        select(CostItem).where(
                            CostItem.is_active.is_(True),
                            CostItem.id.in_([str(i) for i in _ids]),
                        )
                    )
                ).scalars().all()
        else:
            probe = max(
                (tok for tok in q.split() if len(tok) >= 3),
                key=len,
                default="",
            )
            if probe:
                from app.modules.costs.repository import _folded
                active_rows = (
                    await self.session.execute(
                        select(CostItem).where(
                            CostItem.is_active.is_(True),
                            _folded(CostItem.description).ilike(
                                f"%{probe}%", escape="\\"
                            ),
                        )
                    )
                ).scalars().all()
        pool = [
            c for c in active_rows
            if (normalize_text(c.description or "") or "") == q
            and (_fold_unit_key(c.unit or "") or "") == uf
            and c.rate is not None
        ]
        same_claim = [c for c in pool if round(float(c.rate), 2) == round(float(rate), 2)]
        if same_claim:
            return {
                "promoted": False,
                "already_evidence": True,
                "cost_item_id": str(same_claim[0].id),
                "code": same_claim[0].code,
                "rate": str(same_claim[0].rate),
                "currency": same_claim[0].currency,
            }
        pool_rates = sorted({round(float(c.rate), 2) for c in pool})

        new_item = CostItem(
            code=code,
            description=description,
            descriptions={},
            unit=unit,
            rate=repr(float(rate)),
            currency=currency,
            source="operator_pricelist",
            classification={},
            components=[],
            tags=[],
            region=region,
            catalog_id=catalog_id,
            is_active=True,
            metadata_={
                **metadata,
                "canonical_work": signature_for_text(description, []),
                "hash_lane": hash_lane_signature(description, []),
            },
        )
        async with corpus_write_armed(self.session):
            if await tombstone_blocks_write(
                self.session,
                source="operator_pricelist",
                code=code,
                region=region,
                description=description,
                unit=unit,
                rate=Decimal(str(rate)),
                currency=currency,
            ) or await claim_tombstoned(
                self.session,
                source="operator_pricelist",
                description=description,
                unit=unit,
                rate=Decimal(str(rate)),
                currency=currency,
            ):
                raise DecisionPayloadError(
                    "this exact claim was operator-deleted before - its tombstone "
                    "blocks restating it; undelete the tombstone first"
                )
            self.session.add(new_item)
            await self.session.flush()
            await sync_sig_terms(self.session, [new_item.id])

        # Voter freshness: a minted claim must price the NEXT run, not the
        # next restart. The in-process index is the pool-break fallback -
        # seat the row there only when it is already seated, because
        # registering into an empty index would leave the fallback serving
        # a one-row corpus. Pool workers seat once from the disk pickle, so
        # the pool is dropped: the next proposal re-boots it through the
        # delta reconcile, which re-signs every row updated since the bake
        # (this one included) and re-bakes the disk. A rollback that kills
        # the claim leaves a one-line phantom voter in RAM until the next
        # seat - bounded, self-correcting, and never a reason to fail the
        # mint, so both lanes are best-effort.
        try:
            from app.modules.cost_match import v2_adapter, v2_pool

            if len(v2_adapter._index()):
                v2_adapter.register(
                    new_item.code,
                    description,
                    unit,
                    Decimal(str(rate)),
                    meta={
                        "unit": unit,
                        "text": description,
                        "item_id": str(new_item.id),
                        "currency": currency,
                        "source": "operator_pricelist",
                        "catalog_id": str(catalog_id) if catalog_id else None,
                    },
                )
            v2_pool.shutdown_pool()
        except Exception:  # noqa: BLE001 - freshness is best-effort
            logger.warning(
                "v2 voter seat failed for %s - row votes at next index seat",
                code,
                exc_info=True,
            )

        return {
            "promoted": True,
            "cost_item_id": str(new_item.id),
            "code": new_item.code,
            "rate": str(new_item.rate),
            "currency": new_item.currency,
            "pool_peers": {"count": len(pool), "rates": pool_rates[:12]},
            "matcher_note": "active + searchable now; seated into the live v2 index (pool re-seats on next proposal)",
        }

    async def _learn_ruling_price(
        self,
        run: MatchRun,
        result: MatchResult,
        decision: MatchDecision,
    ) -> str | None:
        """Write an operator's ruling into the corpus as durable evidence.

        The learn-on-ruling lane: when ``learn_ruling`` allows it, a ruling
        that carries a real rate (typed, overridden, or confirmed at a rate
        the corpus did not already hold) mints one ``operator_pricelist``
        row through :meth:`_mint_operator_price_claim` - deduped against the
        same-claim pool, tombstone-honouring, signed at mint. Deleting the
        bill can then never delete the ruling: the evidence is a corpus
        voter on the next index bake, not a sticky note on a position.

        Returns the minted row's code, or ``None`` when the claim already
        existed (dedupe), was tombstoned, or was not priceable - callers
        that count learned rows treat ``None`` as "nothing new minted".
        Failures never block the ruling itself.
        """
        try:
            from app.modules.accounts.scope import current_scope

            # Corpus write-fence (operator policy 2026-12-21): automatic
            # learn-on-ruling may only write when executed by the platform admin.
            _scope = current_scope()
            if _scope is None or _scope.is_platform_admin is not True:
                return None

            from app.modules.cost_match.bulgarian import is_boilerplate
            from app.modules.cost_match.vocab.units_bg import canonical_unit

            rate = decision.decided_rate
            if rate is None or Decimal(str(rate)) <= 0:
                return None
            description = (
                (result.factors or {}).get("effective_work_description")
                or result.source_description
                or ""
            ).strip()
            if len(description) < 3 or is_boilerplate(description):
                return None
            unit = canonical_unit(
                str(decision.decided_unit or result.source_unit or "")
            ) or str(decision.decided_unit or result.source_unit or "").strip()
            if not unit or unit.rstrip(".").lower() == "%":
                return None
            # The ruling is the ACCOUNT's evidence: mint into its own catalog.
            from app.modules.accounts.pricing import account_price_catalog_id

            _account_catalog = await account_price_catalog_id(
                self.session, currency=str(decision.decided_currency or "EUR")
            )
            outcome = await self._mint_claim_in_savepoint(
                code=f"OPR-L-{decision.id}",
                catalog_id=_account_catalog,
                description=description,
                unit=unit,
                rate=Decimal(str(rate)),
                currency=str(decision.decided_currency or "EUR"),
                region=str(run.region or "BG"),
                metadata={
                    "learned_from": "operator_ruling",
                    "origin_kind": "learned_ruling",
                    "origin_ref": str(decision.id),
                    "origin_note": "operator ruling learned to corpus",
                    "seed_file": "learned_ruling",
                    "source_record": {
                        "result_id": str(result.id),
                        "run_id": str(result.run_id),
                        "decision_id": str(decision.id),
                        "decision": decision.decision,
                        "decided_by": str(decision.decided_by) if decision.decided_by else None,
                        "line_text": description,
                        "line_unit": unit,
                    },
                },
            )
            if outcome.get("promoted"):
                logger.info(
                    "learned operator price %s (%s) from ruling %s",
                    outcome.get("code"), outcome.get("rate"), decision.id,
                )
                return str(outcome.get("code") or "") or None
            return None
        except DecisionPayloadError:
            # A tombstone or dead code vetoed the write - an operator-killed
            # claim stays dead; the ruling itself already stands.
            logger.info(
                "learn skipped for decision %s: claim is tombstoned", decision.id
            )
            return None
        except Exception:  # noqa: BLE001 - learning must never fail a ruling
            logger.warning(
                "learn-to-corpus failed for decision %s", decision.id, exc_info=True
            )
            return None

    async def _propagate_to_duplicates(
        self,
        run: MatchRun,
        result: MatchResult,
        decision: MatchDecision,
        decided_by: uuid.UUID | None,
        *,
        run_results: list[MatchResult] | None = None,
        learn_ruling: bool = True,
        learned_out: list[str] | None = None,
    ) -> int:
        """Carry one ruling to identical still-pending lines of the same run.

        A bill repeats rows - the same description and unit appearing forty
        times is forty copies of one question, and a person answering it once
        has answered it for all of them. The propagated ruling is recorded
        with the same adopted item/rate (or the same rejection) and marked in
        its note, so the audit trail says which line a human actually looked
        at and which ones inherited the answer. Each duplicate still gets its
        own decision row, its own pattern, and its own position sync - the
        propagation is a convenience, not a silent bypass of the decision
        flow.
        """
        key_desc = normalize_text(result.source_description)
        key_unit = result.source_unit or ""
        if not key_desc:
            return 0
        # Bulk callers already hold the run's results - re-listing per ruling
        # made Confirm-all quadratic on a large bill (every ruling hydrated
        # the whole run again). The list holds the session's own instances,
        # so states mutated by earlier rulings are seen as-is.
        rows = (
            run_results
            if run_results is not None
            else await self.result_repo.list_all_for_run(result.run_id)
        )
        siblings = [
            r
            for r in rows
            if r.id != result.id
            and r.decision_state == DECISION_PENDING
            and normalize_text(r.source_description) == key_desc
            and (r.source_unit or "") == key_unit
        ]
        for dup in siblings:
            dup_decision = MatchDecision(
                result_id=dup.id,
                run_id=dup.run_id,
                seq=await self._next_seq(dup.id),
                decision=decision.decision,
                tier_at_decision=dup.tier,
                confidence_at_decision=dup.confidence,
                decided_cost_item_id=decision.decided_cost_item_id,
                decided_code=decision.decided_code,
                decided_description=decision.decided_description,
                decided_unit=decision.decided_unit,
                decided_rate=decision.decided_rate,
                decided_currency=decision.decided_currency,
                decided_by=decided_by,
                note=f"propagated from line {result.line_no}",
            )
            await self.decision_repo.create(dup_decision)
            await self.session.flush()
            await self._record_pattern(run, dup, dup_decision)
            dup.decision_state = decision.decision
            await self.session.flush()
            await self._sync_position_from_decision(
                run, dup, dup_decision, learn_ruling=learn_ruling,
                learned_out=learned_out,
            )
        return len(siblings)

    # ── web-verify: AI-extracted market estimates ───────────────────────

    async def estimates_for_results(
        self, results: list[MatchResult]
    ) -> dict[str, WebEstimate]:
        """Signature -> stored estimate for a page of results.

        One query per page: estimates dedupe on signature, so lines sharing
        a description share one record regardless of which run produced it.
        """
        sigs = {
            estimate_signature(r.source_description, r.source_unit)
            for r in results
            if (r.source_description or "").strip()
        }
        if not sigs:
            return {}
        rows = (
            await self.session.execute(
                select(WebEstimate)
                .where(WebEstimate.signature.in_(sigs))
                .order_by(WebEstimate.created_at.desc())
            )
        ).scalars().all()
        by_sig: dict[str, WebEstimate] = {}
        for row in rows:
            by_sig.setdefault(row.signature, row)
        return by_sig

    async def run_web_verify(
        self,
        run: MatchRun,
        *,
        scope: str = "queue",
        on_progress: Any | None = None,
    ) -> dict[str, Any]:
        """Extract AI market estimates for a run's lines. Advisory only.

        Each unique line (normalized description + unit) costs one LLM call;
        duplicates reuse the stored record, and lines the base has already
        verified are counted as reused rather than re-fetched. ``scope="queue"``
        covers the review queue; ``"all"`` re-checks priced lines too - the
        same estimate doubles as a discrepancy flag against their current rate.

        Nothing here writes money to a position. The records land on
        ``oe_cost_match_web_estimate`` for the reviewer to rule on.
        """
        from app.config import get_settings

        settings = get_settings()
        provider = settings.web_verify_provider
        api_key = (
            settings.gemini_api_key or settings.web_verify_key
            if provider == "gemini"
            else settings.web_verify_key
        )
        if provider == "gemini":
            configured = bool(api_key and settings.web_verify_gemini_model)
        else:
            configured = bool(settings.web_verify_url and settings.web_verify_model)
        if not configured:
            raise WebVerifyError(
                "web-verify is not configured (OE_WEB_VERIFY_* for the chosen provider)"
            )

        results = await self.result_repo.list_all_for_run(run.id)
        if scope == "queue":
            results = [
                r
                for r in results
                if r.decision_state == DECISION_PENDING and r.tier in QUEUE_TIERS
            ]
        lines = [r for r in results if (r.source_description or "").strip()]

        # One signature = one extraction. Blank descriptions were filtered
        # above; everything else groups onto its signature.
        sig_to_result: dict[str, MatchResult] = {}
        for r in lines:
            sig_to_result.setdefault(
                estimate_signature(r.source_description, r.source_unit), r
            )
        unique_sigs = list(sig_to_result)
        existing = await self.estimates_for_results(lines)

        todo = [s for s in unique_sigs if s not in existing]
        totals: dict[str, Any] = {
            "run_id": str(run.id),
            "lines_seen": len(lines),
            "unique_lines": len(unique_sigs),
            "estimates_written": 0,
            "estimates_reused": len(unique_sigs) - len(todo),
            "failed": 0,
        }
        if not todo:
            if on_progress:
                on_progress(len(unique_sigs), len(unique_sigs))
            return totals

        import httpx

        # Sequential for the shared self-hosted kimi endpoint - parallel
        # calls just pile up in its queue. Gemini's API is fine with a few
        # in flight, so the concurrency follows the provider.
        semaphore = asyncio.Semaphore(8 if provider == "gemini" else 1)
        # One AsyncSession is not safe for concurrent writes; the wider
        # model-call semaphore must not widen the commit path too.
        db_lock = asyncio.Lock()
        # If a Gemini call falls back to the kimi endpoint, that shared
        # NVL72 queue still gets exactly one request at a time.
        kimi_gate = asyncio.Semaphore(1)
        done = 0
        if on_progress:
            on_progress(0, len(unique_sigs))

        async def _one(client: httpx.AsyncClient, sig: str) -> None:
            nonlocal done
            result = sig_to_result[sig]
            try:
                async with semaphore:
                    fields = await fetch_estimate(
                        result.source_description,
                        result.source_unit,
                        url=settings.web_verify_url,
                        api_key=api_key,
                        model=settings.web_verify_model,
                        client=client,
                        search_provider=settings.web_search_provider,
                        search_key=settings.web_search_key,
                        provider=provider,
                        gemini_model=settings.web_verify_gemini_model,
                        reserp_key=settings.reserp_api_key,
                        fallback_lock=kimi_gate,
                        openai_key=settings.web_verify_key,
                    )
                    estimate = WebEstimate(
                        signature=sig,
                        result_id=result.id,
                        run_id=run.id,
                        project_id=result.project_id,
                        description=result.source_description,
                        unit=result.source_unit,
                        model=(
                            settings.web_verify_gemini_model
                            if provider == "gemini"
                            else settings.web_verify_model
                        ),
                        status=WEB_ESTIMATE_SUGGESTED,
                        **fields,
                    )
                async with db_lock:
                    self.session.add(estimate)
                    # Commit per line: a several-hundred-line job runs for
                    # hours, and holding every estimate uncommitted until the
                    # end would lose all of them if the process dies mid-run.
                    await self.session.commit()
                    totals["estimates_written"] += 1
            except WebVerifyError as exc:
                totals["failed"] += 1
                logger.warning(
                    "web-verify failed for line %s (%s): %s",
                    result.line_no,
                    sig[:60],
                    exc,
                )
            except Exception:  # noqa: BLE001 - one bad line must not sink the job
                totals["failed"] += 1
                logger.exception("web-verify crashed on line %s", result.line_no)
            finally:
                done += 1
                if on_progress:
                    on_progress(len(unique_sigs) - len(todo) + done, len(unique_sigs))

        async with httpx.AsyncClient() as client:
            await asyncio.gather(*(_one(client, s) for s in todo))
        return totals

    async def update_run(self, run: MatchRun, data: MatchRunUpdate) -> MatchRun:
        """Patch a run's reviewer-editable metadata.

        Only the fields the caller actually sent are touched, so an omitted
        field is left alone. ``notes`` is nullable and can be cleared with an
        explicit null; the rest are NOT NULL and an explicit null is simply
        not applied rather than written and failing at flush.
        """
        fields = data.model_dump(exclude_unset=True)
        for name, value in fields.items():
            if value is None and name != "notes":
                continue
            setattr(run, name, value)
        await self.session.flush()
        return run

    # ── bulk confirmation ────────────────────────────────────────────────

    async def confirm_boq_positions(
        self,
        boq: Any,
        *,
        position_ids: list[uuid.UUID] | None,
        decided_by: uuid.UUID | None,
        learn_to_corpus: bool = False,
    ) -> dict[str, int]:
        """Bulk-confirm pending suggestions on a bill's positions.

        The grid's "confirm selected / confirm all" path. A rate the matcher
        wrote stays a suggestion until a person rules on it; every row here
        goes through :meth:`record_decision`, so bulk rulings land in the
        same append-only history with the same reviewer attribution as the
        one-by-one queue. A position may appear in several runs - it is
        confirmed once, against the newest run that scored it.

        ``position_ids=None`` targets every still-pending result on the
        bill's runs; a list scopes rulings to the selected rows. Rows that
        cannot take a ruling - already decided, no suggestion to confirm, no
        result at all - are counted as skipped, never invented.

        Bulk confirmation mints learned corpus rows ONLY when the caller
        passes ``learn_to_corpus=True`` - one click standing behind hundreds
        of suggestions must be a deliberate choice, so the default stays
        off. Opted-in rulings mint through :meth:`_mint_operator_price_claim`
        (deduped, tombstone-checked, signed); the learned layer otherwise
        grows from deliberate per-line rulings via :meth:`record_decision`
        (``learn_ruling=True``, its default).
        """
        from app.modules.projects.models import Project

        project = await self.session.get(Project, boq.project_id)
        runs = await self.run_repo.list_for_boq(boq.project_id, boq.id)
        wanted = set(position_ids) if position_ids is not None else None
        confirmed = skipped = 0
        learned: list[str] = []
        done_positions: set[uuid.UUID] = set()
        # Newest-run result per position for the learn sweep below. Runs
        # arrive newest-first (created_at DESC), so first-write wins and a
        # re-run's fresher read of the line outranks the stale one.
        newest_result_by_pos: dict[uuid.UUID, MatchResult] = {}

        for run in runs:
            if run.status != RUN_STATUS_MATCHED:
                continue
            try:
                meta = json.loads(run.notes or "")
            except (TypeError, ValueError):
                continue
            ids = meta.get("positions") if isinstance(meta, dict) else None
            if not ids:
                continue
            pos_by_line: dict[int, uuid.UUID] = {}
            for i, raw in enumerate(ids):
                try:
                    pos_by_line[i + 1] = uuid.UUID(raw)
                except (TypeError, ValueError):
                    continue
            results = await self.result_repo.list_all_for_run(run.id)
            result_by_pos = {
                pos_by_line[r.line_no]: r for r in results if r.line_no in pos_by_line
            }
            for _pid, _res in result_by_pos.items():
                newest_result_by_pos.setdefault(_pid, _res)
            # Batch what the ruling loop otherwise pays per line: seat every
            # submitted position into the identity map (each
            # ``_position_for_result`` ``session.get`` then hits memory) and
            # read the cohort's decision seqs in one GROUP BY (each ruling's
            # ``_next_seq`` then hits the cache - including the duplicate
            # propagation lane, which sequences on the same map).
            await self._prefetch_decision_seqs([r.id for r in results])
            if pos_by_line:
                from app.modules.boq.models import Position

                await self.session.execute(
                    select(Position).where(
                        Position.id.in_(list(pos_by_line.values()))
                    )
                )
            if wanted is None:
                targets = {
                    pid
                    for pid, r in result_by_pos.items()
                    if r.decision_state == DECISION_PENDING
                }
            else:
                targets = {pid for pid in wanted if pid in result_by_pos}
            for pos_id in sorted(targets, key=str):
                if pos_id in done_positions:
                    continue
                result = result_by_pos.get(pos_id)
                is_precedent = (
                    result is not None
                    and result.suggested_cost_item_id is None
                    and "operator_precedent" in (result.reason_codes or [])
                    and result.suggested_rate is not None
                )
                if (
                    result is None
                    or result.decision_state != DECISION_PENDING
                    or (
                        result.suggested_cost_item_id is None
                        and not is_precedent
                    )
                ):
                    skipped += 1
                    done_positions.add(pos_id)
                    continue
                # Capture the line's declared rate BEFORE the ruling writes
                # corpus_confirmed over it - the declared-vs-suggested
                # comparison below needs the operator's figure, not the
                # post-confirm stamp.
                position = await self._position_for_result(run, result)
                declared_rate = (
                    _parse_rate(position.unit_rate) if position is not None else None
                )
                # Bulk confirm ratifies the number the operator sees on the
                # line - it must never swap in a different one. A re-match
                # can leave a fresh pending suggestion on a line a person
                # already priced; confirming that result the plain way would
                # write ``suggested_rate`` over their figure. When the line
                # holds a positive declared (or unprovenanced) rate that
                # disagrees with the suggestion, the ruling is recorded as
                # ``manual`` at the line's own rate instead: the declared
                # price stands, the result leaves the queue, and the audit
                # trail says exactly what was ratified.
                decision_kind = DECISION_CONFIRMED
                decision_rate = None
                decision_currency = None
                precedent_adopted = False
                if is_precedent:
                    # A precedent offer is a rate with no corpus item - the
                    # honest ruling is manual: a person ratified a prior
                    # operator price. ``manual`` keeps the position inside
                    # ``_HUMAN_BASES`` so the next bill inherits it, and the
                    # precedent's own currency rides along so the BGN/EUR
                    # conversion in ``_sync_position_from_decision`` still
                    # applies when the source bill was priced in lev.
                    decision_kind = DECISION_MANUAL
                    if declared_rate is not None and declared_rate > 0:
                        decision_rate = declared_rate
                    else:
                        decision_rate = result.suggested_rate
                        precedent_adopted = True
                    decision_currency = (
                        result.suggested_currency
                        or (project.currency or "EUR")
                    )
                elif (
                    declared_rate is not None
                    and declared_rate > 0
                    and declared_rate != result.suggested_rate
                ):
                    decision_kind = DECISION_MANUAL
                    decision_rate = declared_rate
                try:
                    decided = await self.record_decision(
                        run,
                        result,
                        MatchDecisionCreate(
                            decision=decision_kind,
                            rate=decision_rate,
                            currency=(
                                decision_currency
                                if decision_currency is not None
                                else ((project.currency or "EUR") if decision_rate is not None else None)
                            ),
                            note=(
                                "bulk confirm: adopted operator precedent rate"
                                if precedent_adopted
                                else (
                                    "bulk confirm: ratified the line's declared rate"
                                    if decision_rate is not None
                                    else None
                                )
                            ),
                        ),
                        decided_by=decided_by,
                        run_results=results,
                        learn_ruling=learn_to_corpus,
                        learned_out=learned,
                    )
                except (
                    RunClosedError,
                    NoSuggestionToConfirmError,
                    DecisionPayloadError,
                    LookupError,
                ):
                    skipped += 1
                    done_positions.add(pos_id)
                    continue
                confirmed += 1
                done_positions.add(pos_id)
                # Bulk confirm holds the event loop between its awaits -
                # yield on a cadence so the rest of the app stays usable
                # while hundreds of rulings are being written.
                if confirmed % 8 == 0:
                    await asyncio.sleep(0)
                # Bulk ratification is housekeeping, never evidence by
                # default: a single click cannot stand behind hundreds of
                # machine suggestions, so minting learned rows here is gated
                # on the caller's explicit ``learn_to_corpus`` opt-in. When
                # set, each ratified/adopted rate mints through the same
                # sanitized writer (dedupe + tombstones) - the operator
                # deliberately declared those prices durable evidence.
        # Wanted ids with no result on any run count once as skipped.
        if wanted is not None:
            skipped += len(wanted - done_positions)

        # Positions still carrying an auto-written corpus flag that no
        # surviving run's pending result covers can never take a ruling:
        # the run that priced them is gone (project archival deletes the
        # run trees wholesale) or its ruling already landed. Left alone the
        # flag lies - the UI counts it as "awaiting confirmation" forever
        # while no operator action can settle it. Drop the dead flag (the
        # machine-written rate itself is untouched) and keep the old basis
        # in the line's cost_match metadata for the audit trail.
        from app.modules.boq.models import Position

        stmt = (
            select(Position)
            .where(Position.boq_id == boq.id)
            .where(Position.price_basis.in_(sorted(_AUTO_WRITTEN_BASES)))
        )
        if wanted is not None:
            stmt = stmt.where(Position.id.in_(wanted))
        orphaned = 0
        for position in (
            await self.session.execute(stmt)
        ).scalars().all():
            if position.id in done_positions:
                continue
            meta = dict(position.metadata_ or {})
            cm = dict(meta.get("cost_match") or {})
            cm["orphaned_basis"] = position.price_basis
            meta["cost_match"] = cm
            position.metadata_ = meta
            position.price_basis = None
            orphaned += 1
        if orphaned:
            await self.session.flush()
        skipped += orphaned

        # Opted-in learn sweep: ratified prices that never sat in the
        # pending queue mint durable evidence too. Typed rates, prices
        # adopted from a compared bill and imported-with-rate lines are
        # ``manual`` basis - they never hold a pending result, so without
        # this sweep a "confirm + learn" click taught the corpus nothing
        # about them and deleting the bill destroyed the only copy.
        if learn_to_corpus:
            await self._learn_ratified_prices(
                boq,
                project=project,
                runs=runs,
                newest_result_by_pos=newest_result_by_pos,
                wanted=wanted,
                learned=learned,
            )

        return {
            "confirmed": confirmed,
            "skipped": skipped,
            # Distinct corpus rows actually minted by this bulk ruling -
            # dedupe makes propagated duplicates share one claim.
            "learned": len({c for c in learned if c}),
            "orphaned": orphaned,
        }

    async def _learn_ratified_prices(
        self,
        boq: Any,
        *,
        project: Any,
        runs: list[MatchRun],
        newest_result_by_pos: dict[uuid.UUID, MatchResult],
        wanted: set[uuid.UUID] | None,
        learned: list[str],
    ) -> None:
        """Mint one ``OPR-L-P*`` claim per priced line a confirm ratified.

        The pending-results loop only reaches machine suggestions still
        awaiting a ruling. Lines a person priced directly - typed,
        adopted from a compared bill, imported with rates - are
        ``manual`` basis and never sit in that queue, so without this
        sweep their ratified prices died with the bill. Each mint goes
        through the shared writer (same-claim dedupe + tombstones); the
        deterministic ``-v{version}`` code keeps re-confirms idempotent
        while letting a changed rate mint fresh evidence.
        ``metadata.cost_match.learned`` records the claim fingerprint so
        the grid stops offering what is already evidence - and so an
        edit that moves rate, unit or text re-opens the line for
        learning.
        """
        from app.modules.accounts.scope import current_scope

        # Corpus write-fence (operator policy 2026-12-21): bulk confirm
        # must not write to oe_costs_item for non-platform callers.
        _scope = current_scope()
        if _scope is None or _scope.is_platform_admin is not True:
            return
        from app.modules.boq.models import Position
        from app.modules.cost_match.bulgarian import is_boilerplate
        from app.modules.cost_match.vocab.units_bg import canonical_unit

        region = next((r.region for r in runs if r.region), "BG") or "BG"
        currency = (
            (project.currency or "EUR").strip().upper() if project else "EUR"
        )
        positions = list(
            (
                await self.session.execute(
                    select(Position).where(Position.boq_id == boq.id)
                )
            ).scalars().all()
        )
        touched = 0
        for position in positions:
            if wanted is not None and position.id not in wanted:
                continue
            try:
                rate = Decimal(str(position.unit_rate))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if rate <= 0:
                continue
            result = newest_result_by_pos.get(position.id)
            description = (
                (
                    (result.factors or {}).get("effective_work_description")
                    if result is not None
                    else None
                )
                or (result.source_description if result is not None else None)
                or position.description
                or ""
            ).strip()
            if len(description) < 3 or is_boilerplate(description):
                continue
            unit = canonical_unit(str(position.unit or "")) or str(
                position.unit or ""
            ).strip()
            if not unit or unit.rstrip(".").lower() == "%":
                continue
            # Fingerprint of the learned claim against the line's current
            # state. A marker match means this exact rate/unit/text is
            # already evidence; any drift re-opens the line.
            fingerprint = {
                "rate": str(rate),
                "unit": str(position.unit or ""),
                "desc": str(position.description or ""),
            }
            meta = dict(position.metadata_ or {})
            cm = dict(meta.get("cost_match") or {})
            last = cm.get("learned") if isinstance(cm.get("learned"), dict) else None
            if last is not None and all(
                str(last.get(k) or "") == v for k, v in fingerprint.items()
            ):
                continue
            code = f"OPR-L-P{position.id}-v{int(position.version or 0)}"
            try:
                # Bulk-confirm learning is the account's evidence too.
                from app.modules.accounts.pricing import account_price_catalog_id

                _account_catalog = await account_price_catalog_id(self.session)
                outcome = await self._mint_claim_in_savepoint(
                    code=code,
                    catalog_id=_account_catalog,
                    description=description,
                    unit=unit,
                    rate=rate,
                    currency=currency,
                    region=region,
                    metadata={
                        "learned_from": "operator_confirm",
                        "origin_kind": "learned_ruling",
                        "origin_ref": str(position.id),
                        "origin_note": "bulk confirm learned to corpus",
                        "seed_file": "learned_ruling",
                        "source_record": {
                            "position_id": str(position.id),
                            "boq_id": str(boq.id),
                            "result_id": str(result.id) if result else None,
                            "line_text": description,
                            "line_unit": unit,
                        },
                    },
                )
            except DecisionPayloadError:
                # A tombstone or operator-killed claim stays dead; the
                # marker is intentionally left unset so the row keeps
                # showing as unlearned rather than silently settled.
                continue
            except Exception:  # noqa: BLE001 - one bad line never aborts a sweep
                logger.warning(
                    "learn sweep mint failed for position %s",
                    position.id,
                    exc_info=True,
                )
                continue
            if outcome.get("promoted") or outcome.get("already_promoted") or outcome.get(
                "already_evidence"
            ):
                cm["learned"] = {
                    **fingerprint,
                    "code": str(outcome.get("code") or code),
                }
                meta["cost_match"] = cm
                position.metadata_ = meta
                if outcome.get("promoted"):
                    learned.append(str(outcome.get("code") or code))
                touched += 1
                if touched % 8 == 0:
                    await asyncio.sleep(0)
        if touched:
            await self.session.flush()

    # ── validation ──────────────────────────────────────────────────────

    def result_payload(self, result: MatchResult) -> dict[str, Any]:
        """Plain-dict view of one result for the rule engine.

        Money, quantities and confidence go across as decimal strings so no
        rule ever sees a float, and the ruling in force is flattened onto the
        payload because that is what every result-scope rule is actually
        about.
        """
        payload: dict[str, Any] = {
            "id": str(result.id),
            "run_id": str(result.run_id),
            "line_no": result.line_no,
            "source_ref": result.source_ref,
            "source_description": result.source_description,
            "source_unit": result.source_unit,
            "source_quantity": None if result.source_quantity is None else format(result.source_quantity, "f"),
            "tier": result.tier,
            "confidence": format(result.confidence, "f"),
            "tie": result.tie,
            "hint_code": result.hint_code,
            "suggested_cost_item_id": (str(result.suggested_cost_item_id) if result.suggested_cost_item_id else None),
            "suggested_code": result.suggested_code,
            "suggested_unit": result.suggested_unit,
            "suggested_rate": None if result.suggested_rate is None else format(result.suggested_rate, "f"),
            "suggested_currency": result.suggested_currency,
            "decision_state": result.decision_state,
            "alternative_count": len(result.alternatives or []),
        }
        decision = result.current_decision
        if decision is not None:
            payload.update(
                {
                    "decision_seq": decision.seq,
                    "decided_by": str(decision.decided_by) if decision.decided_by else None,
                    "decided_cost_item_id": (
                        str(decision.decided_cost_item_id) if decision.decided_cost_item_id else None
                    ),
                    "decided_code": decision.decided_code,
                    "decided_description": decision.decided_description,
                    "decided_unit": decision.decided_unit,
                    "decided_rate": None if decision.decided_rate is None else format(decision.decided_rate, "f"),
                    "decided_currency": decision.decided_currency,
                    "confidence_at_decision": format(decision.confidence_at_decision, "f"),
                    "note": decision.note,
                }
            )
        return payload

    async def validate_result(
        self,
        result: MatchResult,
        *,
        locale: str = "",
    ) -> CostMatchValidationReport:
        """Run the result-scope ``cost_match`` rules over one line."""
        return await evaluate_result(
            {"result": self.result_payload(result)},
            project_id=str(result.project_id),
            locale=locale,
        )

    async def validate_run(
        self,
        run: MatchRun,
        *,
        locale: str = "",
    ) -> CostMatchValidationReport:
        """Run both scopes over a whole run and merge the reports.

        The run-scope rules see what no single line can (currency spread,
        the same scope priced two ways, how much queue is left); the
        result-scope rules are applied to every line and folded in, because a
        bill is only as sound as its worst line.
        """
        results = await self.result_repo.list_all_for_run(run.id)
        payloads = [self.result_payload(r) for r in results]
        reports = [
            await evaluate_run(
                {
                    "run": {
                        "id": str(run.id),
                        "name": run.name,
                        "status": run.status,
                        "item_count": run.item_count,
                        "cost_source": run.cost_source,
                        "region": run.region,
                    },
                    "results": payloads,
                },
                project_id=str(run.project_id),
                locale=locale,
            )
        ]
        for payload in payloads:
            reports.append(
                await evaluate_result(
                    {"result": payload},
                    project_id=str(run.project_id),
                    locale=locale,
                )
            )
        return merge_reports(reports, target_type="cost_match_run", target_id=str(run.id))


# ── module-level count helpers ──────────────────────────────────────────────


def _parse_rate(raw: str | None) -> Decimal | None:
    """Parse a cost base's Decimal-as-string rate, or ``None`` if unusable.

    ``None`` rather than zero on failure: a missing rate and a rate of zero
    are different findings and the ``cost_match.rate_present`` rule reports
    them differently.
    """
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _lone_carrier_row(resources: Any, old_rate: Decimal | None) -> dict | None:
    """Return the lone price-carrier resource row, or ``None``.

    The price pickers park an applied price as a single quantity-1 row
    whose subtotal equals the position's unit_rate. That row IS the price,
    not a cost component: a write that changes ``unit_rate`` but leaves the
    row behind lets the next resource-triggered edit re-derive
    ``unit_rate = Σ resources`` and resurrect the superseded number (the
    accumulating/zombie price bug). A multi-row list is a genuine
    decomposition, and a lone row that does not sum to the outgoing rate
    is a real first component - neither is a carrier.
    """
    if old_rate is None or not isinstance(resources, list) or len(resources) != 1:
        return None
    row = resources[0]
    if not isinstance(row, dict):
        return None
    qty = _parse_rate(row.get("quantity"))
    if qty != Decimal(1):
        return None
    subtotal = _parse_rate(row.get("total"))
    if subtotal is None:
        row_rate = _parse_rate(row.get("unit_rate"))
        subtotal = qty * row_rate if row_rate is not None else None
    if subtotal is None or abs(subtotal - old_rate) > Decimal("0.01"):
        return None
    return row


def _carrier_replacement(
    row: dict,
    *,
    rate: Decimal,
    code: str | None,
    description: str | None,
    unit: str | None,
    currency: str | None,
) -> dict:
    """A fresh carrier row for the applied rate, same shape the pickers write."""
    carrier = {
        "name": description or "",
        "code": code or "",
        "type": row.get("type") or "material",
        "unit": unit or row.get("unit") or "",
        "quantity": 1,
        "unit_rate": format(rate, "f"),
        "total": format(rate, "f"),
    }
    if currency:
        carrier["currency"] = currency
    return carrier


def _hint_code(hint: str | None, description: str, candidates: list[Candidate]) -> str:
    """Recover the matcher's hint code from the fact that it produced a hint.

    The matcher renders hints into the reader's language, and a rendered
    sentence is the one thing that must not be persisted. The three cases it
    hints about are distinguishable from the inputs, so the code is derived
    from those and the sentence is re-rendered per reader on the way out.

    The empty-query test asks the matcher's own question, not whether the text
    looks blank. A line of nothing but stop words is not blank and does still
    retrieve rows, but it carries no term to score on, so the matcher treats it
    as empty. Testing ``strip()`` here would label it a poor match and send the
    reviewer looking for a better candidate that cannot exist.
    """
    if not hint:
        return ""
    if not canonical_tokens(description or ""):
        return "empty_query"
    if not candidates:
        return "no_candidates"
    return "no_good_match"


def _counts_from_rows(rows: list[MatchResult]) -> MatchRunCounts:
    """Aggregate freshly scored rows without a round trip to the database."""
    buckets: dict[tuple[str, str], int] = {}
    for row in rows:
        key = (row.tier, row.decision_state)
        buckets[key] = buckets.get(key, 0) + 1
    return _counts_from_groups(buckets)


def _counts_from_groups(buckets: dict[tuple[str, str], int]) -> MatchRunCounts:
    """Fold a ``(tier, decision_state) -> count`` grouping into the response.

    Every figure the UI shows is derived here from the rows themselves, which
    is why no count is stored on the run: a counter and its rows drift, and a
    queue badge that disagrees with the queue destroys trust in the feature.
    """
    counts = MatchRunCounts()
    tier_field = {
        TIER_EXACT: "exact",
        TIER_HIGH_CONFIDENCE: "high_confidence",
        TIER_NEEDS_REVIEW: "needs_review",
        TIER_UNMATCHED: "unmatched",
    }
    state_field = {
        DECISION_PENDING: "pending",
        DECISION_CONFIRMED: "confirmed",
        DECISION_OVERRIDDEN: "overridden",
        DECISION_REJECTED: "rejected",
        DECISION_MANUAL: "manual",
    }
    for (tier, state), count in buckets.items():
        counts.total += count
        if tier in tier_field:
            setattr(counts, tier_field[tier], getattr(counts, tier_field[tier]) + count)
        if state in state_field:
            setattr(counts, state_field[state], getattr(counts, state_field[state]) + count)
        if tier in QUEUE_TIERS and state == DECISION_PENDING:
            counts.queue_length += count
    return counts
