# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Cost-match Pydantic schemas - request / response models.

Money and quantities are ``Decimal`` in memory and serialise as strings, per
the platform's "Decimal as string" contract: a unit rate that crosses the wire
as a JSON number loses precision in every JavaScript client that reads it.

Confidence is also serialised as a string for the same reason. It is a
four-decimal ``Decimal`` in the database and a float in the pure matcher, and
letting it drift between the two representations is how a "0.75" boundary
becomes 0.7499999999999999 in a client-side comparison.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.modules.cost_match.models import (
    DECISION_KINDS,
    RUN_STATUSES,
)

# Patterns built from the model vocabulary so the API and the database can
# never drift apart on what a decision or a run is called.
DECISION_KIND_PATTERN = "|".join(DECISION_KINDS)
RUN_STATUS_PATTERN = "|".join(RUN_STATUSES)

# A pasted bill is reviewed by a person, one line at a time. Beyond this the
# submission stops being a review queue and becomes a data migration, which
# wants a different (asynchronous) shape than a request/response endpoint.
MAX_BATCH_LINES = 500


def _decimal_to_str(value: Decimal | None) -> str | None:
    """Serialise a Decimal without float coercion (``None`` stays ``None``)."""
    if value is None:
        return None
    return format(Decimal(value), "f")


# ── Submitting a batch ──────────────────────────────────────────────────────


class MatchLineInput(BaseModel):
    """One free-text line from the foreign bill.

    ``description`` is deliberately allowed to be blank. A pasted bill really
    does contain empty and header-only rows, and dropping them at the schema
    boundary would hide them from the reviewer and from the
    ``cost_match.source_description_present`` rule that exists to report them.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    description: str = Field(default="", max_length=4000)
    unit: str = Field(default="", max_length=40)
    quantity: Decimal | None = Field(default=None, ge=0)
    # The subcontractor's own item code, if their bill carried one. Used to
    # widen retrieval (a code hit is pulled into the candidate pool) but never
    # to decide a tier on its own - a code that matches with a description
    # that does not is exactly the case a reviewer must see.
    source_ref: str = Field(default="", max_length=100)


class MatchRunCreate(BaseModel):
    """Submit a batch of descriptions for matching against one cost base.

    The base is pinned by ``cost_source`` plus optionally ``region`` and
    ``catalog_id``. There is no server-side "currently active base" to inherit
    from - the platform tracks that client side - so the caller states which
    base the bill is being priced against and the run remembers it.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    project_id: UUID
    name: str = Field(default="", max_length=255)
    source_label: str = Field(default="", max_length=255)
    source_locale: str = Field(default="en", max_length=12)
    cost_source: str = Field(default="cwicr", min_length=1, max_length=50)
    region: str | None = Field(default=None, max_length=50)
    catalog_id: UUID | None = None
    candidate_limit: int = Field(default=40, ge=5, le=200)
    notes: str | None = None
    tenant_id: UUID | None = None
    lines: list[MatchLineInput] = Field(..., min_length=1, max_length=MAX_BATCH_LINES)


class BoqMatchRunCreate(BaseModel):
    """Match every priced-eligible position of one BOQ against a cost base.

    The one-click path: an uploaded bill is matched in 500-line runs and each
    suggestion is written back onto its position with the evidence tier as the
    price basis, so the estimate is populated immediately while the review
    queue still holds every ruling for a person.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    source_locale: str = Field(default="bg", max_length=12)
    cost_source: str = Field(default="all", min_length=1, max_length=50)
    # Ordered base cascade: when set, each entry is matched in turn and a
    # stage only receives the positions the earlier stages left unpriced.
    # Overrides ``cost_source``; a single base still runs as one stage.
    bases: list[str] | None = Field(default=None, max_length=8)
    region: str | None = Field(default=None, max_length=50)
    catalog_id: UUID | None = None
    candidate_limit: int = Field(default=200, ge=5, le=200)
    # Scope guardrail: when true only lines with no rate run - a re-match
    # fills gaps instead of re-evaluating (and possibly retracting) prices
    # an earlier run or a person already wrote.
    unpriced_only: bool = False
    # Company pin: a key from ``GET /cost-match/bidders/``. Only that
    # company's own tender offers may price a line; a line it never priced
    # stays unpriced - there is no fallback to the market.
    bidder: str | None = Field(default=None, max_length=300)


class MatchRunUpdate(BaseModel):
    """Patch the reviewer-editable metadata of a run.

    The pinned base, the line count and every scored figure are not patchable:
    they are what the run *is*. Re-pointing a finished review at a different
    cost base would invalidate every snapshot already taken.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str | None = Field(default=None, max_length=255)
    source_label: str | None = Field(default=None, max_length=255)
    status: str | None = Field(default=None, pattern=rf"^({RUN_STATUS_PATTERN})$")
    notes: str | None = None


