"""Retrieve Bulgarian quotations by shared, versioned work signatures."""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any


class PostingLRU:
    """Byte-budgeted, TTL-bounded LRU for term posting sets.

    Auxiliary cache for SQL fallback lanes (interactive queries when no
    scope snapshot is resident). Hot bill vocabulary repeats across lines;
    this serves it at ~1% of the retired full-mirror memory, never weeks
    of GBs. The corpus snapshot lane remains the primary recall path.
    """

    def __init__(self, budget_bytes: int = 256 * 1024 * 1024, max_entry_rows: int = 250_000,
                 ttl_seconds: float = 120.0) -> None:
        self._d: OrderedDict[Any, tuple] = OrderedDict()
        self._w: dict[Any, int] = {}
        self._bytes = 0
        self._budget = budget_bytes
        self._max_rows = max_entry_rows
        self._ttl = ttl_seconds

    def get(self, key: Any) -> frozenset | None:
        import time as _t

        try:
            v, ts = self._d.pop(key)
        except KeyError:
            return None
        if _t.monotonic() - ts > self._ttl:
            self._bytes -= self._w.pop(key, 0)
            return None
        self._d[key] = (v, ts)
        return v

    def put(self, key: Any, value: frozenset, rows: int) -> None:
        import time as _t

        if rows > self._max_rows:
            return
        est = 96 + rows * 44
        if key in self._d:
            self._d.pop(key, None)
            self._bytes -= self._w.pop(key, 0)
        while self._bytes + est > self._budget and self._d:
            k, _ = self._d.popitem(last=False)
            self._bytes -= self._w.pop(k, 0)
        self._d[key] = (value, _t.monotonic())
        self._w[key] = est
        self._bytes += est

    def clear(self) -> None:
        self._d.clear()
        self._w.clear()
        self._bytes = 0


posting_lru = PostingLRU()


def sig_terms_for_work(work: Any) -> list[tuple[str, str]]:
    """(class, term) postings for one stored ``canonical_work.work`` dict.

    Source of truth for ``oe_costs_sig_terms`` (the SQL fallback lane's
    postings table): class ``'o'`` per operation, ``'t'`` per material /
    residual / spec leaf (with ``'x'``-split numeric parts).
    """
    work = work if isinstance(work, dict) else {}
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _put(cls: str, term: str) -> None:
        key = (cls, term)
        if key not in seen:
            seen.add(key)
            out.append(key)

    for op in (work.get("operations") or ()):
        if isinstance(op, str):
            _put("o", op)
    spec_terms = spec_leaf_strings(work.get("specs"))
    for st in list(spec_terms):
        if "x" in st:
            for part in st.split("x"):
                if part.isdigit():
                    spec_terms.add(part)
    for t in (work.get("materials") or ()):
        if isinstance(t, str):
            _put("t", t)
    for t in (work.get("residual_terms") or ()):
        if isinstance(t, str):
            _put("t", t)
    for st in spec_terms:
        _put("t", st)
    return out


async def sync_sig_terms(session: Any, ids: list[Any] | None = None) -> int:
    """Materialize ``oe_costs_sig_terms`` for ``ids`` (None = all active)."""
    from sqlalchemy import text as _text
    import json

    if ids is not None and not ids:
        return 0
    # The postings table is a DERIVED lane - the writer owns creating it,
    # or a mint on any env where boot repairs never ran (tests, fresh
    # deploys, dropped index) dies on UndefinedTableError while the
    # signature itself committed fine. Mirrors postings._DDL[0..2].
    for ddl in (
        "CREATE TABLE IF NOT EXISTS oe_costs_sig_terms ("
        " item_id character varying(36) NOT NULL"
        " REFERENCES oe_costs_item(id) ON DELETE CASCADE,"
        " cls character(1) NOT NULL, term text NOT NULL)",
        "CREATE INDEX IF NOT EXISTS ix_costs_sig_terms_item ON oe_costs_sig_terms (item_id)",
        "CREATE INDEX IF NOT EXISTS ix_costs_sig_terms_term ON oe_costs_sig_terms (term, item_id)",
    ):
        await session.execute(_text(ddl))
    where = "WHERE i.is_active" if ids is None else "WHERE i.id = ANY(:ids)"
    params = {} if ids is None else {"ids": [str(i) for i in ids]}
    rows = (
        await session.execute(
            _text(
                "SELECT i.id, i.metadata->'canonical_work'->'work' "
                "FROM oe_costs_item i " + where
            ),
            params,
        )
    ).all()
    if ids is None:
        await session.execute(_text("DELETE FROM oe_costs_sig_terms"))
    else:
        await session.execute(
            _text("DELETE FROM oe_costs_sig_terms WHERE item_id = ANY(:ids)"),
            {"ids": [str(i) for i in ids]},
        )
    total = 0
    for item_id, work in rows:
        if isinstance(work, str):
            work = json.loads(work) if work else {}
        terms = sig_terms_for_work(work)
        if not terms:
            continue
        await session.execute(
            _text(
                "INSERT INTO oe_costs_sig_terms (item_id, cls, term) "
                "SELECT :iid, cls, term FROM (VALUES "
                + ",".join(f"(:c{k}, :t{k})" for k in range(len(terms)))
                + ") v(cls, term)"
            ),
            {"iid": str(item_id), **{f"c{k}": c for k, (c, _) in enumerate(terms)},
             **{f"t{k}": t for k, (_, t) in enumerate(terms)}},
        )
        total += len(terms)
    return total


