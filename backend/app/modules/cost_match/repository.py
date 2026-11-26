# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Cost-match data access layer.

Two kinds of query live here:

* the module's own three tables, read the way the review screens read them
  (a page of a run's results, the needs-review queue, the aggregated counts);
* retrieval against the cost base, which is a **read-only** query over
  :class:`~app.modules.costs.models.CostItem`. Following the convention set by
  ``cost_explorer``, the cost item model is imported directly and this module
  builds its own ``select()`` rather than reaching through the costs service.

Retrieval matters more than it looks. The matcher is a pure in-memory scorer
with no notion of a database, so whatever this layer returns is the entire
universe the match is chosen from. Handing it the whole base would be both
slow and pointless; handing it a naive ``ILIKE`` on the pasted phrase would
lose every cross-language hit, which is the one thing the matcher exists to
get right.

So a description is broken into retrieval terms and each term goes through
``costs.repository.synonym_text_predicate``, the platform's shared
multilingual construction-vocabulary predicate, which expands one word into
its cross-language group at SQL level. That predicate takes a single term (it
folds and looks up the whole string it is given), so feeding it the phrase
would silently collapse to a substring match on the phrase - the exact failure
this module cannot afford.

The terms are the description's own words **and** the matcher's
:func:`~app.modules.cost_match.matcher.canonical_tokens` for it. The second
half is what carries a Russian or Spanish line onto an English base row: the
matcher maps every language's word for a concept onto one shared English
token, so retrieval ends up asking the database the same question the scorer
will ask in memory. Retrieval and scoring agreeing on the vocabulary is what
keeps a bounded pool from quietly dropping the right answer.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

from sqlalchemy import Integer, Select, String, case, cast, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.util import identity_key
from sqlalchemy.sql.elements import ClauseElement

from app.modules.cost_match.bases import base_clause
from app.modules.cost_match.matcher import (
    _STOPWORDS,
    _stem,
    canonical_tokens,
    normalize_text,
    unit_rate_factor,
)
from app.modules.cost_match.models import (
    DECISION_PENDING,
    TIER_NEEDS_REVIEW,
    TIER_UNMATCHED,
    MatchDecision,
    MatchResult,
    MatchRun,
)
from app.modules.costs.models import CostItem
from app.modules.costs.repository import _folded, synonym_text_predicate

# Tiers that a person has to look at before anything can be priced. Confident
# and exact tiers still need confirming (nothing is auto-applied), but they are
# not what the queue is for.
QUEUE_TIERS: tuple[str, ...] = (TIER_NEEDS_REVIEW, TIER_UNMATCHED)

# Words shorter than this are dropped from retrieval. A one or two character
# token ("m", "de", "C") matches most of a catalogue as a substring and would
# turn the bounded pool into an arbitrary slice of the base.
_MIN_TERM_LENGTH = 3

# Upper bound on how many terms one description contributes. A long BOQ line
# would otherwise build an OR of a hundred predicates, and the terms past the
# first dozen are qualifiers ("including", "as detailed") that widen the pool
# without improving it.
_MAX_TERMS = 16

_WORD_RE = re.compile(r"\w+", re.UNICODE)

# Generic construction verbs match a third of the catalogue each - letting
# them count like a spec token is how "Доставка и монтаж на тръба Ф75 PN10"
# once drowned in a pool of everything delivered and mounted. A digit- or
# symbol-bearing term ("Ф75", "PN10", "d=5см") is the rare, discriminating
# part of the line and weighs four times a generic one.
_SPEC_TOKEN_RE = re.compile(r"[\d°%№]|ф\d|pn\d|dn\d", re.IGNORECASE)

_GENERIC_TERMS = frozenset(
    {
        "доставка", "монтаж", "демонтаж", "изграждане", "полагане",
        "изпълнение", "работи", "работа", "изработване", "поставяне",
        "вграждане", "монтиране", "укрепване", "включващо", "включва",
        "delivery", "installation", "install", "mounting", "construction",
        "laying", "works", "work", "supply", "including", "execution",
        "lieferung", "montage", "einbau", "arbeiten",
        "fourniture", "pose", "travaux", "suministro", "montaje",
    }
)


def _escape_like(term: str) -> str:
    """Escape LIKE wildcards in a raw term so ``%``/``_`` match literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_text_predicate(term: str) -> ClauseElement:
    """Alias-surface match against the enriched ``metadata.search_text``.

    Corpus rows carry a normalized alias string (verb prefixes stripped,
    ALL-CAPS folded, ``x``/``х`` unified, unit echoes dropped) so a bill
    phrased differently - "HDPE тръба" for "тръба ПЕ" - still reaches the
    row the literal description cannot.
    """
    pattern = f"%{_escape_like(term.lower())}%"
    return _folded(CostItem.metadata_["search_text"].as_string()).ilike(pattern, escape="\\")


def _term_weight(term: str) -> int:
    """How much one retrieval term should count in pool ranking.

    Spec-like tokens outweigh generic verbs 4:1 and ordinary content words
    2:1, so a line's discriminators - size, grade, material - fill the
    bounded candidate pool instead of its filler verbs.
    """
    if _SPEC_TOKEN_RE.search(term):
        return 4
    if normalize_text(term) in _GENERIC_TERMS:
        return 1
    return 2


async def _vector_candidate_ids(text: str, *, limit: int) -> list[uuid.UUID]:
    """Semantic recall for the candidate pool, best-effort.

    Asks the cost-item vector index for rows embedding near ``text`` and
    returns their ids. The encoder being cold, the collection being empty
    or the backend being down all return ``[]`` - vector recall widens the
    pool but lexical retrieval must never depend on it, so this helper
    swallows every failure and stays advisory.
    """
    from app.modules.cost_match.bulgarian import is_bulgarian

    if is_bulgarian(text):
        return []
    try:
        from app.modules.costs import vector_adapter  # noqa: PLC0415

        hits = await vector_adapter.search(text, limit=min(limit, 20))
    except Exception:  # noqa: BLE001 - recall aid, never a hard dependency
        return []
    ids: list[uuid.UUID] = []
    for hit in hits:
        try:
            ids.append(uuid.UUID(str(hit.get("id") or "")))
        except (ValueError, TypeError):
            continue
    return ids


def retrieval_terms(text: str) -> list[str]:
    """The terms one description contributes to the candidate query.

    The description's own words come first, spelling intact so an accented row
    is still reachable by an accented query, followed by the matcher's
    language-neutral concept tokens, which is what lets a foreign line reach a
    base written in another language. Order-preserving and deduplicated, so
    the generated SQL for a given description is stable.

    Two-character terms are admitted when they carry a fact - a letter
    glued to a digit (``ф2``, ``1U``) or an uppercase abbreviation
    (``СК``, ``ОК`` - the valve-type tokens bill lines use constantly).
    Bare numbers stay out: ``37`` from ``C30/37`` is noise, not identity.
    Short terms are matched on word boundaries, so the admission costs
    nothing in noise either.
    """
    terms: dict[str, None] = {}
    for word in _WORD_RE.findall(text or ""):
        if word.isdecimal():
            continue
        if len(word) >= _MIN_TERM_LENGTH and normalize_text(word) not in _STOPWORDS:
            terms.setdefault(word, None)
            # The corpus stores folded text (й->и), the bill carries the raw
            # spelling: "шлайфана" never substring-matches "шлаифана"
            # without the folded twin.
            folded = normalize_text(word)
            if folded and folded != word.lower():
                terms.setdefault(folded, None)
            # Inflection hides the row: "армиране" never substring-matches
            # "армирана". The stem reaches both, and also carries
            # настилка/настилки, циментова/циментов, плоча/плочи.
            stem = _stem(folded or word.lower())
            if len(stem) >= 4 and stem != word.lower() and stem != folded:
                terms.setdefault(stem, None)
        elif (
            len(word) == 2
            and normalize_text(word) not in _STOPWORDS
            and any(ch.isalpha() for ch in word)
            and (any(ch.isdigit() for ch in word) or word.isupper())
        ):
            terms.setdefault(word, None)
    for token in canonical_tokens(text):
        if len(token) >= _MIN_TERM_LENGTH and not token.isdecimal():
            terms.setdefault(token, None)
    return list(terms)[:_MAX_TERMS]


def _short_term_predicate(term: str) -> ClauseElement:
    """Two-char terms matched on word boundaries, not substrings.

    A bare ``ск`` ILIKE would land every ``скоба``/``скорост`` row in the
    pool; the boundary regex admits the abbreviation only. Letter-digit
    pairs (``ф2``) also accept the spaced spelling (``ф 2``).
    """
    compact = re.sub(
        r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])",
        r"\\s*",
        re.escape(term.lower()),
    )
    # ``\y`` relies on the database locale treating Cyrillic as word
    # characters; under a C/POSIX ctype "ск" inside a Bulgarian sentence
    # has no word boundary and the clause silently matches nothing. An
    # explicit class of lowered word characters keeps the boundary honest
    # on any collation. ``lower()`` is collation-dead for Cyrillic under C
    # too, so the column is folded with translate() instead - after which
    # only lowercase letters exist and the boundary class is complete.
    boundary = r"(^|[^а-яёa-zA-Z0-9_])"
    rx = rf"{boundary}{compact}([^а-яёa-zA-Z0-9_]|$)"
    return or_(
        _folded(CostItem.description).op("~*")(rx),
        _folded(CostItem.metadata_["search_text"].as_string()).op("~*")(rx),
    )


class _CRUDBase:
    """Shared CRUD primitives for the cost-match repositories."""

    model: type
    session: AsyncSession

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, item_id: uuid.UUID) -> Any:
        return await self.session.get(self.model, item_id)

    async def create(self, item: Any) -> Any:
        self.session.add(item)
        await self.session.flush()
        return item

    async def update_fields(self, item_id: uuid.UUID, **fields: Any) -> None:
        """Write columns by id and keep any cached ORM instance in step.

        Mirrors the pattern used across the platform's repositories: the
        UPDATE goes out as SQL, then the identity-mapped instance (if any) is
        told the new values so the next read does not fire a refresh from an
        async context.
        """
        stmt = update(self.model).where(self.model.id == item_id).values(**fields)
        await self.session.execute(stmt)
        await self.session.flush()
        instance = self.session.identity_map.get(identity_key(self.model, item_id))
        if instance is None:
            return
        computed = [name for name, value in fields.items() if isinstance(value, ClauseElement)]
        for name, value in fields.items():
            if name not in computed:
                set_committed_value(instance, name, value)
        if computed:
            self.session.expire(instance, computed)

    async def delete(self, item_id: uuid.UUID) -> None:
        obj = await self.get_by_id(item_id)
        if obj is not None:
            await self.session.delete(obj)
            await self.session.flush()


class MatchRunRepository(_CRUDBase):
    """Runs, read the way the run list reads them."""

    model = MatchRun

    async def list_for_project(
        self,
        project_id: uuid.UUID,
        *,
        status: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[MatchRun]:
        """Runs on one project, newest first."""
        stmt = select(MatchRun).where(MatchRun.project_id == project_id)
        if status:
            stmt = stmt.where(MatchRun.status == status)
        stmt = stmt.order_by(MatchRun.created_at.desc(), MatchRun.id).offset(offset).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_for_boq(
        self, project_id: uuid.UUID, boq_id: uuid.UUID
    ) -> list[MatchRun]:
        """Every run ``run_boq_match`` raised for one bill, newest first.

        The bill linkage lives inside ``notes`` JSON
        (``{"boq_id": ..., "positions": [...]}``) because a pasted-batch run
        has no bill to point at. Matching it with LIKE is deliberate: the
        string form ``json.dumps`` writes is stable, and runs on a project
        are few enough that a text scan beats a JSONB index nobody else
        reads.
        """
        stmt = (
            select(MatchRun)
            .where(MatchRun.project_id == project_id)
            .where(MatchRun.notes.like(f'%"boq_id": "{boq_id}"%'))
            .order_by(MatchRun.created_at.desc(), MatchRun.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_for_project(self, project_id: uuid.UUID, *, status: str | None = None) -> int:
        stmt = select(func.count(MatchRun.id)).where(MatchRun.project_id == project_id)
        if status:
            stmt = stmt.where(MatchRun.status == status)
        result = await self.session.execute(stmt)
        return int(result.scalar_one() or 0)


class MatchResultRepository(_CRUDBase):
    """Results, plus the aggregates that replace stored counters."""

    model = MatchResult

    def _filtered(
        self,
        run_id: uuid.UUID,
        *,
        tier: str | None,
        decision_state: str | None,
        queue_only: bool,
    ) -> Select[Any]:
        stmt = select(MatchResult).where(MatchResult.run_id == run_id)
        if tier:
            stmt = stmt.where(MatchResult.tier == tier)
        if decision_state:
            stmt = stmt.where(MatchResult.decision_state == decision_state)
        if queue_only:
            stmt = stmt.where(
                MatchResult.tier.in_(QUEUE_TIERS),
                MatchResult.decision_state == DECISION_PENDING,
            )
        return stmt

    async def list_for_run(
        self,
        run_id: uuid.UUID,
        *,
        tier: str | None = None,
        decision_state: str | None = None,
        queue_only: bool = False,
        offset: int = 0,
        limit: int = 100,
    ) -> list[MatchResult]:
        """One page of a run's results in submission order.

        The rulings on each row come back with it: ``MatchResult.decisions``
        is ``selectin``, so a page of a hundred results costs two queries, not
        a hundred and one.
        """
        stmt = self._filtered(
            run_id,
            tier=tier,
            decision_state=decision_state,
            queue_only=queue_only,
        )
        stmt = stmt.order_by(MatchResult.line_no, MatchResult.id).offset(offset).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_for_run(
        self,
        run_id: uuid.UUID,
        *,
        tier: str | None = None,
        decision_state: str | None = None,
        queue_only: bool = False,
    ) -> int:
        stmt = self._filtered(
            run_id,
            tier=tier,
            decision_state=decision_state,
            queue_only=queue_only,
        )
        count_stmt = select(func.count()).select_from(stmt.subquery())
        result = await self.session.execute(count_stmt)
        return int(result.scalar_one() or 0)

    async def list_all_for_run(self, run_id: uuid.UUID) -> list[MatchResult]:
        """Every result of one run, for validation and run-wide reporting.

        Unpaged on purpose: the run-scope rules (currency spread, duplicate
        lines decided differently) are defined over the whole set and a
        partial page would make them quietly wrong. A run is capped at
        ``MAX_BATCH_LINES`` rows, so this is bounded by construction.

        ``populate_existing`` for the same reason as
        :meth:`get_with_decisions`: this feeds the validation pass, and
        validating a run in the session that has just been ruling on it must
        see those rulings, not the identity map's memory of an empty history.
        """
        stmt = (
            select(MatchResult)
            .where(MatchResult.run_id == run_id)
            .order_by(MatchResult.line_no, MatchResult.id)
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def tier_decision_counts(
        self,
        run_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, dict[tuple[str, str], int]]:
        """``{run_id: {(tier, decision_state): count}}`` for many runs at once.

        One GROUP BY replaces every stored counter on the run row. The run
        list uses it for all its runs in a single query.
        """
        if not run_ids:
            return {}
        stmt = (
            select(
                MatchResult.run_id,
                MatchResult.tier,
                MatchResult.decision_state,
                func.count(MatchResult.id),
            )
            .where(MatchResult.run_id.in_(run_ids))
            .group_by(MatchResult.run_id, MatchResult.tier, MatchResult.decision_state)
        )
        result = await self.session.execute(stmt)
        grouped: dict[uuid.UUID, dict[tuple[str, str], int]] = {rid: {} for rid in run_ids}
        for run_id, tier, decision_state, count in result.all():
            grouped.setdefault(run_id, {})[(tier, decision_state)] = int(count or 0)
        return grouped

    async def get_with_decisions(self, result_id: uuid.UUID) -> MatchResult | None:
        """One result with its ruling history freshly loaded.

        ``populate_existing`` is not decoration here. A result this session
        created (or already read) sits in the identity map with a collection
        the ORM considers loaded, and a plain re-select hands that instance
        straight back - so a ruling written moments earlier in the same
        session would be invisible and the review screen would show an empty
        history right after somebody filled it. Forcing the refresh makes the
        method's name true whatever the session has seen before.
        """
        stmt = (
            select(MatchResult)
            .where(MatchResult.id == result_id)
            .options(selectinload(MatchResult.decisions))
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def bulk_create(self, items: list[MatchResult]) -> list[MatchResult]:
        """Insert a whole run's results in one flush.

        History pruning moved out of the insert path: it ran a full
        project-history DELETE on every chunk insert (measured ~8.6s tail
        on a chunked BOQ run, paid once per chunk). Callers now invoke
        :meth:`prune_superseded_results` once when their run unit completes.
        """
        if not items:
            return []
        self.session.add_all(items)
        await self.session.flush()
        return items

    async def prune_superseded_results(
        self, project_id: uuid.UUID | str | None
    ) -> None:
        """Drop results of runs older than the newest 3, ruling-protected.

        Rows carrying any ``oe_cost_match_decision`` survive - the decision
        ledger's evidence is never pruned. Called once per match unit (a
        whole BOQ run, or a standalone ``create_run``), not per chunk.
        """
        if project_id is None:
            return
        try:
            from sqlalchemy import text as _sql
            await self.session.execute(
                _sql(
                    """
                    DELETE FROM oe_cost_match_result r
                    WHERE r.project_id = :pid
                      AND r.run_id NOT IN (
                          SELECT id FROM oe_cost_match_run
                          WHERE project_id = :pid
                          ORDER BY created_at DESC
                          LIMIT 3
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM oe_cost_match_decision d
                          WHERE d.result_id = r.id
                      )
                    """
                ),
                {"pid": str(project_id)},
            )
        except Exception:
            pass


class MatchDecisionRepository(_CRUDBase):
    """The append-only ruling ledger."""

    model = MatchDecision

    async def next_seq(self, result_id: uuid.UUID) -> int:
        """The sequence number the next ruling on this result should carry.

        Derived in SQL from the rows that exist rather than from the length of
        an in-memory collection, so a stale or partially loaded history cannot
        hand back a number that is already taken.

        This read is not a lock. Two reviewers ruling on the same result at the
        same instant can both see the same maximum and both compute the same
        successor. What makes that safe is the unique constraint on
        ``(result_id, seq)``: the second writer fails, rather than quietly
        landing a second ruling at the same position and leaving the ordering
        of the ledger undefined. Nothing retries it - the loser's request
        errors and the reviewer rules again - which is the right trade while
        two people ruling on one line in the same instant stays rare.
        """
        stmt = select(func.max(MatchDecision.seq)).where(MatchDecision.result_id == result_id)
        result = await self.session.execute(stmt)
        return int(result.scalar() or 0) + 1

    async def max_next_seqs(
        self, result_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """The next-ruling seq for a whole cohort in one GROUP BY.

        Same contract as :meth:`next_seq` (max+1; absent = unruled) read
        for many results at once - the bulk-confirm prefetch that replaces
        a SELECT per ruling. The ``(result_id, seq)`` uniqueness guard is
        unchanged: a concurrent writer still fails the constraint; the map
        only skips re-reading inside one transaction's lifetime.
        """
        if not result_ids:
            return {}
        stmt = (
            select(MatchDecision.result_id, func.max(MatchDecision.seq))
            .where(MatchDecision.result_id.in_(result_ids))
            .group_by(MatchDecision.result_id)
        )
        rows = (await self.session.execute(stmt)).all()
        return {rid: int(mx or 0) + 1 for rid, mx in rows}

    async def list_for_run(self, run_id: uuid.UUID) -> list[MatchDecision]:
        stmt = (
            select(MatchDecision)
            .where(MatchDecision.run_id == run_id)
            .order_by(MatchDecision.result_id, MatchDecision.seq)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


_GLOBAL_BG_SNAPSHOTS: dict[tuple[Any, ...], Any] = {}
_GLOBAL_ITEM_CACHE: dict[tuple[Any, ...], dict[uuid.UUID, CostItem]] = {}


class CostBaseRepository:
    """Read-only retrieval against the cost base a run is pinned to.

    Nothing here writes: the cost base belongs to ``oe_costs`` and this module
    only ever reads candidates out of it.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._bg_refreshed: set[tuple[str | None, str | None, uuid.UUID | None]] = set()
        self._bg_snapshots: dict[
            tuple[str | None, str | None, uuid.UUID | None], Any
        ] = {}
        self._item_cache: dict[uuid.UUID, CostItem] = {}
        self._scope_stamps: dict[
            tuple[str | None, str | None, uuid.UUID | None], tuple[Any, ...]
        ] = {}

    async def _scope_stamp(
        self,
        *,
        cost_source: str | None,
        region: str | None,
        catalog_id: uuid.UUID | None,
    ) -> tuple[Any, ...]:
        from app.modules.cost_match.work_catalog import catalog_digest

        key = (cost_source, region, catalog_id)
        stamp = self._scope_stamps.get(key)
        if stamp is None:
            stmt = self._scoped(
                cost_source=cost_source, region=region, catalog_id=catalog_id
            ).with_only_columns(
                func.count(CostItem.id),
                func.max(CostItem.updated_at),
                func.max(CostItem.created_at),
            )
            row = (await self.session.execute(stmt)).one()
            stamp = (cost_source, region, catalog_id, row[0], row[1], row[2], catalog_digest())
            self._scope_stamps[key] = stamp
        return stamp

    def _scoped(
        self,
        *,
        cost_source: str | None,
        region: str | None,
        catalog_id: uuid.UUID | None,
    ) -> Select[Any]:
        """Base query narrowed to one cost base.

        ``is_active`` is not optional: an item withdrawn from the base must
        never come back as a suggestion, and every read path in ``oe_costs``
        applies the same filter.
        """
        stmt = select(CostItem).where(CostItem.is_active.is_(True))
        # "all" (or "*") pins the whole table rather than one source: a
        # deployment whose corpus spans cwicr + imported company price
        # lists prices a bill against everything it knows, not one feed.
        if cost_source and cost_source not in ("all", "*"):
            clause = base_clause(cost_source)
            # A named base resolves to its own predicate; anything else is a
            # concrete source tag and keeps the raw equality it always had.
            stmt = stmt.where(
                clause if clause is not None else CostItem.source == cost_source
            )
        if region:
            # A pinned region narrows to that region's catalogue PLUS
            # regionless rows - an operator-entered price or a universal
            # item carries no region tag, and dropping it would hide the
            # most authoritative source in the base behind a scope flag.
            # Sub-region tags ride the prefix: a "BG" run must still see
            # "BG_SOFIA" rows or the pinned scope silently erases the whole
            # regional catalogue it was asked to consult.
            stmt = stmt.where(
                or_(
                    CostItem.region == region,
                    CostItem.region.is_(None),
                    CostItem.region == "Universal",
                    CostItem.region.like(f"{region}_%"),
                )
            )
        if catalog_id is not None:
            stmt = stmt.where(CostItem.catalog_id == catalog_id)
        else:
            # Audit phase 3: without a pinned catalog the base is "the shared
            # market plus MY account's catalogs" - never another account's
            # confirmed prices. No clause outside a request / for platform admins.
            from app.modules.accounts.pricing import visible_cost_item_clause

            clause = visible_cost_item_clause(CostItem)
            if clause is not None:
                stmt = stmt.where(clause)
        return stmt

    async def refresh_bg_signatures(
        self,
        *,
        cost_source: str | None = None,
        region: str | None = None,
        catalog_id: uuid.UUID | None = None,
    ) -> int:
        """Rebuild only stale derived identities, preserving all price evidence."""
        from app.modules.cost_match.retrieval_bg import (
            quotation_text,
            search_text_terms,
            signature_metadata,
            sql_current_signature,
        )

        # A direct refresh call asks "what is stale NOW" - the memoized
        # stamp answers "what the run pinned at first read", and a row edit
        # after that read bumps updated_at under the memo, so the stamp in
        # _GLOBAL_BG_SNAPSHOTS shortcut would declare fresh signatures
        # current forever. Recompute for refresh; the memo only serves the
        # run's snapshot pinning.
        self._scope_stamps.pop((cost_source, region, catalog_id), None)
        # No "snapshot exists => already re-signed" shortcut (F1, 2026-11-22):
        # that held only while find_candidates re-signed before building its
        # snapshot. Snapshots are now built over unwritten rows (stale ones
        # signed in memory), so this lane always asks SQL what is stale.

        stmt = self._scoped(cost_source=cost_source, region=region, catalog_id=catalog_id)
        stmt = stmt.where(sql_current_signature(CostItem).is_not(True))
        result = await self.session.stream_scalars(stmt.execution_options(yield_per=256))
        from app.modules.cost_match.retrieval_bg import sync_sig_terms
        from app.modules.costs.corpus_gate import arm_corpus_write

        # Signature remints rewrite derived metadata only (canonical_work /
        # search_text) - never price evidence - which is the sanctioned
        # maintenance lane the write-freeze gate arms for.
        await arm_corpus_write(self.session)
        count = 0
        chunk_ids: list[Any] = []
        async for item in result:
            existing = item.metadata_ if isinstance(item.metadata_, dict) else {}
            if item.metadata_ is not None and not isinstance(item.metadata_, dict):
                existing = {'legacy_metadata': item.metadata_}
            signature = signature_metadata(item)
            # ``search_text`` derives from the same stored description - a row
            # flagged stale (or a fresh import that never carried the lexical
            # index) needs both channels reminted together or it stays
            # invisible to term-overlap recall while its signature reads current.
            item.metadata_ = {
                **existing,
                'canonical_work': signature,
                'search_text': search_text_terms(quotation_text(item), signature.get('work') or {}),
            }
            count += 1
            chunk_ids.append(item.id)
            if count % 256 == 0:
                await self.session.flush()
                # Signature postings follow the flush so oe_costs_sig_terms
                # (the SQL fallback lane's table) re-derives from written
                # metadata, not from the pre-flush row.
                await sync_sig_terms(self.session, chunk_ids)
                chunk_ids = []
        await self.session.flush()
        if chunk_ids:
            await sync_sig_terms(self.session, chunk_ids)
        # Signatures moved under the snapshot - drop it so the next
        # find_candidates rebuilds from the minted rows rather than
        # recalling through stale terms.
        self._bg_snapshots.pop((cost_source, region, catalog_id), None)
        if count:
            self._scope_stamps.pop((cost_source, region, catalog_id), None)
            self._item_cache.clear()
        return count

    async def _bg_snapshot(
        self,
        *,
        cost_source: str | None,
        region: str | None,
        catalog_id: uuid.UUID | None,
    ) -> Any:
        """One scan of the scope's signatures, reused for every scored line.

        The per-line JSONB recall predicate used to seq-scan the corpus on
        every line (~seconds each on a 90k-row base). This fetches the same
        fields once per scope per repository instance - the same lifetime
        and snapshot semantics as ``_bg_refreshed`` - and
        :meth:`ScopeSignatureIndex.candidate_ids` evaluates the identical
        recall contract in memory. Hydrated rows still pass
        ``plan.compatible_signature`` afterwards, exactly as before.
        """
        from app.modules.cost_match.retrieval_bg import (
            ScopeSignatureIndex,
            fold_confusables,
            sql_current_signature,
            sql_description,
        )

        key = (cost_source, region, catalog_id)
        index = self._bg_snapshots.get(key)
        if index is None:
            stamp = await self._scope_stamp(
                cost_source=cost_source, region=region, catalog_id=catalog_id
            )
            index = _GLOBAL_BG_SNAPSHOTS.get(stamp)
            if index is not None:
                self._bg_snapshots[key] = index
                return index
            index = ScopeSignatureIndex()
            stmt = (
                self._scoped(
                    cost_source=cost_source, region=region, catalog_id=catalog_id
                )
                .with_only_columns(
                    CostItem.id,
                    CostItem.code,
                    sql_description(CostItem).label('txt'),
                    CostItem.metadata_['canonical_work'].label('sig'),
                    sql_current_signature(CostItem).label('current'),
                    CostItem.metadata_['work_context'].label('ctx'),
                )
                .order_by(CostItem.code.asc(), CostItem.id.asc())
            )
            rows = await self.session.execute(stmt)
            raw_rows = rows.all()
            # The add() loop is ~10s of pure Python on a 137k scope - run it
            # on a worker thread so the event loop keeps serving requests
            # while the snapshot builds (same starvation class as
            # candidate_ids below; the scorer already rides to_thread).
            # A row whose stored signature is missing/stale (fresh import, or a
            # vocab/catalog change before the re-sign lane ran) is signed IN
            # MEMORY with the lane's own formula (signature_metadata):
            # recall sees the current identity, the corpus is never written
            # (F1, 2026-11-22 - matching must not write oe_costs_item).
            from app.modules.cost_match.work_catalog import work_metadata
            from app.modules.cost_match.work_context import effective_work

            def _fill(idx: Any, rows_: Any) -> None:
                for item_id, code, text, sig, current, ctx in rows_:
                    if current:
                        work = sig.get('work') if isinstance(sig, dict) else {}
                    else:
                        parents = [p for p in ctx if isinstance(p, str)] if isinstance(ctx, list) else []
                        work = work_metadata(effective_work(text or '', parents)).get('work') or {}
                    idx.add(item_id, work, fold_confusables(text or ''), True, code)

            await asyncio.to_thread(_fill, index, raw_rows)
            self._bg_snapshots[key] = index
            # One snapshot per scope (hunt 2026-11-23): the stamp carries the corpus counters,
            # so every corpus write minted a new key and the old ~1.4 GB copy stayed until the
            # dict passed 8 entries (up to 9 full copies). Only the newest stamp is ever read,
            # so older entries of the SAME scope (stamp[:3]) are dropped on insert.
            for old_stamp in [k for k in _GLOBAL_BG_SNAPSHOTS if k[:3] == stamp[:3]]:
                _GLOBAL_BG_SNAPSHOTS.pop(old_stamp, None)
            if len(_GLOBAL_BG_SNAPSHOTS) > 8:
                _GLOBAL_BG_SNAPSHOTS.clear()
            _GLOBAL_BG_SNAPSHOTS[stamp] = index
        # NOTE: the retired third corpus copy (``_GLOBAL_ITEM_CACHE``, a
        # global ORM mirror per stamp) is not reseated anymore - per-line PK
        # hydration into this instance's ``_item_cache`` is ~2-10ms per
        # candidate batch and dies with the run. The corpus lives in RAM
        # once (this snapshot, slimmed works), plus SQL for everything else.
        return index

    async def find_candidates(
        self,
        text: str,
        *,
        cost_source: str | None = None,
        region: str | None = None,
        catalog_id: uuid.UUID | None = None,
        unit: str | None = None,
        limit: int = 40,
    ) -> list[CostItem]:
        """Cost items worth scoring against ``text``.

        Bulgarian reads require the row's parsed object, operations and
        materials in current corpus signatures. Their full cohort reaches the scorer: truncating it
        could hide a contradictory price behind the candidate limit.

        Recall comes from the shared multilingual predicate, so a Russian or
        Spanish line still reaches a German or English base row. Ordering is
        by weighted term overlap: each retrieval term contributes its
        :func:`_term_weight` when it matches, so spec tokens ("Ф75", "PN10")
        outrank filler verbs ("доставка", "монтаж") and the bounded pool
        fills with the line's discriminators rather than its commonest word.

        When ``unit`` is given the pool is oversampled and rows whose unit
        honestly converts to the query unit rank ahead of incompatible ones -
        an m2 line sees m2 candidates before per-"комплект" ones, while the
        mismatched rows stay in the pool tail as withhold evidence. The
        code/id tiebreak keeps the ranking deterministic so repeated runs
        score the same pool.

        Returns an empty list for a blank query rather than the first
        ``limit`` rows of the catalogue, which would be a suggestion with no
        evidence behind it.
        """
        from app.modules.cost_match.bulgarian import is_bulgarian
        from app.modules.cost_match.retrieval_bg import retrieval_plan

        scope_key = (cost_source, region, catalog_id)
        bg_plan = retrieval_plan(text) if (is_bulgarian(text) or scope_key in self._bg_snapshots) else None
        if bg_plan is not None and not is_bulgarian(text):
            snap = self._bg_snapshots.get(scope_key)
            if snap is None or not (await asyncio.to_thread(snap.candidate_ids, bg_plan)):
                bg_plan = None
        if bg_plan is not None:
            if bg_plan.blocked_reason:
                return []
            # Matching NEVER writes the corpus (AGENTS.md canon). The stale-
            # signature re-mint used to run here once per match run
            # (refresh_bg_signatures -> arm_corpus_write -> UPDATE
            # oe_costs_item.metadata), so every user BOQ match rewrote corpus
            # rows - after a vocabulary change, up to the whole corpus inside
            # one request (measured 2026-11-22: _score_line attempted the
            # UPDATE on its first line; 44 rows stale). Re-signing is now the
            # sanctioned lane scripts/resign_corpus_signatures.py, run after
            # any vocabulary / work_catalog change. Until then stale rows are
            # recalled through their stored signatures - ScopeSignatureIndex
            # never consulted the ``current`` flag, so recall is unchanged.
            snapshot = await self._bg_snapshot(
                cost_source=cost_source, region=region, catalog_id=catalog_id
            )
            # Pure-Python posting scan (~200ms on fat object families) - off
            # the event loop so a running match cannot starve the app.
            raw_ids = await asyncio.to_thread(snapshot.candidate_ids, bg_plan)
            ids = list(raw_ids)
            missing_ids = [i for i in ids if i not in self._item_cache]
            if missing_ids:
                stmt = self._scoped(cost_source=cost_source, region=region, catalog_id=catalog_id)
                stmt = stmt.where(CostItem.id.in_(missing_ids))
                result = await self.session.execute(stmt)
                for item in result.scalars().all():
                    self._item_cache[item.id] = item
            items = [
                self._item_cache[i] for i in ids
                if i in self._item_cache
            ]
            items.sort(key=lambda item: (item.code or "", item.id))
            compat_items = (
                [item for item in items if unit_rate_factor(item.unit, unit) is not None]
                if unit
                else items
            )
            if (
                len(compat_items) < 5
                and not region
                and (not cost_source or cost_source in ("all", "*"))
                and catalog_id is None
            ):
                from app.modules.costs.matcher import _load_candidates

                mem_cands = await _load_candidates(
                    self.session, text, region=None, source=None, cap=25
                )
                if mem_cands:
                    seen_ids = {it.id for it in items}
                    added = 0
                    for mc in mem_cands:
                        it = mc.item
                        if it.id in seen_ids:
                            continue
                        if unit and unit_rate_factor(it.unit, unit) is None:
                            continue
                        seen_ids.add(it.id)
                        self._item_cache[it.id] = it
                        items.append(it)
                        added += 1
                        if len(compat_items) + added >= 12:
                            break
            if not unit:
                return items
            return ([item for item in items if unit_rate_factor(item.unit, unit) is not None]
                    + [item for item in items if unit_rate_factor(item.unit, unit) is None])
        if not region and (not cost_source or cost_source in ("all", "*")) and catalog_id is None:
            from app.modules.costs.matcher import _load_candidates

            mem_cands = await _load_candidates(
                self.session, text, region=None, source=None, cap=limit * 2
            )
            if mem_cands is not None:
                items = [c.item for c in mem_cands]
                for it in items:
                    self._item_cache[it.id] = it
                if not unit:
                    return items[:limit]
                return (
                    [item for item in items if unit_rate_factor(item.unit, unit) is not None]
                    + [item for item in items if unit_rate_factor(item.unit, unit) is None]
                )[: limit * 2]
        terms = retrieval_terms(text)
        clauses = []
        for term in terms:
            if len(term) < _MIN_TERM_LENGTH:
                parts = [_short_term_predicate(term)]
            else:
                parts = [
                    p
                    for p in (synonym_text_predicate(term), _search_text_predicate(term))
                    if p is not None
                ]
            if parts:
                clauses.append((parts[0] if len(parts) == 1 else or_(*parts), _term_weight(term)))
        if not clauses:
            return []
        matched = cast(
            sum(case((clause, weight), else_=0) for clause, weight in clauses),
            Integer,
        )
        stmt = self._scoped(cost_source=cost_source, region=region, catalog_id=catalog_id)
        stmt = stmt.where(or_(*(clause for clause, _ in clauses)))
        # Pool membership is gated on a *discriminating* hit: a candidate
        # whose only shared words are weight-1 filler ("работа", "доставка")
        # is admitted to nobody's pool - that is how a chiller used to
        # surface against a personnel-training line. The gate applies only
        # when the query itself owns at least one discriminating term; a
        # genuinely generic line keeps the old OR semantics so it is never
        # starved of candidates.
        if any(weight >= 2 for _, weight in clauses):
            discriminating = sum(
                case((clause, 1), else_=0) for clause, weight in clauses if weight >= 2
            )
            stmt = stmt.where(cast(discriminating, Integer) > 0)
        # Oversample so the unit-dimension partition below still fills the
        # pool after incompatible rows sink to the tail.
        fetch = limit * 3 if unit else limit
        stmt = stmt.order_by(matched.desc(), CostItem.code, CostItem.id).limit(fetch)
        result = await self.session.execute(stmt)
        items = list(result.scalars().all())
        # Semantic recall: vector hits return rows whose wording shares no
        # token with the line - the gap lexical OR cannot close ("кабелна
        # подложка" priced as "беластирана основа за кабели"). The hit ids
        # are re-read through the same ``_scoped`` query so a run pinned to
        # a source/region/catalog never sees a row outside its base, and
        # any vector-side failure degrades to the lexical pool alone.
        extra_ids = await _vector_candidate_ids(text, limit=limit)
        if extra_ids:
            seen = {item.id for item in items}
            extra_stmt = self._scoped(
                cost_source=cost_source, region=region, catalog_id=catalog_id
            ).where(CostItem.id.in_(extra_ids))
            extra = await self.session.execute(extra_stmt)
            items.extend(item for item in extra.scalars().all() if item.id not in seen)
        if not unit:
            return items
        convertible = [
            item for item in items if unit_rate_factor(item.unit, unit) is not None
        ]
        incompatible = [
            item for item in items if unit_rate_factor(item.unit, unit) is None
        ]
        ordered = convertible + incompatible
        return ordered[:limit]

    async def find_by_ids(
        self,
        ids: list[uuid.UUID],
        *,
        cost_source: str | None = None,
        region: str | None = None,
        catalog_id: uuid.UUID | None = None,
    ) -> list[CostItem]:
        """Fetch items by id inside the run's base, hit order preserved.

        Semantic recall (the vector index) names rows by id; the base scope
        still applies, so a hit from another region or source never leaks
        into the candidate pool.
        """
        if not ids:
            return []
        stmt = self._scoped(cost_source=cost_source, region=region, catalog_id=catalog_id)
        stmt = stmt.where(CostItem.id.in_(ids))
        result = await self.session.execute(stmt)
        by_id = {item.id: item for item in result.scalars().all()}
        return [by_id[i] for i in ids if i in by_id]

    async def find_by_code(
        self,
        code: str,
        *,
        cost_source: str | None = None,
        region: str | None = None,
        catalog_id: uuid.UUID | None = None,
    ) -> CostItem | None:
        """The item whose ``code`` equals ``code`` inside this base, if any.

        A foreign bill often carries the subcontractor's own item code. When
        it happens to be a code in our base, that row is pulled into the
        candidate pool so the matcher can score it - but it is never promoted
        to a match on the strength of the code alone. A code that matches
        while the description does not is exactly the case a reviewer needs to
        see rather than have decided for them.
        """
        cleaned = (code or "").strip()
        if not cleaned:
            return None
        # Snapshot path: when a BG scope index is resident it IS the scoped
        # corpus - a code miss there means no row, no SQL needed.
        snapshot = self._bg_snapshots.get((cost_source, region, catalog_id))
        if snapshot is not None:
            hit = snapshot.item_id_for_code(cleaned)
            if hit is None:
                return None
            item = self._item_cache.get(hit)
            if item is None:
                item = await self.session.get(CostItem, hit)
                if item is not None:
                    self._item_cache[hit] = item
            return item
        stmt = self._scoped(cost_source=cost_source, region=region, catalog_id=catalog_id)
        # ``lower()`` cannot fold Cyrillic under the embedded C locale -
        # translate() folds it explicitly so a bill's "бл01.001" and the
        # corpus's "БЛ01.001" meet. Python lower() on the literal covers the
        # same Cyrillic letters, so both sides see the folded form.
        stmt = stmt.where(func.lower(_folded(CostItem.code)) == cleaned.lower()).order_by(CostItem.code, CostItem.id).limit(1)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def get_active(
        self,
        cost_item_id: str | uuid.UUID,
        *,
        cost_source: str | None = None,
        region: str | None = None,
        catalog_id: uuid.UUID | None = None,
    ) -> CostItem | None:
        """One active item from this base, used to resolve an override target.

        Scoped to the run's own base on purpose: overriding onto an item from
        a different regional base would put two price levels in one bill
        without anything on the row to say so.

        ``oe_costs_item.id`` is physically ``varchar`` (mpg-<sha256> ids sit
        next to uuid strings), so the comparison casts to text rather than
        coercing the parameter to uuid - a GUID bind would crash on mpg ids
        before the query ever ran. The cast is equally correct where the
        column is a real uuid.
        """
        stmt = self._scoped(cost_source=cost_source, region=region, catalog_id=catalog_id)
        stmt = stmt.where(CostItem.id.cast(String) == str(cost_item_id)).limit(1)
        result = await self.session.execute(stmt)
        return result.scalars().first()