# ── Reading results ─────────────────────────────────────────────────────────


class MatchCandidate(BaseModel):
    """A runner-up cost item kept on the result so an override is a pick.

    Mirrors the snapshot shape of the winning suggestion, so the reviewer
    compares like with like and the override endpoint can be handed an id
    straight out of this list.
    """

    # Corpus ids are ``mpg-<sha256>`` hashes since the set-identity migration
    # (legacy rows carry UUIDs) - opaque ids, not UUID-only.
    cost_item_id: str | UUID | None = None
    code: str = ""
    description: str = ""
    unit: str = ""
    rate: Decimal | None = None
    currency: str = ""
    confidence: Decimal = Decimal("0")
    band: str = ""
    reason_codes: list[str] = Field(default_factory=list)
    # Canonical tokens that bridged line and candidate - the evidence the
    # reviewer validates with each ruling.
    matched_tokens: list[str] = Field(default_factory=list)
    # Line tokens this candidate never answered.
    unmatched_tokens: list[str] = Field(default_factory=list)
    # True when this row contributed its rate to a pooled median.
    in_pool: bool = False
    canonical_work: dict[str, Any] | None = None
    evidence_description: str = ''
    work_context: list[str] = Field(default_factory=list)
    quotation_rate: Decimal | None = None
    quotation_currency: str = ''
    semantic_links: list[dict[str, str]] = Field(default_factory=list)

    @field_serializer("rate", "confidence", "quotation_rate")
    def _ser_decimal(self, value: Decimal | None) -> str | None:
        return _decimal_to_str(value)


class MatchDecisionResponse(BaseModel):
    """One ruling from the append-only history of a result."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    result_id: UUID
    run_id: UUID
    seq: int
    decision: str
    tier_at_decision: str
    confidence_at_decision: Decimal
    decided_cost_item_id: str | UUID | None = None  # mpg-<sha256> or legacy UUID
    decided_code: str
    decided_description: str
    decided_unit: str
    decided_rate: Decimal | None = None
    decided_currency: str
    decided_by: UUID | None = None
    note: str | None = None
    created_at: datetime

    @field_serializer("confidence_at_decision", "decided_rate")
    def _ser_decimal(self, value: Decimal | None) -> str | None:
        return _decimal_to_str(value)


class WebEstimateResponse(BaseModel):
    """One AI-extracted market estimate, attached to the line it answered.

    Advisory by construction: ``price_median`` becomes money on the bill only
    through a ``manual`` ruling a person records. ``source`` is always
    ``ai_estimate`` - generated, not observed - and the UI should say so.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    signature: str
    result_id: UUID | None = None
    description: str
    unit: str
    eligible: bool
    family_words: list[str] = Field(default_factory=list)
    price_min: Decimal | None = None
    price_max: Decimal | None = None
    price_median: Decimal | None = None
    currency: str = "EUR"
    breakdown: list[dict[str, Any]] = Field(default_factory=list)
    variants: list[dict[str, Any]] = Field(default_factory=list)
    ai_confidence: str = ""
    reason: str = ""
    model: str = ""
    status: str = ""
    sources: list[dict[str, Any]] = Field(default_factory=list)
    source: str = "ai_estimate"
    created_at: datetime

    @field_serializer("price_min", "price_max", "price_median")
    def _ser_decimal(self, value: Decimal | None) -> str | None:
        return _decimal_to_str(value)