from app.modules.cost_match.bulgarian import is_structural, ANCILLARY_OPS
from app.modules.cost_match.vocab.operations_bg import op_families as _op_families
from app.modules.cost_match.work_catalog import (
    canonical_work, catalog_digest, material_covers, work_metadata,
)
from app.modules.cost_match.work_context import effective_work, is_work_fragment

SIGNATURE_INDEX_VERSION = 10
DESCRIPTION_WHITESPACE = (' \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680'
                         '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a'
                         '\u2028\u2029\u202f\u205f\u3000')


@dataclass(frozen=True)
class RetrievalGroup:
    kind: str
    value: str

    def matches(self, text: str) -> bool:
        work = canonical_work(text)
        if self.kind == 'object':
            return bool(work.object == self.value)
        return bool(self.value in getattr(work, self.kind + 's'))


# Site works bundled into bill lines (dig, refill, haul) are priced per
# object elsewhere in the corpus - a pipe quotation legitimately stays
# silent about the excavation around it. They must not veto retrieval.
# Defined in ``bulgarian`` (which cannot import this module) and re-exported.


@dataclass(frozen=True)
class RetrievalPlan:
    """Object identity is required; operations and materials veto only on
    genuine disjointness. A query for demolition never sees install-only
    rows, but a quote silent about its work type still surfaces for the
    matcher to judge. Modifier materials (fibres in concrete, the timber
    structure around insulation) cannot empty a pool - one shared material
    suffices, none declared is not a contradiction."""
    groups: tuple[RetrievalGroup, ...]
    query_ops: frozenset[str] = ()
    query_materials: frozenset[str] = ()
    query_residuals: frozenset[str] = ()
    # A line's typed specs are identity tokens too: "СВТ" lands in the
    # line's residual_terms on an object-less parse while the corpus row
    # files the same letters under specs.cable_model. The rescue channel
    # must count both fields or parse asymmetry alone hides twins.
    query_spec_values: frozenset[str] = ()
    blocked_reason: str | None = None
    exact_text: str | None = None
    # Confusable-folded lowercase of the raw line. A byte-identical (or
    # script-identical) corpus row hydrates unconditionally - the whole
    # point of the fold is that "PVC" and "РVС" are the same token.
    line_text: str | None = None

    def compatible(self, operations: Any, materials: Any) -> bool:
        # Candidate ops drop the same ancillary families the query side
        # strips: a row whose only operations are dig/fill/haul is silent
        # about the primary work type, not a contradiction of it - a bare
        # "Направа изкоп" row must still surface for a line whose tail
        # bundled shaping/refill work into an enforced op.
        ops = set(operations or ()) - ANCILLARY_OPS
        # Compound materials answer for their constituents: a lime-cement
        # row covers a lime ask. Without the expansion, disjointness vetoes
        # exact logical twins - "варова мазилка" vs "вароциментова мазилка".
        mats = material_covers(materials)
        # Veto, not containment: silence is not a contradiction. A quote that
        # declares a different operation family or a disjoint material is
        # excluded; a quote silent about them stays for the matcher to judge.
        if (self.query_ops and ops
                and _op_families(ops).isdisjoint(_op_families(set(self.query_ops)))):
            return False
        if (not self.query_ops and 'unmake' in _op_families(ops)
                and 'install' not in ops):
            return False
        if self.query_materials and mats and mats.isdisjoint(self.query_materials):
            return False
        return True

    def compatible_signature(self, work: dict[str, Any] | None) -> bool:
        work = work or {}
        return self.compatible(work.get('operations'), work.get('materials'))

    def _rescue_terms(self) -> set[str]:
        # Material ids count as identity terms: an object-less line naming a
        # material ("доставка и монтаж на силикон") still points at a family -
        # the material cohort must surface for judgment, not starve the pool.
        return set(self.query_residuals) | set(self.query_spec_values) | set(self.query_materials)

    def _rescue_overlap(self, work: Any) -> int:
        row_terms = set(work.residual_terms) | set(work.materials) | {
            v for values in work.specs.values() for v in values}
        return len(row_terms & self._rescue_terms())

    def matches(self, description: str, parents: list[str] | None = None) -> bool:
        evidence: str = effective_work(description, parents or [])
        if self.blocked_reason:
            return False
        if self.line_text is not None and fold_confusables(evidence) == self.line_text:
            return True
        if self.exact_text is not None:
            return evidence.strip().lower() == self.exact_text
        need = 2 if len(self.query_residuals) > 1 else 1
        if not self.groups:
            # Objectless plan: shared identity terms are the recall channel,
            # mirroring the sql_predicate OR-branch (>=2 shared terms, or 1
            # when the query produced only one residual). Spec values count
            # alongside residual stems - a row that filed "свт" under
            # cable_model still names the same thing the line did.
            if not self._rescue_terms():
                return False
            work = canonical_work(evidence)
            if self._rescue_overlap(work) < need:
                return False
            return self.compatible(work.operations, work.materials)
        work = canonical_work(evidence)
        for group in self.groups:
            if group.kind == 'object' and not group.matches(evidence):
                # The SQL rescue admits object-less rows on shared identity
                # terms; a parsed-but-different object stays excluded.
                if work.object is not None or self._rescue_overlap(work) < need:
                    return False
        return self.compatible(work.operations, work.materials)

    def requirements(self) -> dict[str, Any]:
        required: dict[str, Any] = {}
        for group in self.groups:
            if group.kind == 'object':
                required['object'] = group.value
            else:
                required.setdefault(group.kind + 's', []).append(group.value)
        return required

    def as_dict(self) -> dict[str, Any]:
        return {'schema_version': 2, 'catalog_digest': catalog_digest(),
                'groups': [asdict(group) for group in self.groups],
                'query_ops': sorted(self.query_ops),
                'query_materials': sorted(self.query_materials),
                'query_residuals': sorted(self.query_residuals),
                'query_spec_values': sorted(self.query_spec_values),
                'blocked_reason': self.blocked_reason, 'exact_text': self.exact_text,
                'line_text': self.line_text}