class MatchResultResponse(BaseModel):
    """One source line with its suggestion, its evidence and its rulings."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    project_id: UUID
    line_no: int
    # Which bill line this result was raised for, when the run carried one.
    # The queue row is readable without it, but a reviewer cannot find the
    # line in the grid from a bare ``line_no`` across a chunked 500-run.
    position_id: UUID | None = None
    position_ordinal: str | None = None
    source_ref: str
    source_description: str
    source_unit: str
    source_quantity: Decimal | None = None
    tier: str
    confidence: Decimal
    tie: bool
    hint_code: str
    reason_codes: list[str] = Field(default_factory=list)
    factors: dict[str, Any] = Field(default_factory=dict)
    alternatives: list[MatchCandidate] = Field(default_factory=list)
    suggested_cost_item_id: str | UUID | None = None  # mpg-<sha256> or legacy UUID
    suggested_code: str
    suggested_description: str
    suggested_unit: str
    suggested_rate: Decimal | None = None
    suggested_currency: str
    decision_state: str
    decisions: list[MatchDecisionResponse] = Field(default_factory=list)
    # The AI web-verify record for this line's signature, when a verify job
    # has produced one. Never a price that was applied - a lead to rule on.
    web_estimate: WebEstimateResponse | None = None
    # Rendered from ``reason_codes`` in the caller's locale. Not stored:
    # persisting the sentence would freeze one language into the database.
    explanation: str = ""
    hint: str | None = None
    created_at: datetime
    updated_at: datetime

    @field_serializer("confidence", "source_quantity", "suggested_rate")
    def _ser_decimal(self, value: Decimal | None) -> str | None:
        return _decimal_to_str(value)


class MatchRunCounts(BaseModel):
    """Aggregated state of one run, computed from its results in SQL.

    Never stored. A persisted counter and the rows it summarises drift the
    first time anything writes outside the service, and a review screen that
    says "3 pending" over an empty queue destroys trust in the whole feature.
    """

    total: int = 0
    exact: int = 0
    high_confidence: int = 0
    needs_review: int = 0
    unmatched: int = 0
    pending: int = 0
    confirmed: int = 0
    overridden: int = 0
    rejected: int = 0
    manual: int = 0
    # Pending results in the tiers that require a person before anything can
    # be priced. This is the length of the review queue.
    queue_length: int = 0


class BoqMatchRunResponse(BaseModel):
    """What a BOQ match produced: the runs, the tier split and the write-back."""

    boq_id: UUID
    run_ids: list[UUID]
    lines: int
    counts: MatchRunCounts
    positions_priced: int
    positions_unpriced: int


class BidderOption(BaseModel):
    """One company a match can be pinned to, with the offers it has on record."""

    key: str
    name: str
    rows: int


class BoqConfirmRequest(BaseModel):
    """Bulk confirmation of the machine's suggestions on a bill.

    ``position_ids=None`` confirms every still-pending result across the
    bill's runs; a list scopes the rulings to the selected rows.
    ``learn_to_corpus`` opts the whole ruling set into corpus learning:
    each ratified/adopted rate mints an ``operator_pricelist`` row through
    the sanitized writer (deduped, tombstone-checked, signed). Default off -
    one click may not silently manufacture corpus authority.
    """

    position_ids: list[UUID] | None = None
    learn_to_corpus: bool = False


class BoqConfirmResponse(BaseModel):
    """What a bulk confirm applied: rulings written, rows learned if opted in.

    ``learned`` counts distinct ``operator_pricelist`` rows actually minted
    by the ruling set - ``0`` unless the caller passed
    ``learn_to_corpus=true``; dedupe makes repeated identical claims share
    one row.

    ``orphaned`` counts lines still carrying an auto ``corpus_*`` flag that
    no surviving run's pending result covers - the match run that priced
    them was deleted (archival drops run trees) or already ruled. Their
    flags were cleared; the machine-written rate is untouched.
    """

    boq_id: UUID
    confirmed: int = 0
    skipped: int = 0
    learned: int = 0
    orphaned: int = 0


class BoqMatchJobResponse(BaseModel):
    """Handle for a whole-BOQ match running outside the request round trip.

    ``POST /boq/{id}/run`` blocks for the whole bill - minutes on a large one,
    past every proxy timeout on the way.  ``/run-async`` returns this handle
    immediately and the caller polls ``GET /boq/{id}/run-jobs/{job_id}`` until
    ``status`` leaves ``running``; ``result`` then carries the same payload the
    sync endpoint would have returned.
    """

    job_id: UUID
    boq_id: UUID
    status: str  # "running" | "done" | "failed"
    started_at: datetime
    finished_at: datetime | None = None
    # Per-line progress while running: positions scored so far and the
    # total the job will touch.  None until the first line lands.
    lines_done: int | None = None
    lines_total: int | None = None
    result: BoqMatchRunResponse | None = None
    error: str | None = None


class BoqConfirmJobResponse(BaseModel):
    """Handle for a bulk confirm running outside the request round trip.

    ``POST /boq/{id}/confirm`` writes a ruling plus a learned corpus row for
    every pending suggestion - hundreds of sequential writes on a large bill,
    minutes of server work that outlive every client timeout.  ``/confirm-async``
    returns this handle immediately and the caller polls
    ``GET /boq/{id}/confirm-jobs/{job_id}`` until ``status`` leaves ``running``;
    ``result`` then carries the same payload the sync endpoint would have
    returned.  No per-line progress fields: a ruling is one write, the counts
    are the report.
    """

    job_id: UUID
    boq_id: UUID
    status: str  # "running" | "done" | "failed"
    started_at: datetime
    finished_at: datetime | None = None
    result: BoqConfirmResponse | None = None
    error: str | None = None


class MatchRunResponse(BaseModel):
    """A run header with its aggregated counts."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID
    name: str
    source_label: str
    source_locale: str
    cost_source: str
    region: str | None = None
    catalog_id: UUID | None = None
    status: str
    item_count: int
    candidate_limit: int
    created_by: UUID | None = None
    tenant_id: UUID | None = None
    notes: str | None = None
    counts: MatchRunCounts = Field(default_factory=MatchRunCounts)
    created_at: datetime
    updated_at: datetime


class MatchResultPage(BaseModel):
    """One page of results plus the totals the pager needs."""

    run_id: UUID
    total: int
    offset: int
    limit: int
    items: list[MatchResultResponse] = Field(default_factory=list)


# ── Deciding ────────────────────────────────────────────────────────────────


class SemanticChoice(BaseModel):
    link_id: str = Field(..., pattern=r'^[a-f0-9]{24}$')
    verdict: Literal['same', 'different']
    cost_item_id: str | UUID | None = None  # mpg-<sha256> or legacy UUID


class MatchDecisionCreate(BaseModel):
    """A person's ruling on one result.

    ``confirmed`` accepts the suggestion as it stands and needs no item id.
    ``overridden`` requires ``cost_item_id`` - that is what makes it an
    override rather than a confirmation. ``rejected`` records that nothing in
    this base fits, which is a real and useful answer: it takes the line out
    of the queue without inventing a rate for it. ``manual`` is the same
    human pass with a number the reviewer supplies themselves - ``rate``
    (and optionally ``currency``) instead of a corpus item.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    decision: str = Field(..., pattern=rf"^({DECISION_KIND_PATTERN})$")
    cost_item_id: str | UUID | None = None  # mpg-<sha256> or legacy UUID
    note: str | None = Field(default=None, max_length=2000)
    semantic_choices: list[SemanticChoice] = Field(default_factory=list, max_length=18)
    # Only meaningful on ``manual``; the service rejects the combination on
    # any other kind rather than silently ignoring a number a person sent.
    rate: Decimal | None = None
    currency: str | None = Field(default=None, max_length=10)


# ── Web-verify job ──────────────────────────────────────────────────────────


class WebVerifyRequest(BaseModel):
    """What a verify-with-AI job covers.

    ``queue`` (default): every still-pending review-queue line of the run.
    ``all``: every line of the run, including priced ones - the same check
    doubles as a discrepancy pass over already-priced rows.
    """

    scope: str = Field(default="queue", pattern="^(queue|all)$")


class WebVerifyResult(BaseModel):
    """What a finished verify job produced."""

    run_id: UUID
    lines_seen: int = 0
    unique_lines: int = 0
    estimates_written: int = 0
    estimates_reused: int = 0
    failed: int = 0


class WebVerifyJobResponse(BaseModel):
    """Handle for a verify job running outside the request round trip.

    Same shape as :class:`BoqMatchJobResponse` - the caller polls until
    ``status`` leaves ``running``; ``result`` then carries the totals.
    """

    job_id: UUID
    run_id: UUID
    status: str  # "running" | "done" | "failed"
    started_at: datetime
    finished_at: datetime | None = None
    lines_done: int | None = None
    lines_total: int | None = None
    result: WebVerifyResult | None = None
    error: str | None = None


# ── Validation report ───────────────────────────────────────────────────────


class CostMatchFinding(BaseModel):
    """One failing rule, ready for the traffic-light review panel."""

    rule_id: str
    severity: str
    category: str
    message: str
    key: str
    element_ref: str | None = None
    suggestion: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)


class CostMatchValidationReport(BaseModel):
    """The ``cost_match`` rule set collapsed into the module's response shape."""

    target_type: str
    target_id: Any = None
    status: str
    error_count: int = 0
    warning_count: int = 0
    info_count: int = 0
    passed_count: int = 0
    findings: list[CostMatchFinding] = Field(default_factory=list)
    unsupported_rule_sets: list[str] = Field(default_factory=list)