# Latin lookalikes folded onto Cyrillic for verbatim comparison - the same
# pairs ``matcher._LATIN_TO_CYRILLIC`` uses per word, applied text-wide here
# because equality only needs both sides transformed identically. A Latin
# acronym and its mixed-keyboard twin ("PVC" / "РVС") land on one string.
_VERBATIM_FROM = 'acehikmoptxyv'
_VERBATIM_TO = 'асеникмортхув'
_VERBATIM_MAP = str.maketrans(_VERBATIM_FROM, _VERBATIM_TO)


def fold_confusables(text: str) -> str:
    # Whitespace runs and punctuation spacing collapse to one space so
    # "обекта , вкл." and "обекта, вкл." hash to the same exact_hits key.
    from app.modules.cost_match.bulgarian import deabbreviate
    t = deabbreviate(text.strip().lower()).translate(_VERBATIM_MAP)
    t = re.sub(r'[^\w\s]+', ' ', t, flags=re.U)
    return re.sub(r'\s+', ' ', t).strip()


@lru_cache(maxsize=16384)
def retrieval_plan(text: str) -> RetrievalPlan:
    if is_structural(text) or is_work_fragment(text):
        return RetrievalPlan((), blocked_reason='work_context_missing' if is_work_fragment(text) else 'structural_row')
    work = canonical_work(text)
    residuals = frozenset(work.residual_terms)
    spec_values = frozenset(v for values in work.specs.values() for v in values)
    line_text = fold_confusables(text) if text.strip() else None
    if not work.object:
        required_ops = frozenset(work.operations) - ANCILLARY_OPS
        if residuals or spec_values or work.materials:
            # No parsed object, but the line still names things ("Стояща
            # батерия"): recall rows through shared identity terms instead of
            # demanding byte-identical text - a fifth of the corpus answers
            # this shape and exact-text never surfaced them. A material is
            # such a name too ("на силикон"): the material cohort is the
            # evidence pool when nothing else parsed.
            return RetrievalPlan((), query_ops=required_ops,
                                 query_materials=frozenset(work.materials),
                                 query_residuals=residuals,
                                 query_spec_values=spec_values,
                                 line_text=line_text)
        return (RetrievalPlan((), exact_text=text.strip().lower(),
                              line_text=line_text) if text.strip()
                else RetrievalPlan((), blocked_reason='work_object_unknown'))
    # ``groups`` reports the recognized concept groups (object, then
    # operations, then materials); only the object group is enforced as a
    # conjunct. Operations and materials act as disjointness vetoes via
    # ``compatible()``.
    required_ops = frozenset(work.operations) - ANCILLARY_OPS
    groups = [RetrievalGroup('object', work.object)]
    groups.extend(RetrievalGroup('operation', op) for op in sorted(required_ops))
    groups.extend(RetrievalGroup('material', m) for m in sorted(work.materials))
    return RetrievalPlan(
        tuple(groups),
        query_ops=required_ops,
        query_materials=frozenset(work.materials),
        query_residuals=residuals,
        query_spec_values=spec_values,
        line_text=line_text,
    )