# ── The bill-level review hub ────────────────────────────────────────────────


class BillSummary(BaseModel):
    """One bill seen as a single review card.

    A BOQ match fans out into one run per cost base per chunk, so the raw
    run list can show a dozen cards for what is really one bill. This groups
    those runs back into the thing the reviewer actually works on: the bill
    and how many of its positions still have no price a person can stand
    behind.
    """

    boq_id: UUID
    name: str
    run_ids: list[UUID] = Field(default_factory=list)
    positions_total: int = 0
    # Positions whose cell is still empty across every base tried - the card's
    # queue. A priced line (corpus write or human rate) never appears.
    unpriced: int = 0
    # Pending review rows across every run on this bill, live-filtered like
    # the run queue (a priced line's results don't count). Two same-named
    # bills read differently here - it is the card's disambiguating number.
    pending_results: int = 0


class BillQueueItem(BaseModel):
    """One unpriced position and the result a person should rule on.

    The position may appear in several runs (one per base). ``result`` is
    the single most useful one - the open ruling with the strongest offer -
    so the card shows one row per line, not one row per base per line.
    """

    position_id: UUID
    source_ref: str = ""
    description: str = ""
    unit: str = ""
    quantity: Decimal | None = None
    unit_rate: str = "0"
    price_basis: str | None = None
    result: MatchResultResponse | None = None
    # Every run that scored this line, for provenance: base → tier/state.
    coverage: list[dict[str, str]] = Field(default_factory=list)
    # A duplicate-group sibling the reviewer already priced - surfaced as
    # the first thing to look at, since their own ruling is the strongest
    # evidence the system has.
    sibling: dict[str, str] | None = None

    @field_serializer("quantity")
    def _ser_decimal(self, value: Decimal | None) -> str | None:
        return _decimal_to_str(value)


class BillQueueResponse(BaseModel):
    """The unified queue for one bill: all unpriced positions, bases merged."""

    boq_id: UUID
    name: str = ""
    total: int = 0
    offset: int = 0
    limit: int = 0
    items: list[BillQueueItem] = Field(default_factory=list)