def quotation_text(item: Any) -> str:
    names = item.descriptions or {}
    bg = names.get('bg') if isinstance(names, dict) else None
    return str(bg).strip() if bg is not None and str(bg).strip() else str(item.description or '').strip()


def signature_metadata(item: Any) -> dict[str, Any]:
    quote = quotation_text(item)
    meta = item.metadata_ or {}
    context = meta.get('work_context') if isinstance(meta, dict) else None
    parents = [name for name in context if isinstance(name, str)] if isinstance(context, list) else []
    signature: dict[str, Any] = work_metadata(effective_work(quote, parents))
    signature['retrieval_index_version'] = SIGNATURE_INDEX_VERSION
    signature['index_source_description'] = quote
    signature['index_work_context'] = context
    return signature


_ST_WORD_RE = re.compile(r"\w+", re.U)
_ST_MIN_TERM = 3
_ST_MAX_TERMS = 64


def search_text_terms(desc: str, work: dict[str, Any]) -> str:
    """Lexical surface index for a corpus row - the seed-side ``match.search_text``.

    Folded surface forms + stems + concept bucket ids, deduplicated. Learned
    rows (OPR/CONF written at runtime) must mint the same index the seed
    enricher writes, or they are invisible to the lexical retrieval channel.
    """
    from app.modules.cost_match.bulgarian import deabbreviate
    from app.modules.cost_match.matcher import _STOPWORDS, _stem, canonical_tokens, normalize_text

    desc = deabbreviate(desc or "")
    terms: dict[str, None] = {}
    for word in _ST_WORD_RE.findall(desc):
        if word.isdecimal():
            continue
        low = word.lower()
        folded = normalize_text(word)
        if len(word) >= _ST_MIN_TERM and folded not in _STOPWORDS:
            terms.setdefault(low, None)
            if folded and folded != low:
                terms.setdefault(folded, None)
            stem = _stem(folded or low)
            if len(stem) >= 4 and stem not in (low, folded):
                terms.setdefault(stem, None)
        elif len(word) == 2 and folded not in _STOPWORDS and any(c.isalpha() for c in word) and (
            any(c.isdigit() for c in word) or word.isupper()
        ):
            terms.setdefault(word, None)
    # Concept bucket ids (language-neutral): the query side emits these via
    # canonical_tokens, but a Bulgarian description never contains them
    # literally - search_text is what lets them hit.
    for token in canonical_tokens(desc):
        if len(token) >= 2 and not token.isdecimal():
            terms.setdefault(token, None)
    for key in ("object", "definition_id", "scope"):
        if work.get(key):
            terms.setdefault(str(work[key]), None)
    for key in ("operations", "materials", "locations", "residual_terms"):
        for value in work.get(key) or ():
            terms.setdefault(str(value), None)
    return " ".join(list(terms)[:_ST_MAX_TERMS])


def signature_for_text(description: str, parents: list[str] | None = None) -> dict[str, Any]:
    """A signature dict for a row that is not loaded yet (learned writes).

    Same contract ``signature_metadata`` produces for an ORM row whose
    ``descriptions['bg']`` is empty: ``index_source_description`` is the bare
    description and ``index_work_context`` must equal what the caller stores
    in ``metadata.work_context`` - ``None`` when there is no context, the
    parent list otherwise - or ``sql_current_signature`` flags the row stale
    and it waits for a refresh tick before BG retrieval can see it.
    """
    signature: dict[str, Any] = work_metadata(effective_work(description.strip(), parents or []))
    signature['retrieval_index_version'] = SIGNATURE_INDEX_VERSION
    signature['index_source_description'] = description.strip()
    signature['index_work_context'] = parents or None
    return signature


def sql_description(model: Any) -> Any:
    from sqlalchemy import func

    return func.coalesce(func.nullif(func.btrim(model.descriptions['bg'].as_string(), DESCRIPTION_WHITESPACE), ''),
                         func.btrim(model.description, DESCRIPTION_WHITESPACE), '')


def sql_current_signature(model: Any) -> Any:
    from sqlalchemy import and_, cast, func, literal
    from sqlalchemy.dialects.postgresql import JSONB

    signature = model.metadata_['canonical_work']
    empty_context = cast(literal('null'), JSONB)
    return and_(
        signature['retrieval_index_version'].as_integer() == SIGNATURE_INDEX_VERSION,
        signature['catalog_digest'].as_string() == catalog_digest(),
        signature['index_source_description'].as_string() == sql_description(model),
        func.coalesce(cast(signature['index_work_context'], JSONB), empty_context)
        == func.coalesce(cast(model.metadata_['work_context'], JSONB), empty_context),
    )


def spec_leaf_strings(node: Any) -> set[str]:
    """Every string leaf under a signature ``specs`` tree.

    Mirrors the predicate's ``$.** ? (@ == "term")`` walk: SQL/JSON ``==``
    against a quoted literal only ever matches JSON strings, so numbers,
    booleans and nulls do not count as term hits.
    """
    found: set[str] = set()
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
        elif isinstance(cur, str):
            found.add(cur)
    return found