class DuplicateGroupMember(BaseModel):
    """One line inside a repeat cluster, with its current pricing state."""

    position_id: UUID
    source_ref: str = ""
    description: str = ""
    unit: str = ""
    quantity: Decimal | None = None
    unit_rate: str = "0"
    price_basis: str | None = None
    priced: bool = False

    @field_serializer("quantity")
    def _ser_decimal(self, value: Decimal | None) -> str | None:
        return _decimal_to_str(value)


class DuplicateGroup(BaseModel):
    """A cluster of lines that repeat or nearly repeat on one bill.

    ``identical`` - same normalized description + folded unit; one ruling
    legitimately answers every member. ``similar`` - same canonical
    signature (object, operations, specs) with different wording; probably
    the same item, a person confirms. ``variant`` - same object and
    operations but differing specs or vocabulary; the template family -
    legitimately separate prices, grouped so the reviewer can still select
    several at once.
    """

    kind: Literal["identical", "similar", "variant"]
    members: list[DuplicateGroupMember] = Field(default_factory=list)


# ── Criteria search & review telemetry ───────────────────────────────────────


class CriteriaLinkInput(BaseModel):
    """One semantic link the reviewer confirmed, as displayed.

    The ``—`` placeholders decide the constraint direction: both sides
    declared unions the two values, a query-side ``—`` adopts the
    candidate's value, and a candidate-side ``—`` means "silence is
    acceptable" - no constraint is raised for that role at all.
    """

    role: str
    query: str = ""
    candidate: str = ""


class CriteriaSearchRequest(BaseModel):
    """Re-search the corpus constrained to the role pairs the reviewer marked.

    ``links`` carries the confirmed pairs with their displayed values so a
    one-sided ``—`` can never harden into an equality requirement.
    ``roles`` is the legacy form (role names only, candidate value standing
    in when the line is silent) kept for tests and scripts. ``terms`` adds
    free tokens the reviewer clicked - every term must appear in the
    candidate's ``search_text``/description, on top of any role constraint.
    """

    roles: list[str] = Field(default_factory=list, max_length=10)
    links: list[CriteriaLinkInput] = Field(default_factory=list, max_length=10)
    terms: list[str] = Field(default_factory=list, max_length=12)
    limit: int = Field(default=20, ge=1, le=100)
    # The line's own measurement + price axes ("цена крайна евро" + unit):
    # ``unit`` overrides the result's stored unit when the reviewer corrects
    # it; ``target_rate_eur`` marks hits landing inside the price band so a
    # plausible-rate row never ranks below a wildly-priced one that merely
    # shares words. Neither is a hard cut - unmatched rows stay visible,
    # flagged in reason_codes.
    unit: str = ""
    target_rate_eur: Decimal | None = None
    rate_window: Decimal = Decimal("0.5")


class CriteriaSearchHit(BaseModel):
    """One corpus row that satisfied the selected role constraints."""

    cost_item_id: str | UUID  # mpg-<sha256> or legacy UUID
    code: str = ""
    description: str = ""
    unit: str = ""
    rate: Decimal | None = None
    currency: str = ""
    cost_source: str = ""
    confidence: Decimal = Decimal("0")
    band: str = "low"
    matched: bool = True  # satisfied the hard role constraints
    reason_codes: list[str] = Field(default_factory=list)

    @field_serializer("rate", "confidence")
    def _ser_decimal(self, value: Decimal | None) -> str | None:
        return _decimal_to_str(value)


class CriteriaSearchResponse(BaseModel):
    """The ranked candidates plus the constraints that produced them."""

    result_id: UUID
    roles: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    scanned: int = 0
    items: list[CriteriaSearchHit] = Field(default_factory=list)


class ReviewEventCreate(BaseModel):
    """One reviewer interaction to persist (verdict click, and so on).

    Criteria-search events are written server-side by the search endpoint
    itself - the client cannot be trusted to report what it was shown - so
    only ``verdict`` is accepted here.
    """

    event_type: Literal["verdict"] = "verdict"
    payload: dict[str, Any] = Field(default_factory=dict)


class ReviewEventResponse(BaseModel):
    """A persisted review-hub interaction."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    result_id: UUID
    run_id: UUID
    project_id: UUID
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    actor: UUID | None = None
    created_at: datetime