class ScopeSignatureIndex:
    """One corpus scope's signatures held in memory for a match run.

    ``find_candidates`` used to evaluate the recall predicate as JSONB
    clauses per scored line - a full scan of ``oe_costs_item`` per line
    (~seconds each on a 90k-row base, and growing with every learned
    row). The same evaluation over a once-fetched snapshot is a handful
    of dictionary lookups, and a run reads a snapshot anyway. Only
    recall lives here: hydrated rows still pass
    ``plan.compatible_signature`` in the repository, so the returned id
    set is the SQL predicate's cohort - verbatim twins ride the
    signature-free escape exactly as ``or_(gated, folded == ...)`` did.
    """

    __slots__ = ('_rows', '_works', '_texts', '_codes', '_by_object', '_by_op', '_by_term', '_by_text', '_by_code')

    def __init__(self) -> None:
        # row slot i: (item_id, signature object or None, signature current)
        self._rows: list[tuple[Any, str | None, bool]] = []
        self._works: list[dict[str, Any]] = []
        self._texts: list[str] = []
        self._codes: list[str] = []
        self._by_object: dict[str, set[int]] = {}
        self._by_op: dict[str, set[int]] = {}
        self._by_term: dict[str, set[int]] = {}
        self._by_text: dict[str, set[int]] = {}
        # folded code -> row slots, so find_by_code answers from the snapshot
        # instead of one SQL round-trip per scored line.
        self._by_code: dict[str, list[int]] = {}

    def add(self, item_id: Any, work: Any, folded_text: str, current: bool, code: Any = None) -> None:
        work = work if isinstance(work, dict) else {}
        obj = work.get('object')
        obj = obj if isinstance(obj, str) else None
        i = len(self._rows)
        self._rows.append((item_id, obj, current))
        # Only object/operations/materials are read downstream (the bool()
        # gate in candidate_ids + RetrievalPlan.compatible ops/materials
        # vetoes; terms ride _by_term/_by_op postings). The full signature
        # dict was ~0.5GB of the corpus's ONE allowed RAM copy at 196k rows.
        # An empty work stays falsy so unsigned rows keep filtering out.
        if work:
            self._works.append({
                'object': work.get('object'),
                'operations': work.get('operations') or (),
                'materials': work.get('materials') or (),
            })
        else:
            self._works.append({})
        self._texts.append(folded_text)
        ck = str(code).strip().lower() if code else ''
        self._codes.append(ck)
        if obj is not None:
            self._by_object.setdefault(obj, set()).add(i)
        for op in (work.get('operations') or ()):
            if isinstance(op, str):
                self._by_op.setdefault(op, set()).add(i)
        spec_terms = spec_leaf_strings(work.get('specs'))
        for st in list(spec_terms):
            if 'x' in st:
                for part in st.split('x'):
                    if part.isdigit():
                        spec_terms.add(part)
        terms = (
            {t for t in (work.get('residual_terms') or []) if isinstance(t, str)}
            | {t for t in (work.get('materials') or []) if isinstance(t, str)}
            | spec_terms
        )
        for term in terms:
            self._by_term.setdefault(term, set()).add(i)
        if folded_text:
            self._by_text.setdefault(folded_text, set()).add(i)
        if ck:
            self._by_code.setdefault(ck, []).append(i)

    def candidate_ids(self, plan: RetrievalPlan) -> set[Any]:
        if plan.blocked_reason:
            return set()
        if plan.exact_text is not None:
            idx = self._by_text.get(fold_confusables(plan.exact_text), ())
            return {self._rows[i][0] for i in idx}
        counts: dict[int, float] = {}
        expanded_specs = set(plan.query_spec_values)
        for sv in list(expanded_specs):
            if 'x' in sv:
                for part in sv.split('x'):
                    if part.isdigit():
                        expanded_specs.add(part)
        for term in expanded_specs:
            for i in self._by_term.get(term, ()):
                counts[i] = counts.get(i, 0.0) + 3.0
        for op in plan.query_ops:
            for i in self._by_op.get(op, ()):
                counts[i] = counts.get(i, 0.0) + 2.0
        for term in plan.query_materials:
            for i in self._by_term.get(term, ()):
                counts[i] = counts.get(i, 0.0) + 2.0
        for term in plan.query_residuals:
            for i in self._by_term.get(term, ()):
                counts[i] = counts.get(i, 0.0) + 1.0
        for sv in expanded_specs:
            if sv.isdigit():
                iv = int(sv)
                for adj in (str(iv - 1), str(iv + 1), str(iv - 2), str(iv + 2)):
                    for i in self._by_term.get(adj, ()):
                        counts[i] = counts.get(i, 0.0) + 0.25
        need = 2 if len(plan.query_residuals) > 1 else 1
        hits = {i for i, c in counts.items() if c >= need}
        required = plan.requirements()
        exact_hits = set(self._by_text.get(fold_confusables(plan.line_text or ''), set()))
        if 'object' in required:
            obj_set = self._by_object.get(required['object'], set())
            # When counts already found >= 24 term-matching rows inside this object,
            # intersect with counts instead of scanning all 8,000 rows of the object family!
            obj_term_hits = {i for i in counts if i in obj_set}
            if len(obj_term_hits) >= 24:
                ids = obj_term_hits | {i for i in hits if self._rows[i][1] is None}
            elif len(obj_set) > 400 and len(obj_term_hits) >= 8:
                ids = obj_term_hits | {i for i in hits if self._rows[i][1] is None}
            else:
                ids = set(obj_set) | {i for i in hits if self._rows[i][1] is None}
        else:
            ids = hits
        works = self._works
        rows = self._rows
        codes = self._codes
        ids = {
            i
            for i in ids
            if bool(works[i])
            and plan.compatible_signature(works[i])
        }
        ids |= exact_hits
        if len(ids) > 80:
            ranked = sorted(
                ids,
                key=lambda i: (
                    0 if i in exact_hits else 1,
                    -counts.get(i, 0),
                    codes[i],
                    i,
                ),
            )
            texts = self._texts
            picked: set[int] = set(exact_hits)
            text_seen: dict[str, int] = {}
            for i in ranked:
                if len(picked) >= 80:
                    break
                t = texts[i]
                cnt = text_seen.get(t, 0)
                if cnt >= 5 and i not in exact_hits:
                    continue
                text_seen[t] = cnt + 1
                picked.add(i)
            ids = picked
        return {rows[i][0] for i in ids}

    def item_id_for_code(self, code: str) -> Any | None:
        """The item carrying ``code``, or None - mirrors the SQL
        ``lower(translate(code)) = lower(input)`` lookup: Python's lower()
        folds Cyrillic capitals the C-locale column can't."""
        idx = self._by_code.get((code or '').strip().lower())
        if not idx:
            return None
        return self._rows[min(idx)][0]
