# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Cost item data access layer.

All database queries for cost items live here.
No business logic - pure data access.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import String, and_, case, cast, func, literal, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.util import identity_key
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.sql.expression import ColumnElement

from app.modules.costs.hazards import hazard_sql_flag, hazards_in, query_names_a_hazard
from app.modules.costs.models import CostItem
from app.modules.costs.schemas import UNSPECIFIED_CATEGORY

# ── Classification-path helpers ──────────────────────────────────────────────
#
# CWICR rows store classification as a JSON map with four logical depths:
#   collection > department > section > subsection
# We expose these as a slash-delimited path so the UI can drive a single
# breadcrumb / tree picker and the backend can prefix-match at any depth.

_CLASSIFICATION_DEPTHS: tuple[str, ...] = (
    "collection",
    "department",
    "section",
    "subsection",
)


from app.core.sql_json import json_path_text


def _split_classification_path(path: str) -> list[str | None]:
    """Split a slash-delimited prefix path into per-depth filters.

    Empty path → empty list (no filter).
    Empty segments in the middle (``"Buildings//Walls"``) → ``None`` for
    that depth, meaning "match anything at this depth".
    Trailing/leading slashes are stripped before splitting.
    Trailing depths that aren't in the path are unconstrained.
    """
    cleaned = path.strip().strip("/")
    if not cleaned:
        return []
    parts: list[str | None] = []
    for raw in cleaned.split("/"):
        seg = raw.strip()
        parts.append(seg if seg else None)
    # Drop trailing empty segments - they add no filter and would force
    # an unnecessary IS NOT NULL when the user just typed "X/".
    while parts and parts[-1] is None:
        parts.pop()
    # Cap at the four real depths; anything deeper is meaningless.
    return parts[: len(_CLASSIFICATION_DEPTHS)]


def _classification_expr(depth_key: str) -> Any:
    """Return a dialect-aware SQL expression that extracts classification[depth].

    Uses ``json_extract`` on SQLite and the ``->>`` operator on PostgreSQL,
    mirroring the existing ``category`` filter path so the same data
    behaves identically across dev (SQLite) and prod (Postgres).
    """
    from app.database import engine as _engine

    if "sqlite" in str(_engine.url):
        return json_path_text(CostItem.classification, f"$.{depth_key}")
    return CostItem.classification[depth_key].as_string()


def _classification_predicate(depth_key: str, segment: str) -> Any:
    """Return the WHERE predicate that selects one classification segment.

    ``UNSPECIFIED_CATEGORY`` is not a value any row carries. The tree mints
    it in Python for rows whose level is NULL, missing, empty or whitespace
    (see ``_norm`` in :meth:`CostRepository.get_category_tree`), so asking
    for it by equality matches nothing. That is how a node counting 4580
    rows could open onto "no cost items found": the count came from the
    coalescing side and the filter came from the literal side.

    Selecting those rows back has to ask the same question the tree asked,
    which is what this does. Every caller that turns a path segment into a
    filter must go through here rather than comparing the segment itself.
    """
    expr = _classification_expr(depth_key)
    if segment == UNSPECIFIED_CATEGORY:
        return or_(expr.is_(None), func.trim(expr) == "")
    return expr == segment


# ── Multilingual free-text search ────────────────────────────────────────────
#
# The main cost browser and its autocomplete route their ``q`` through the same
# forgiving, international matcher the Cost Explorer already ships, so an
# estimator who types the word they know - in any of the supported languages,
# with or without accents, singular or plural - still lands on the right priced
# work. Substring recall is preserved (the word the user typed is matched as an
# escaped ``ILIKE`` pattern), and cross-language synonyms are added on top.


def _escape_like(term: str) -> str:
    r"""Escape LIKE/ILIKE wildcards so a literal ``%`` / ``_`` stays literal.

    Without this a query of ``%`` becomes the pattern ``%%%`` and matches every
    row, and a ``_`` matches any single character. Mirrors the catalog and
    cost-explorer repositories; pair the escaped pattern with
    ``.ilike(pattern, escape="\\")``.
    """
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# The embedded cluster can run under the "C" collation, where lower() and
# ILIKE fold ASCII only - a lowercase Cyrillic query term then never reaches
# an all-caps catalogue row ("топлоизолация" vs "ТОПЛОИЗОЛАЦИЯ"). translate()
# folds each letter explicitly, with no collation involved; Latin stays
# untouched because ILIKE already folds ASCII under C.
_CYR_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁІЇЄҐ"
_CYR_LOWER = "абвгдежзийклмнопрстуфхцчшщъьюяёіїєґ"


def _folded(column: Any) -> Any:
    """``column`` with Cyrillic capitals folded to lowercase, collation-free."""
    from sqlalchemy import literal_column

    return func.translate(
        column,
        literal_column(f"'{_CYR_UPPER}'"),
        literal_column(f"'{_CYR_LOWER}'"),
    )


def region_scope_clause(region: str) -> ColumnElement[bool]:
    """Corpus region contract: the pinned region PLUS universal rows.

    Region-less rows are universal evidence by convention - operator-entered
    and learned prices are written with ``region=None`` precisely so every
    region's view admits them (``cost_match.repository._scoped`` documents
    and enforces the same contract for matching: exact tag, NULL,
    ``'Universal'``, and ``<region>_%`` sub-region tags). A strict
    ``region = X`` here would hide every learned price from the catalog UI
    while matching and AI grounding still see them.
    """
    return or_(
        CostItem.region == region,
        CostItem.region.is_(None),
        CostItem.region == "Universal",
        CostItem.region.like(f"{region}_%"),
    )


_ECHO_CATALOG_UNSET = object()


async def find_learned_echo(
    session: AsyncSession,
    *,
    source: str,
    description: str,
    unit: str | None,
    rate: Decimal | None,
    currency: str | None,
    catalog_id: Any = _ECHO_CATALOG_UNSET,
) -> CostItem | None:
    """An active learned row already carrying this exact evidence.

    ``CONF-``/``OPR-`` rows key on the position that birthed them, so
    identical wording on a second position would otherwise mint a sibling
    row per position - the corpus multiplication behind the catalogue
    flood. Same description+unit+rate+currency under one source is the same
    evidence and folds into the existing row; a *different* rate is a
    different claim and must stay separate - the spread between
    same-wording rows is what the review tier reads as
    ``corpus_price_disagreement``. Rate is a string column, so equality is
    decided in Python where ``Decimal`` is exact.
    """
    if rate is None:
        return None
    desc_key = " ".join((description or "").split()).lower()
    if not desc_key:
        return None
    # Description+rate equality is decided in Python: the stored desc is
    # case/whitespace-folded identically on both sides and ``rate`` is a
    # string column where only Decimal equality is honest. The SQL filter
    # narrows by source/unit/currency plus - on PostgreSQL - a normalized
    # description equality, so the scan is bounded BEFORE the LIMIT: a
    # 500-row cap over the bare unit/currency band (850+ rows for бр./EUR)
    # is an arbitrary slice and silently drops the twin.
    where = [
        CostItem.source == source,
        CostItem.is_active.is_(True),
        CostItem.unit == (unit or ""),
        CostItem.currency == (currency or ""),
    ]
    if catalog_id is not _ECHO_CATALOG_UNSET:
        where.append(
            CostItem.catalog_id.is_(None)
            if catalog_id is None
            else CostItem.catalog_id == catalog_id
        )
    if session.get_bind().dialect.name == "postgresql":
        # ``lower()`` alone is locale-bound (C locale never folds Cyrillic)
        # and ``_folded`` alone misses ASCII capitals - the pair reproduces
        # the Python key exactly.
        where.append(
            func.lower(
                func.trim(
                    func.regexp_replace(
                        _folded(CostItem.description), r"\s+", " ", "g"
                    )
                )
            )
            == desc_key
        )
    rows = (
        await session.scalars(select(CostItem).where(*where).limit(500))
    ).all()
    for row in rows:
        if " ".join((row.description or "").split()).lower() != desc_key:
            continue
        try:
            if Decimal(str(row.rate)) == rate:
                return row
        except (InvalidOperation, TypeError, ValueError):
            continue
    return None


async def supersede_learned_echoes(
    session: AsyncSession,
    *,
    description: str,
    unit: str | None,
    rate: Decimal | None,
    currency: str | None,
    keep_code: str,
    sources: tuple[str, ...] = ("estimate_confirmed", "operator_pricelist"),
) -> int:
    """Retire same-claim learned rows a fresh ruling just replaced.

    A learned row is a live claim "this wording prices at this rate". When a
    person rules again on the same wording+unit, every older echo is the
    claim this ruling supersedes - left active it keeps voting in the
    dispute cohort and re-asks the question the ruling just answered, which
    is why confirmed lines kept returning to review. Only the written row
    (``keep_code``) stays. Both learned sources retire together: an
    ``OPR-`` position echo at a rival price is the same claim the ruling
    replaced, and the ruling made now orders everything before it.
    Deactivation keeps the row and its provenance; the metadata records
    which ruling replaced it.
    """
    from datetime import date

    from app.modules.cost_match.matcher import unit_rate_factor
    from app.modules.costs.corpus_gate import declare_corpus_kill

    desc_key = " ".join((description or "").split()).lower()
    if not desc_key or rate is None:
        return 0
    await declare_corpus_kill(session, reason="ruling_supersede", basis=keep_code)
    where = [
        CostItem.source.in_(sources),
        CostItem.is_active.is_(True),
        CostItem.currency == (currency or ""),
        CostItem.code != keep_code,
    ]
    if session.get_bind().dialect.name == "postgresql":
        where.append(
            func.lower(
                func.trim(
                    func.regexp_replace(
                        _folded(CostItem.description), r"\s+", " ", "g"
                    )
                )
            )
            == desc_key
        )
    rows = (
        await session.scalars(select(CostItem).where(*where).limit(500))
    ).all()
    retired = 0
    for row in rows:
        if " ".join((row.description or "").split()).lower() != desc_key:
            continue
        factor = unit_rate_factor(row.unit, unit) if unit else None
        if factor != Decimal(1):
            # A differently-dimensioned row is another claim, not this
            # ruling's twin (м2 does not supersede м3).
            continue
        try:
            same_rate = Decimal(str(row.rate)) == rate
        except (InvalidOperation, TypeError, ValueError):
            same_rate = False
        if same_rate and row.source != "estimate_confirmed":
            # An authored declaration that already says the ruled rate is
            # primary evidence, not an echo - a fresh CONF mint folds its
            # weak twins but never erases the declaration itself.
            continue
        row.is_active = False
        meta = dict(row.metadata_ or {})
        meta["superseded_by"] = keep_code
        meta["superseded_at"] = date.today().isoformat()
        row.metadata_ = meta
        retired += 1
    return retired


def _variant_clauses(term: str) -> list[ColumnElement[bool]]:
    """OR-clauses matching one term's synonym/variant group on code+description."""
    from app.modules.cost_explorer import search as cost_search

    clauses: list[ColumnElement[bool]] = []
    for variant, whole_word in cost_search.match_terms(term):
        if whole_word:
            # Cross-language synonym: word-boundary regex so a short foreign
            # word cannot poison the result by hiding inside another word.
            # ``\y`` is ctype-dependent - under the embedded C locale Cyrillic
            # letters are not word characters and the anchor never fires.
            # An explicit character class is the same boundary on any locale.
            escaped = cost_search.boundary_pattern(variant.lower())
            rx = rf"(^|[^а-яёa-zA-Z0-9_]){escaped}([^а-яёa-zA-Z0-9_]|$)"
            clauses.append(_folded(CostItem.code).op("~*")(rx))
            clauses.append(_folded(CostItem.description).op("~*")(rx))
        else:
            # The user's own word / its folded and singular-plural forms:
            # matched as an escaped substring so partial typing still lands.
            pattern = f"%{_escape_like(variant.lower())}%"
            clauses.append(_folded(CostItem.code).ilike(pattern, escape="\\"))
            clauses.append(_folded(CostItem.description).ilike(pattern, escape="\\"))
    return clauses


# Edge punctuation glued onto a query token ("A4,", "(ф200)", "h=",
# "открито-" - a word glued to its range dash) must never reach the LIKE
# pattern as a literal - a trailing comma or dash is exactly the kind of
# junk that used to turn a hit into a miss. Interior hyphens stay
# ("винто-гайка" keeps its hyphen; only the edges strip).
_QUERY_EDGE_PUNCT = ",.;:!?()[]{}<>\"'«»„“”=+*/\\|~`@#^&-"

# Digit/symbol-bearing tokens are the discriminators of a bill line - kept in
# sync with ``cost_match.repository._SPEC_TOKEN_RE`` (defined there; importing
# it would be circular since that module imports this one).
_SPEC_TOKEN_RE = re.compile(r"[\d°%№]|ф\d|pn\d|dn\d", re.IGNORECASE)

# Bare unit words carry no identity - "см" / "m2" alone match most of the
# catalogue - so they classify as spec refiners alongside digit-bearing
# tokens ("ф200", "SN8", "40cm", "A4", "C30/37") rather than required words.
_UNIT_TOKENS = frozenset(
    {
        "см", "мм", "м2", "м3", "квм", "кубм", "кг", "гр", "тн", "лт", "л",
        "мл", "кв", "квт", "квч", "мпа", "бр",
        "cm", "mm", "m2", "m3", "kg", "kw", "kwh", "mpa", "pcs", "pc",
    }
)

# Words that label the number after them rather than the work itself. They
# only become spec tokens when a spec token actually follows - "модел A4"
# drops both, but "модел" in front of a plain noun stays identity because it
# may be part of the work name ("модел на сграда").
_SPEC_MARKERS = frozenset(
    {
        "модел", "модела", "тип", "типа", "размер", "размери", "клас",
        "класа", "серия", "марка", "марки", "номер", "артикул", "височина",
        "дължина", "ширина", "широчина", "дебелина", "диаметър", "диаметра",
        "дълбочина", "обем", "тегло",
        "model", "type", "size", "class", "series", "brand", "article",
        "height", "width", "length", "depth", "thickness", "diameter",
        "weight", "volume", "dim", "dn", "od", "pn", "sn",
    }
)


def _query_tokens(query: str) -> list[str]:
    """Split a free-text query into punctuation-stripped, word-bearing tokens.

    Intra-word dots split too: a fused abbreviation-compound
    ("метал.конструкция", "дост.и") is the corpus's "метал конструкция" /
    "доставка и монтаж" - the fused literal could never ILIKE-match the row
    the bill actually means (measured: 0 rows fused vs the stored twin found
    when split). Decimal/KSO specs ("07.910", "0.25") split into spec-class
    pieces that refine ranking without gating recall.
    """
    out: list[str] = []
    for tok in (query or "").split():
        for piece in tok.split("."):
            t = piece.strip(_QUERY_EDGE_PUNCT)
            if t and re.search(r"\w", t):
                out.append(t)
    return out


# Operation abbreviations the canonical de-abbreviation table does not
# expand (``дем.`` = демонтаж is standard BOQ compression; no common BG
# object word starts ``дем``). ``дост``/``монт`` need no entry here -
# ``deabbreviate`` already rewrites the bare stems to ``доставка``/``монтаж``.
_OP_TOKEN_ABBREV = frozenset({"дем"})


def _is_op_token(low: str) -> bool:
    """True when a query word names the WORK done on the object, not the
    object - and may therefore never gate recall.

    The bill line "Дост.и монт. дюза Magna ..." asks for the row that
    prices the object "дюза Magna ..."; requiring ``дост``/``монт`` as
    literals gates that row out because the catalogue describes objects,
    not the delivery/install operations wrapped around them (measured on
    live :25432, 2026-11-03: the op-worded query returned 0 of 254,307
    while the object-only wording returned the exact stored twin). Ops are
    detected through the canonical vocabulary the signature machine uses:
    ``deabbreviate`` unfolds the abbreviation first ("дост" -> "доставка",
    "монт" -> "монтаж"), then the operations-concept patterns plus the
    canonical supply word's ``достав`` stem fire. A word that ALSO names a
    priced object ("съединител", "грунд", "армировка") keeps gating -
    object wins over op; mis-classifying it would flood recall.
    """
    if low in _OP_TOKEN_ABBREV:
        return True
    from app.modules.cost_match.bulgarian import (
        _ANY_OBJECT_RE,
        _ANY_OP_RE,
        deabbreviate,
    )

    # The token split ate the abbreviation dot - re-supply it for the check:
    # ``deabbreviate`` only runs the dotted rules when a '.' is present, and
    # "дост"/"монт" carried exactly that marker in the query text.
    for cand in {deabbreviate(low), deabbreviate(low + ".")}:
        expanded = cand.rstrip(".")
        if expanded.startswith("достав") or _ANY_OP_RE.search(expanded):
            if not _ANY_OBJECT_RE.search(expanded):
                return True
    return False


def _token_roles(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Partition query tokens into ``(identity, spec)``.

    Function words and bare single letters ("и", "на", "с", "h", "d") are
    noise - they drop out entirely instead of becoming vacuous ``%x%``
    clauses. Operation words ("доставка", "монтаж", "изкоп", "полагане" and
    their abbreviations) name the work done on the object, not the object -
    they drop out too: a catalogue row prices the object and need not carry
    the op wrapped around it, so an op token can only veto the right row.
    Digit/symbol-bearing tokens and bare units are specs: they refine
    which row fits but must not gate recall, because a catalogue row carrying
    no spec ("стартово блокче") is still the right answer to a spec-laden
    bill line ("стартово блокче модел A4, h = 40cm") - it just cannot confirm
    the size. Everything else is an identity token and stays required.
    """
    from app.modules.cost_match.matcher import _STOPWORDS

    def _is_spec(tok: str) -> bool:
        low = tok.lower()
        return bool(_SPEC_TOKEN_RE.search(low)) or low in _UNIT_TOKENS

    identity: list[str] = []
    spec: list[str] = []
    for i, tok in enumerate(tokens):
        low = tok.lower()
        if low in _STOPWORDS or (len(low) == 1 and not low.isdigit()):
            continue
        if _is_op_token(low):
            continue
        spec_token = _is_spec(tok) or (
            low in _SPEC_MARKERS
            and i + 1 < len(tokens)
            and _is_spec(tokens[i + 1])
        )
        (spec if spec_token else identity).append(tok)
    return identity, spec


def _identity_token_groups(query: str) -> list[ColumnElement[bool]]:
    """Per-token AND-groups over the query's identity words only."""
    identity, _spec = _token_roles(_query_tokens(query))
    return [or_(*group) for tok in identity if (group := _variant_clauses(tok))]


def _strict_required_tokens(query: str) -> list[str]:
    """The browse funnel's AND set: identity + spec tokens.

    Ops and function words never reach it (they name the work, not the
    object); specs keep gating here unlike ``synonym_text_predicate``
    because the browse law is "every typed content word narrows". A query
    made only of ops/noise ("монтаж") falls back to its own tokens so the
    word the user typed still searches instead of matching everything.
    """
    tokens = _query_tokens(query)
    identity, spec = _token_roles(tokens)
    return [*identity, *spec] or tokens


# Spelling families a spec token must tolerate in the strict browse gate.
# The corpus's own sanitization (``fix_latin_cyrillic``: Latin lookalikes
# folded to Cyrillic at ingest, case preserved) plus harvest diversity
# mean the same spec surfaces under many byte spellings: "5x2,5мм2" also
# arrives as "5х2,5мм2" (Cyrillic х), "5x25mm2" (Latin mm, no decimal
# separator), "5х2.5мм²" (dot + superscript). A literal ``%5x2,5мм2%``
# ILIKE gate matched NONE of them - measured: СВТ alone -> 3055 rows,
# "+5x2" -> 43, "+5x2,5мм2" -> 0 on live :25432 even though the corpus
# holds the cable rows the bill means. The gate compares spec
# *spellings*, not spec semantics: each character position maps to its
# confusable class so one typed spec narrows on the family, not the
# bytes.
_SPEC_CHAR_CLASSES: dict[str, str] = {
    # decimal separator: comma or dot, and OPTIONAL - "5x25mm2" drops it
    ",": "[,.]?", ".": "[,.]?",
    # multiplication sign: Latin x, Cyrillic х, Unicode ×
    "x": "[xх×]", "х": "[xх×]",
    # superscript digits as used in unit tokens (мм² / м³)
    "2": "[2²]", "3": "[3³]",
    # Latin <-> Cyrillic homoglyphs the ingest sanitizer folds
    "м": "[мm]", "m": "[мm]",
    "с": "[сc]", "c": "[сc]",
    "а": "[аa]", "a": "[аa]",
    "е": "[еe]", "e": "[еe]",
    "о": "[оo]", "o": "[оo]",
    "р": "[рp]", "p": "[рp]",
    "н": "[нh]", "h": "[нh]",
    "в": "[вb]", "b": "[вb]",
    "т": "[тt]", "t": "[тt]",
    "к": "[кk]", "k": "[кk]",
    "у": "[уy]", "y": "[уy]",
    "д": "[дd]", "d": "[дd]",
    "з": "[зs]", "s": "[зs]",
    # diameter sign spellings
    "ф": "[фøØ]", "ø": "[фøØ]",
}


def _spec_gate_pattern(tok: str) -> str:
    """Regex matching a spec token's whole spelling family.

    Each character maps to its confusable class from
    ``_SPEC_CHAR_CLASSES`` (unknown chars pass through escaped), so the
    typed ``5x2,5мм2`` becomes ``5[xх×]2[,.]?5[мm][мm][2²]`` - matching
    ``5х2,5мм2``, ``5x25mm2``, ``5Х2.5мм²`` and their case variants
    under ``~*``. Positions stay glued exactly where the token has them,
    so ``5x2,5мм2`` cannot suddenly match ``5x2.50`` (the optional
    separator still requires the digits the token carries).
    """
    parts: list[str] = []
    for ch in tok:
        cls = _SPEC_CHAR_CLASSES.get(ch.lower())
        parts.append(cls if cls is not None else re.escape(ch))
    return "".join(parts)


def _spec_gate_clause(tok: str) -> ColumnElement[bool]:
    """OR-clause for one spec token: spelling-family regex on code+description."""
    rx = _spec_gate_pattern(tok)
    return or_(
        _folded(CostItem.description).op("~*")(rx),
        _folded(CostItem.code).op("~*")(rx),
    )


def _identity_variants(tok: str) -> list[str]:
    """Surface forms an identity word legitimately takes in stored rows.

    The strict funnel gated on the typed bytes, so a BOQ spelling
    ``разрушавене`` found none of the corpus's ``разрушаване`` rows
    (measured: 0 rows literal, 219 for the family). Each required word
    gates on its stem family instead: the token itself, the vocabulary
    layer's folded stem when it keeps >=4 chars, and a 2-shorter family
    prefix when the stem is long enough to stay discriminative. Splits
    that are NOT inflections (``плочи`` vs ``плочници`` are different
    words, not forms of one lemma) stay distinct; honest absence still
    zeroes and the relax ladder at the call site owns that case.
    """
    from app.modules.cost_match.matcher import _stem

    low = tok.lower()
    out = {low}
    stem = _stem(low)
    if stem and stem != low and len(stem) >= 4:
        out.add(stem)
        if len(stem) >= 6:
            out.add(stem[:-2])
    return sorted(out, key=len, reverse=True)


def _identity_gate_clause(tok: str) -> ColumnElement[bool]:
    """AND-term for one identity word over its inflection family."""
    clauses: list[ColumnElement[bool]] = []
    for variant in _identity_variants(tok):
        pattern = f"%{_escape_like(variant)}%"
        clauses.append(_folded(CostItem.code).ilike(pattern, escape="\\"))
        clauses.append(_folded(CostItem.description).ilike(pattern, escape="\\"))
    return or_(*clauses)


def synonym_text_predicate(query: str) -> ColumnElement[bool] | None:
    """Build a multilingual, accent-folding free-text filter for the cost browser.

    Routes ``query`` through the shared construction-vocabulary matcher
    (:func:`app.modules.cost_explorer.search.match_terms`) so a single-word
    search for ``rebar`` also reaches ``reinforcement`` / ``Bewehrung`` /
    ``armatura``, ``beton`` reaches ``concrete``, and an accent-free
    ``hormigon`` still reaches the accented row. The word the user typed is
    matched as an escaped substring (``ILIKE``) so partial typing keeps landing;
    the machine-injected cross-language synonyms are matched on word boundaries
    (PostgreSQL ``~*``) so a short foreign word cannot hide inside an unrelated
    word (French ``porte`` inside "supported"). LIKE wildcards in the term are
    escaped, so a literal ``%`` / ``_`` matches literally instead of returning
    the whole catalogue.

    Args:
        query: The raw free-text search string.

    Returns:
        An ``OR`` predicate over ``code`` and ``description``, or ``None`` when
        the query is blank so the caller can skip the text filter entirely.
    """
    if not query or not query.strip():
        return None

    # Multi-word queries AND the *identity* tokens - each must appear, in any
    # order, through its own synonym/variant group. Function words drop out
    # completely ("зидария с d=8см" vs stored "зидария d=8 см" is the case
    # that started this). Spec tokens (digits, sizes, model markers, bare
    # units) do NOT gate: the bill line "стартово блокче модел A4, h = 40cm"
    # still reaches the catalogue row "стартово блокче" that carries no spec,
    # instead of returning empty. Specs vote in ranking, not recall. A query
    # that is ONLY specs keeps the strict AND (otherwise "ф200" alone would
    # OR into every diameter row in the base). The whole-query variant set
    # stays OR'd on top so a multi-word abbreviation key still expands to its
    # spelled-out phrases.
    tokens = _query_tokens(query)
    if len(tokens) <= 1:
        clauses = _variant_clauses(query)
        return or_(*clauses) if clauses else None
    identity, spec = _token_roles(tokens)
    required = identity if identity else spec
    token_groups = [or_(*group) for tok in required if (group := _variant_clauses(tok))]
    token_pred = and_(*token_groups) if token_groups else None
    phrase_clauses = _variant_clauses(query)
    clauses = [c for c in (token_pred, *phrase_clauses) if c is not None]
    return or_(*clauses) if clauses else None


# ── Fuzzy (trigram) search availability ──────────────────────────────────────
#
# Fuzzy, ranked cost search uses PostgreSQL's pg_trgm extension
# (``similarity`` / ``word_similarity``). The extension has to be
# ``CREATE EXTENSION``-installed on the connected database, which is not
# guaranteed: the embedded runtime builds its schema via ``create_all`` (not the
# Alembic migration that installs pg_trgm), and a locked-down managed cluster may
# refuse ``CREATE EXTENSION``. So availability is probed at query time and the
# search transparently falls back to the plain ILIKE path when pg_trgm is absent.
#
# Probing on every request would add a round-trip, so the result is cached for
# the process. ``reset_trgm_probe`` clears the cache - used by tests that toggle
# the extension, and available to call after an operator installs pg_trgm on a
# running cluster (otherwise a restart is needed to pick it up).
_TRGM_AVAILABLE: bool | None = None

#: word_similarity / similarity cutoff for the fuzzy recall arm. 0.3 mirrors
#: pg_trgm's own default ``similarity_threshold`` - permissive enough to catch a
#: single-character typo while still rejecting unrelated rows.
_FUZZY_SIMILARITY_THRESHOLD = 0.3


async def pg_trgm_available(session: AsyncSession) -> bool:
    """Return True when the pg_trgm extension is installed on the bound database.

    The check is a cheap system-catalogue lookup (``pg_extension``) whose result
    is cached for the process after the first call. Returns False for any
    non-PostgreSQL bind and for any error, so a caller can treat False as
    "use the ILIKE fallback".
    """
    global _TRGM_AVAILABLE
    if _TRGM_AVAILABLE is not None:
        return _TRGM_AVAILABLE
    bind = session.bind
    dialect = bind.dialect.name if bind is not None else ""
    if dialect != "postgresql":
        _TRGM_AVAILABLE = False
        return _TRGM_AVAILABLE
    try:
        result = await session.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'"))
        _TRGM_AVAILABLE = result.first() is not None
    except Exception:
        # A permission error or a backend without the catalogue row: treat as
        # unavailable and fall back to ILIKE rather than surfacing an error.
        _TRGM_AVAILABLE = False
    return _TRGM_AVAILABLE


def reset_trgm_probe() -> None:
    """Clear the cached pg_trgm probe so the next call re-checks the database."""
    global _TRGM_AVAILABLE
    _TRGM_AVAILABLE = None


# ── Python-side closest-text scoring (2026-10-29) ──────────────────────
# The embedded cluster (pixeltable pgserver) ships no pg_trgm contrib
# files, so ``similarity``/``word_similarity`` cannot exist on it. These
# helpers reproduce the same ordering law in Python over the bounded
# candidate window: exact match > prefix match > trigram similarity.


def _trigrams(s: str) -> set[str]:
    """PostgreSQL-style padded character trigrams of a folded string."""
    pad = f"  {s} "
    if len(pad) < 3:
        return {pad} if pad else set()
    return {pad[i:i + 3] for i in range(len(pad) - 2)}


def _trgm_sim(a: set[str], b: set[str]) -> float:
    """Jaccard similarity over trigram sets, matching pg_trgm's formula."""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / (len(a) + len(b) - inter)


def _closest_text_score(q_norm: str, code: str | None, desc: str | None) -> float:
    """``tier + similarity`` for a row, computed without pg_trgm.

    ``tier`` is 3.0 on an exact code/description match, 2.0 on a prefix
    match, 1.0 otherwise - the same tiers ``_fuzzy_score_expr`` encodes.
    ``similarity`` is the best trigram Jaccard of the query against the
    whole description, the code, or any single word / query-length word
    window inside the description (the ``word_similarity`` counterpart:
    "how close does the query come to something this row says").
    """
    if not q_norm:
        return 1.0
    code_norm = (code or "").strip().casefold()
    desc_norm = (desc or "").strip().casefold()
    if q_norm == code_norm or q_norm == desc_norm:
        tier = 3.0
    elif code_norm.startswith(q_norm) or desc_norm.startswith(q_norm):
        tier = 2.0
    else:
        tier = 1.0
    qt = _trigrams(q_norm)
    sim = max(
        _trgm_sim(qt, _trigrams(desc_norm)),
        _trgm_sim(qt, _trigrams(code_norm)),
    )
    q_words = q_norm.split()
    span = max(1, len(q_words))
    words = desc_norm.split()
    for i in range(len(words)):
        word_sim = _trgm_sim(qt, _trigrams(words[i]))
        if word_sim > sim:
            sim = word_sim
        if span > 1 and i + span <= len(words):
            win = " ".join(words[i:i + span])
            win_sim = _trgm_sim(qt, _trigrams(win))
            if win_sim > sim:
                sim = win_sim
    return tier + sim


class CostItemRepository:
    """Data access for CostItem model."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, item_id: str | uuid.UUID) -> CostItem | None:
        """Get cost item by ID.

        ``CostItem.id`` is a varchar PK (mpg-<sha256> corpus ids alongside
        legacy UUIDs), so this accepts a plain string - ``session.get``
        matches the column verbatim either way."""
        return await self.session.get(CostItem, str(item_id))

    async def get_by_code(self, code: str, region: str | None = None) -> CostItem | None:
        """Get cost item by code and optional region.

        The DB unique constraint is on (code, region), so the same code can
        exist for different regions.  When *region* is None the query matches
        rows where region IS NULL.
        """
        stmt = select(CostItem).where(CostItem.code == code)
        if region is None:
            stmt = stmt.where(CostItem.region.is_(None))
        else:
            stmt = stmt.where(CostItem.region == region)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_codes(self, codes: list[str]) -> list[CostItem]:
        """Get multiple cost items by their codes."""
        if not codes:
            return []
        stmt = select(CostItem).where(CostItem.code.in_(codes))
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def create(self, item: CostItem) -> CostItem:
        """Insert a new cost item.

        The caller arms the corpus write gate (BUGHUNT F23, 2026-11-24): this method used to
        arm it itself, so ANY caller wrote the corpus without deciding to. A caller that forgets
        now fails loudly at the DB gate trigger instead of writing silently. The sanctioned
        callers (costs/service.py create/update/delete/bulk_import) arm first.
        """
        self.session.add(item)
        await self.session.flush()
        return item

    async def update_fields(self, item_id: uuid.UUID, **fields: object) -> None:
        """Update specific fields on a cost item.

        The caller arms the corpus write gate (BUGHUNT F23, 2026-11-24): this method used to
        arm it itself, so ANY caller wrote the corpus without deciding to. A caller that forgets
        now fails loudly at the DB gate trigger instead of writing silently. The sanctioned
        callers (costs/service.py create/update/delete/bulk_import) arm first.
        """
        stmt = update(CostItem).where(CostItem.id == item_id).values(**fields)
        await self.session.execute(stmt)
        await self.session.flush()
        # Expire cached ORM instances so the next get_by_id re-reads from DB
        instance = self.session.identity_map.get(identity_key(CostItem, item_id))
        if instance is None:
            return
        computed = [name for name, value in fields.items() if isinstance(value, ClauseElement)]
        for name, value in fields.items():
            if name not in computed:
                set_committed_value(instance, name, value)
        if computed:
            self.session.expire(instance, computed)

    async def bulk_create(self, items: list[CostItem]) -> list[CostItem]:
        """Insert multiple cost items at once.

        The caller arms the corpus write gate (BUGHUNT F23, 2026-11-24): this method used to
        arm it itself, so ANY caller wrote the corpus without deciding to. A caller that forgets
        now fails loudly at the DB gate trigger instead of writing silently. The sanctioned
        callers (costs/service.py create/update/delete/bulk_import) arm first.
        """
        self.session.add_all(items)
        await self.session.flush()
        return items

    async def search(
        self,
        *,
        q: str | None = None,
        name: str | None = None,
        description: str | None = None,
        unit: str | None = None,
        source: str | None = None,
        region: str | None = None,
        category: str | None = None,
        work_domain: str | None = None,
        classification_path: str | None = None,
        catalog_id: uuid.UUID | None = None,
        min_rate: Decimal | float | None = None,
        max_rate: Decimal | float | None = None,
        offset: int = 0,
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
        skip_count: bool = False,
        fuzzy: bool = True,
        strict_q_tokens: bool = False,
    ) -> tuple[list[CostItem], int | None, bool]:
        """Advanced search with multiple filters and keyset pagination.

        Args:
            q: Text search on code OR description (canonical free-text param).
                Routed through the shared multilingual construction-vocabulary
                matcher (:func:`synonym_text_predicate`), so a single-word query
                like ``rebar`` also finds ``reinforcement`` / ``Bewehrung`` /
                ``armatura`` and ``beton`` finds ``concrete``. The word the user
                typed still matches as an escaped ``ILIKE`` substring so partial
                typing keeps landing; cross-language synonyms are matched on word
                boundaries. Always returns at least the substring matches; the
                vector layer is a best-effort re-ranker on top, never the only
                source of recall.
            name: Substring filter against ``code`` only. CostItem rows
                have no separate ``name`` column - ``code`` is the catalog
                identifier clients call "name", so this aliases there.
            description: Substring filter against ``description`` only.
                AND-combined with ``q`` and ``name`` so callers can
                narrow further on a long description.
            unit: Filter by unit (exact match).
            source: Filter by source (exact match).
            region: Filter by region (exact match, e.g. "DE_BERLIN").
            category: Filter by classification.collection value (exact match).
            classification_path: Slash-delimited prefix path
                (collection/department/section/subsection). Empty middle
                segments act as wildcards. AND-combined with all other
                filters.
            catalog_id: Filter to items belonging to one user-owned cost
                catalog (exact match on ``CostItem.catalog_id``).
            min_rate: Minimum rate (inclusive). Compares as float via CAST.
            max_rate: Maximum rate (inclusive). Compares as float via CAST.
            offset: Number of items to skip (ignored when *cursor* is set).
            limit: Maximum number of items to return.
            cursor: Decoded ``(code, id_str)`` tuple from a previous page.
                When supplied, results resume strictly after that pair on
                the ``(code ASC, id ASC)`` ordering.
            skip_count: When True, the total-count query is skipped and
                the second tuple element is ``None``. The router uses this
                for cursor-paginated requests to avoid the count cost.
            fuzzy: When True (and ``q`` is set, the bind is PostgreSQL and the
                pg_trgm extension is installed), ``q`` is matched with typo- and
                word-order-tolerant trigram similarity and results are ranked by
                relevance (exact, then prefix, then similarity). That branch
                paginates by OFFSET/LIMIT because the relevance ordering has no
                monotonic (code, id) keyset to resume after, so the ``cursor``
                argument is ignored there and the caller wraps the offset in its
                own cursor token. Any other case (fuzzy off, empty ``q``,
                non-PostgreSQL bind, or pg_trgm absent) uses the plain ILIKE +
                keyset path unchanged, so recall never drops below substring
                matching.
            When the in-memory matcher lane answers ``q`` (warm corpus cache,
                any dialect), its ranked candidate order becomes the page
                ordering via a CASE rank expression - exact description twins
                lead, then prefix/substring hits, then signature-recall rows.
                It paginates by OFFSET like the fuzzy branch; a supplied
                (code, id) keyset cursor is translated back into the ranked
                offset so keyset-paginated clients keep paging.
            strict_q_tokens: When True, every whitespace token of ``q`` must
                literally appear in the row's folded description or code -
                browse-time funnel semantics where each extra word removes
                rows. Matching/lookup callers keep the recall-oriented
                lanes (default False) so signature-only and synonym hits
                still surface for the matcher.

        Returns:
            Tuple of (items, total_count_or_None, has_more).
        """
        from app.core.sql_numeric import numeric_value

        use_fuzzy = await self.fuzzy_search_enabled(q, fuzzy)

        include_inactive = False
        if catalog_id is not None:
            # Explicit catalog browse shows the catalog's FULL membership when
            # the catalog is an evidence/import catalog (``source='import'``):
            # is_active is corpus lifecycle, not membership - KCC/evidence
            # rows land inactive BY DESIGN (they feed medians, not the corpus
            # lane), so an active-only filter made the chip say "8,508
            # позиции" while listing 0. User (manual) catalogs keep
            # active-only so soft-deleted positions stay hidden.
            from app.modules.costs.models import CostCatalog

            cat = await self.session.get(CostCatalog, catalog_id)
            include_inactive = cat is not None and cat.source == "import"

        if include_inactive:
            base = select(CostItem).where(
                or_(
                    CostItem.is_active.is_(True),
                    CostItem.catalog_id == catalog_id,
                )
            )
        else:
            base = select(CostItem).where(CostItem.is_active.is_(True))
            if catalog_id is None:
                # Audit phase 3: unpinned browse = shared market + MY account's
                # catalogs, never another account's confirmed prices.
                from app.modules.accounts.pricing import visible_cost_item_clause

                _vis = visible_cost_item_clause(CostItem)
                if _vis is not None:
                    base = base.where(_vis)

        mem_rank = None
        mem_ids: list[Any] = []
        if q and strict_q_tokens:
            # Browse-time funnel law (2026-10-31): every CONTENT word the
            # user typed must literally appear in the folded description or
            # code - a second word REMOVES rows, never merely re-ranks them
            # ("монтаж" then "+тела" narrows 2229 -> 25). Operation words
            # and function words are exempt: they name the work done on the
            # object, not the object - a row pricing "дюза Magna..." need
            # not embed "доставка"/"монтаж" to be the right evidence
            # (measured: the op-worded line returned 0 while object-words
            # alone returned its stored twin). The strict AND IS the whole
            # filter: no candidate-window cap, so ``total`` is the true
            # match count and keyset pagination reaches every hit. The
            # recall lanes below stay OR/signature-broad for the matcher,
            # which needs breadth a human browse filter does not.
            required = _strict_required_tokens(q)
            _identity_toks, _spec_toks = _token_roles(_query_tokens(q))
            _spec_set = {t.lower() for t in _spec_toks}
            ident_clauses: list[ColumnElement[bool]] = []
            for tok in required:
                if tok.lower() in _spec_set:
                    # Specs narrow on their spelling family (x/х/×, comma/dot,
                    # mm2/мм², fused "5x25mm2"), never on exact bytes - the
                    # corpus spells one spec many ways and a literal gate
                    # zeroed queries whose rows existed (measured:
                    # "СВТ 5x2,5мм2" -> 0 while "СВТ" -> 3055).
                    base = base.where(_spec_gate_clause(tok))
                    continue
                ident_clauses.append(_identity_gate_clause(tok))
            if ident_clauses:
                # Honest-relax ladder: the funnel law is AND, but a word the
                # corpus simply does not carry in the right rows (a machine
                # the bill names and the rows do not, a lexical split like
                # плочници vs плочи) voided the whole search even though
                # same-work evidence existed - measured: the five tokens of
                # "Разрушавене на съществуващи бетонови плочници с багер"
                # ANDed -> 0, the two trailing qualifiers dropped -> 22
                # right-family rows. Trailing identity words relax one at a
                # time until recall returns; the head word and every spec
                # keep gating, so a genuinely unmatched line still returns
                # honest empty.
                while ident_clauses:
                    probe = (
                        base.where(*ident_clauses)
                        .with_only_columns(literal(1))
                        .limit(1)
                    )
                    hit = (await self.session.execute(probe)).first()
                    if hit is not None or len(ident_clauses) == 1:
                        break
                    ident_clauses.pop()
                base = base.where(*ident_clauses)
        elif q:
            # SQL candidate lane (oe_costs_trgm postings + GIN signature arm) -
            # the RAM corpus mirror this replaced cost GBs to save query-ms
            # the indexes now serve.
            from app.modules.costs.matcher import _load_candidates

            mem_cands = await _load_candidates(
                self.session, q, region=None, source=None, cap=max(limit * 4, 200)
            )
            if mem_cands is not None:
                mem_ids = [c.item.id for c in mem_cands]
                if not mem_ids:
                    return [], (0 if not skip_count else None), False
                base = base.where(CostItem.id.in_(mem_ids))
                use_fuzzy = False
                # Preserve the matcher's relevance order — IN() alone loses
                # it and rows would resurface in code order, so a verbatim
                # twin can land 10th. CASE ranks each id by its position in
                # the ranked candidate list (portable on SQLite + PG).
                id_text = cast(CostItem.id, String)
                mem_rank = case(
                    *((id_text == str(mid), pos)
                      for pos, mid in enumerate(mem_ids)),
                    else_=len(mem_ids),
                )
            elif use_fuzzy:
                base = base.where(self._fuzzy_recall_condition(q))
            else:
                predicate = synonym_text_predicate(q)
                if predicate is not None:
                    base = base.where(predicate)

        if name:
            base = base.where(
                _folded(CostItem.code).ilike(f"%{_escape_like(name.strip().lower())}%", escape="\\")
            )

        if description:
            base = base.where(
                _folded(CostItem.description).ilike(
                    f"%{_escape_like(description.strip().lower())}%", escape="\\"
                )
            )

        if unit:
            base = base.where(CostItem.unit == unit)

        if source:
            base = base.where(CostItem.source == source)

        if region:
            base = base.where(region_scope_clause(region))

        if catalog_id is not None:
            base = base.where(CostItem.catalog_id == catalog_id)

        if work_domain:
            # Signature-derived trade domain filter (2026-10-29) - the
            # work-category axis for corpora whose catalog classification
            # is empty. Same read-only derivation as /work-categories/.
            from app.modules.costs.work_categories import domain_filter_expr

            base = base.where(domain_filter_expr(work_domain))

        if category:
            # Use database-agnostic JSON access: json_extract for SQLite,
            # ->> operator for PostgreSQL.  Both are handled via SQLAlchemy's
            # generic JSON subscript when we fall back to text matching.
            from app.database import engine as _engine

            _url = str(_engine.url)
            if "sqlite" in _url:
                collection_expr = json_path_text(CostItem.classification, "$.collection")
                base = base.where(collection_expr == category)
            else:
                # PostgreSQL: use the ->> operator via SQLAlchemy column subscript
                base = base.where(CostItem.classification["collection"].as_string() == category)

        if classification_path:
            # Prefix-filter at every depth supplied. Empty middle segments
            # ⇒ no filter at that depth (wildcard). Reuses the same
            # dialect-aware extractor as ``category`` so semantics match.
            for depth_idx, segment in enumerate(_split_classification_path(classification_path)):
                if segment is None:
                    continue
                base = base.where(_classification_predicate(_CLASSIFICATION_DEPTHS[depth_idx], segment))

        # Coerce to float for cross-dialect comparison - the rate column is
        # String(50) for SQLite Decimal compat (see models.py). ``numeric_value``
        # is tolerant of non-numeric strings on PostgreSQL (a bare ``cast(.., Float)``
        # would raise "invalid input syntax" on one malformed row), matching
        # SQLite's silent 0.0 coercion. Pre-cast the bound so Decimal inputs
        # (Round-7) don't end up with mixed precision.
        if min_rate is not None:
            base = base.where(numeric_value(CostItem.rate) >= float(min_rate))

        if max_rate is not None:
            base = base.where(numeric_value(CostItem.rate) <= float(max_rate))

        # Total count - only when explicitly requested. Cursor-paginated
        # queries skip this since counting on every page is wasteful and
        # the frontend doesn't show a total beyond the first page.
        total: int | None
        if skip_count:
            total = None
        else:
            count_stmt = select(func.count()).select_from(base.subquery())
            total = (await self.session.execute(count_stmt)).scalar_one()

        if mem_rank is not None:
            # Matcher-ranked page: order by the candidate-window position so
            # exact > prefix > substring > hit-density survives. OFFSET/LIMIT;
            # a (code, id) keyset cursor is translated back into the ranked
            # offset after the display fold below (the candidate order is
            # deterministic per query).
            # Closest text first (2026-10-29): the recall window's own order
            # is hit-count + id, which reads as chaos on short queries. Rank
            # the page by measured text closeness - the same tier semantics
            # as ``_fuzzy_score_expr`` (exact > prefix > trigram similarity)
            # computed in Python because the embedded cluster ships no
            # pg_trgm. The matcher's window position only breaks true ties.
            window_rows = list((await self.session.execute(base)).scalars().all())
            pos_of = {str(mid): i for i, mid in enumerate(mem_ids)}
            q_names_hazard = query_names_a_hazard(q)
            q_norm = (q or "").strip().casefold()

            def _rank(row: CostItem) -> tuple[Any, ...]:
                haz = 0 if (q_names_hazard or not hazards_in([row.description])) else 1
                score = _closest_text_score(q_norm, row.code, row.description)
                return (
                    haz,
                    -score,
                    pos_of.get(str(row.id), len(mem_ids)),
                    row.code or "",
                    str(row.id),
                )

            window_rows.sort(key=_rank)
            # Display fold (search lane only): the matcher's voter lane keeps
            # rival-priced restatements - the same text at a different rate
            # is separate evidence that must vote. This list browses work
            # VARIANTS, where N copies of one folded text are echoes, not
            # variants: keep the best-ranked member and attach the group's
            # count + rate spread so hidden rivals stay auditable. Rows are
            # not deleted and ``total`` still counts raw rows.
            folded = _fold_search_echoes(window_rows)
            if cursor is not None:
                fpos = next(
                    (i for i, r in enumerate(folded) if str(r.id) == cursor[1]),
                    None,
                )
                offset = 0 if fpos is None else fpos + 1
            page = folded[offset:offset + limit + 1]
            has_more = len(page) > limit
            rows = cluster_identical_claims(page[:limit])
            return rows, total, has_more

        if use_fuzzy and q:
            # Relevance-ranked page. This branch cannot use the (code, id)
            # keyset cursor because rows are ordered by a computed relevance
            # score, not by code, so there is no monotonic column pair to
            # resume after. It paginates by OFFSET/LIMIT instead; the service
            # packs the offset into the opaque cursor token so cursor-based
            # clients keep working (see service.encode_offset_cursor). The
            # tradeoff vs a true keyset is the usual OFFSET one - a concurrent
            # insert/delete can shift a row across a page boundary - which is
            # acceptable for a relevance search where page 1 is what matters.
            score = self._fuzzy_score_expr(q)
            ordering: list[Any] = [score.desc(), CostItem.code.asc(), cast(CostItem.id, String).asc()]
            # Items made of a hazardous material (asbestos-cement above all)
            # rank after every other hit, unless the search asks for one by
            # name. They stay in the results: removal and refurbishment work
            # is priced from them.
            if not query_names_a_hazard(q):
                ordering.insert(0, hazard_sql_flag(CostItem.description).asc())
            page_stmt = base.order_by(*ordering).offset(offset).limit(limit + 1)
            result = await self.session.execute(page_stmt)
            rows = cluster_identical_claims(list(result.scalars().all()))
            has_more = len(rows) > limit
            return rows[:limit], total, has_more

        # Apply keyset filter AFTER the count query so the total reflects
        # the full result set, not the post-cursor remainder.
        page_stmt = base
        if cursor is not None:
            cursor_code, cursor_id = cursor
            # Cast UUID column to text for the tiebreaker comparison -
            # SQLite stores UUIDs as VARCHAR(36) via the ``GUID`` type
            # decorator, and PostgreSQL has a built-in UUID → text cast.
            # Comparing on the string form keeps the ordering consistent
            # with what the encoded cursor carries.
            id_text = cast(CostItem.id, String)
            page_stmt = page_stmt.where(
                or_(
                    CostItem.code > cursor_code,
                    and_(CostItem.code == cursor_code, id_text > cursor_id),
                )
            )

        # Fetch limit+1 to detect "has_more" without an extra count query.
        # Order by the SAME ``cast(id, String)`` expression we use in the
        # keyset filter so the lexicographic ordering of cursor.id matches
        # the ORDER BY at the database - both SQLite (string-stored UUID)
        # and Postgres (UUID-with-text-cast) sort identically that way.
        page_stmt = (
            page_stmt.order_by(CostItem.code.asc(), cast(CostItem.id, String).asc())
            .offset(offset if cursor is None else 0)
            .limit(limit + 1)
        )
        result = await self.session.execute(page_stmt)
        rows = cluster_identical_claims(list(result.scalars().all()))
        has_more = len(rows) > limit
        items = rows[:limit]

        return items, total, has_more

    # ── Fuzzy (trigram) search helpers ────────────────────────────────────
    #
    # These power the typo- and word-order-tolerant ranking. Everything
    # degrades to the plain ILIKE keyset path when the extension is missing
    # (embedded runtime built via create_all, or a cluster where CREATE
    # EXTENSION was denied) or on a non-PostgreSQL bind, so recall never
    # regresses below the legacy substring behaviour.

    async def fuzzy_search_enabled(self, q: str | None, fuzzy: bool) -> bool:
        """Return True when the fuzzy trigram path should handle ``q``.

        Fuzzy ranking runs only when the caller opted in (``fuzzy``), there is a
        non-empty query, the bound backend is PostgreSQL, and pg_trgm is
        installed. Any other case returns False so the search falls back to the
        plain ILIKE + keyset path.
        """
        if not fuzzy or not q or not q.strip():
            return False
        bind = self.session.bind
        dialect = bind.dialect.name if bind is not None else ""
        if dialect != "postgresql":
            return False
        return await pg_trgm_available(self.session)

    def _fuzzy_recall_condition(self, q: str) -> Any:
        """Build the WHERE recall predicate for a fuzzy query.

        Keeps the substring (ILIKE) recall AND adds a trigram-similarity arm on
        description and code so a mistyped or reordered query still matches. The
        trigram arms are only added for queries of at least 3 characters (a
        trigram needs 3 characters); below that, similarity is meaningless and
        the ILIKE arms carry recall on their own.
        """
        q_norm = q.strip().lower()
        pattern = f"%{_escape_like(q_norm)}%"
        conditions: list[Any] = [
            _folded(CostItem.code).ilike(pattern, escape="\\"),
            _folded(CostItem.description).ilike(pattern, escape="\\"),
        ]
        if len(q_norm) >= 3:
            desc_lower = func.lower(_folded(CostItem.description))
            code_lower = func.lower(_folded(CostItem.code))
            conditions.append(func.word_similarity(q_norm, desc_lower) >= _FUZZY_SIMILARITY_THRESHOLD)
            conditions.append(func.similarity(code_lower, q_norm) >= _FUZZY_SIMILARITY_THRESHOLD)
        # Identity-token arm: every meaning-bearing word matched by ILIKE (its
        # synonym group OR'd). A long bill line whose spec tail drags
        # word_similarity under the cutoff ("стартово блокче модел A4, h =
        # 40cm") still lands - this is the same contract the non-fuzzy arm
        # gives, and it also hands single-word queries the synonym expansion
        # the bare ILIKE arms never had.
        identity_groups = _identity_token_groups(q)
        if identity_groups:
            conditions.append(and_(*identity_groups))
        return or_(*conditions)

    def _fuzzy_score_expr(self, q: str) -> Any:
        """Relevance score expression: exact > prefix > trigram similarity.

        Returns ``tier + similarity`` where ``tier`` is 3.0 for an exact
        code/description match, 2.0 for a prefix match and 1.0 otherwise, and
        ``similarity`` is the greater of the description word-similarity and the
        code similarity (both 0..1). Ordering by this expression descending puts
        exact hits first, then prefixes, then the closest trigram matches. The
        tier gap (1.0) exceeds the maximum similarity bonus a lower tier can
        earn, so a lower tier never leapfrogs a higher one.
        """
        q_norm = q.strip().lower()
        desc_lower = func.lower(_folded(CostItem.description))
        code_lower = func.lower(_folded(CostItem.code))
        prefix = f"{q_norm}%"
        tier = case(
            (or_(code_lower == q_norm, desc_lower == q_norm), 3.0),
            (or_(code_lower.like(prefix), desc_lower.like(prefix)), 2.0),
            else_=1.0,
        )
        similarity = func.greatest(
            func.word_similarity(q_norm, desc_lower),
            func.similarity(code_lower, q_norm),
        )
        return tier + similarity

    async def search_for_autocomplete(
        self,
        *,
        q: str,
        region: str | None = None,
        limit: int = 8,
    ) -> list[CostItem]:
        """Autocomplete-tuned search: ORDER BY components-first IN SQL.

        Hot path for ``/v1/costs/autocomplete/``. The previous
        implementation fetched ``limit*3`` rows via the generic
        :meth:`search` then resorted them in Python by "items with
        components first" (richer cards for the estimator). On a 110k-row
        catalogue this issued a 24-row fetch + Python sort per keystroke
        when the user only ever saw 8 - pure waste.

        Pushing the priority into the ORDER BY uses the same single index
        the generic search already exploits (``ix_costs_active_code``)
        for the WHERE clause, then leans on the planner's tiebreaker
        sort over a tiny post-filter set. Result: 1 query, ``limit``
        rows returned, no Python-side resort.

        The "has components" predicate is encoded as a CASE expression so
        it compiles identically on SQLite (json_array_length) and
        PostgreSQL (jsonb_array_length). Empty JSON arrays sort AFTER
        non-empty ones (DESC on the CASE) which matches the legacy
        Python order ``(0 if has else 1, code)``.

        Args:
            q: Free-text match against code OR description. Expanded with
                multilingual construction synonyms (see
                :func:`synonym_text_predicate`) and kept as an escaped ``ILIKE``
                substring for the user's own word. Required - no q means use
                the generic listing endpoint.
            region: Optional region filter (e.g. ``"DE_BERLIN"``).
            limit: Hard cap on returned rows (matches the public endpoint
                cap of 20).

        Returns:
            Up to ``limit`` ``CostItem`` rows, items-with-components
            first then code-ascending.
        """
        base = select(CostItem).where(CostItem.is_active.is_(True))
        # Audit phase 3: same visibility rule as the browse path above.
        from app.modules.accounts.pricing import visible_cost_item_clause

        _vis = visible_cost_item_clause(CostItem)
        if _vis is not None:
            base = base.where(_vis)

        predicate = synonym_text_predicate(q)
        if predicate is not None:
            base = base.where(predicate)

        if region:
            base = base.where(region_scope_clause(region))

        # Dialect-aware "has components" predicate. We treat any non-empty
        # JSON array as 1, empty/NULL as 0 - matches the Python ``_has_components``
        # helper the router used to call. Postgres ships JSONB whose
        # ``jsonb_array_length`` is the canonical helper; SQLite has
        # ``json_array_length`` which mirrors it semantically (both return
        # 0 for ``[]`` and NULL for non-arrays / NULL).
        #
        # Detect the dialect from THIS session's bind, not the global
        # ``app.database.engine``: under the PG test lane the global engine is
        # still SQLite while the session runs on PostgreSQL, and picking the
        # wrong branch emits ``json_array_length(jsonb)`` which PG rejects.
        dialect_name = self.session.bind.dialect.name if self.session.bind else "sqlite"
        if dialect_name == "sqlite":
            comp_len = func.coalesce(func.json_array_length(CostItem.components), 0)
        else:
            # CostItem.components is declared as generic ``JSON`` but
            # ``pg_optimizations`` rewrites it to JSONB on PostgreSQL DDL, so the
            # column is physically ``jsonb`` - and ``json_array_length(jsonb)``
            # does NOT exist on PG (it raises "function does not exist"). The
            # JSONB-domain helper is ``jsonb_array_length``; same coalesce
            # semantics so NULL rows sort AFTER empty arrays.
            comp_len = func.coalesce(func.jsonb_array_length(CostItem.components), 0)

        # CASE(comp_len > 0 → 1 else 0) - items WITH components first.
        # DESC so the "1" rows lead.
        priority = case((comp_len > 0, 1), else_=0).label("priority")

        ordering: list[Any] = [priority.desc(), CostItem.code.asc()]
        # Hazardous-material items after the rest, as in :meth:`search`.
        if not query_names_a_hazard(q):
            ordering.insert(0, hazard_sql_flag(CostItem.description).asc())
        stmt = base.order_by(*ordering).limit(limit)
        result = await self.session.execute(stmt)
        return cluster_identical_claims(list(result.scalars().all()))

    async def category_tree(
        self,
        region: str | None = None,
        depth: int = 4,
        parent_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate cost items into a classification tree.

        Runs a single GROUP BY across the requested classification depths
        and nests the resulting flat rows in Python. NULL / empty values
        at any depth coalesce into the :data:`UNSPECIFIED_CATEGORY`
        sentinel so the frontend can localize the label.

        Args:
            region: Optional region filter (e.g. ``"DE_BERLIN"``). When
                ``None``, every active region contributes.
            depth: How many classification levels to return (1..4). Lower
                depth = much cheaper query (fewer GROUP BY columns and
                fewer output rows). The modal opens with ``depth=2`` to
                paint the sidebar within ~150 ms even on cold catalogs;
                deeper levels are reachable via ``classification_path``
                filtering on the search query, which doesn't need them
                pre-aggregated.
            parent_path: Optional slash-delimited prefix to scope the
                aggregation to a sub-branch (e.g. ``"Concrete/Walls"``).
                Reuses :func:`_split_classification_path` for empty-segment
                wildcard semantics. Returned nodes start at ``depth+1``
                relative to the root, but the caller renders them as if
                they were a fresh top-level - combine with the existing
                cached top-level tree on the client to lazily extend.

        Returns:
            A list of root nodes, each shaped as
            ``{"name": str, "count": int, "children": [...]}``.
        """
        depth = max(1, min(4, depth))

        # Build the extracted expressions and label them so we can access
        # by name on the result rows. coalesce() doesn't help here
        # (json_extract returns NULL for missing keys, which IS what we
        # want to detect) - we coerce in Python instead so empty strings
        # and missing keys collapse into the same sentinel.
        all_exprs = [_classification_expr(key) for key in _CLASSIFICATION_DEPTHS]
        all_cols = [expr.label(key) for expr, key in zip(all_exprs, _CLASSIFICATION_DEPTHS, strict=True)]
        cnt = func.count(CostItem.id).label("cnt")

        # Slice to requested depth.  The GROUP BY expression list and the row
        # tuple length follow the same slice so the Python loop below
        # iterates the correct number of segments per row. GROUP BY must
        # reference the actual JSONB-extraction *expressions*, not the SELECT
        # aliases: PostgreSQL rejects ``GROUP BY <output-alias>`` (the column
        # "collection" does not exist), while SQLite accepted it as a
        # non-standard extension.
        active_cols = all_cols[:depth]
        active_exprs = all_exprs[:depth]
        active_keys = list(_CLASSIFICATION_DEPTHS[:depth])  # label names for row access

        stmt = select(*active_cols, cnt).where(CostItem.is_active.is_(True)).group_by(*active_exprs)
        if region:
            stmt = stmt.where(region_scope_clause(region))

        # When a parent prefix is supplied, AND in equality filters at the
        # appropriate depths so we only aggregate the sub-branch.
        if parent_path:
            for depth_idx, segment in enumerate(_split_classification_path(parent_path)):
                if segment is None:
                    continue
                stmt = stmt.where(_classification_predicate(_CLASSIFICATION_DEPTHS[depth_idx], segment))

        result = await self.session.execute(stmt)
        rows = result.all()

        # Nested dict accumulator: {collection: {"count": N, "children":
        # {department: {"count": N, "children": {section: {...}}}}}}
        tree: dict[str, dict[str, Any]] = {}

        def _norm(val: object) -> str:
            if val is None:
                return UNSPECIFIED_CATEGORY
            text = str(val).strip()
            return text if text else UNSPECIFIED_CATEGORY

        for row in rows:
            path = tuple(_norm(getattr(row, key)) for key in active_keys)
            count = int(row.cnt)
            level: dict[str, dict[str, Any]] = tree
            for segment in path:
                node = level.setdefault(segment, {"count": 0, "children": {}})
                node["count"] += count
                level = node["children"]

        # Convert nested dicts to the public list-of-nodes shape, sorted
        # alphabetically at each level for stable output (the sentinel
        # sorts last to keep "real" labels at the top).
        def _to_list(level_dict: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
            sorted_items = sorted(
                level_dict.items(),
                key=lambda kv: (kv[0] == UNSPECIFIED_CATEGORY, kv[0].lower()),
            )
            return [
                {
                    "name": name,
                    "count": node["count"],
                    "children": _to_list(node["children"]),
                }
                for name, node in sorted_items
            ]

        return _to_list(tree)


# ── Deletion tombstones ────────────────────────────────────────────────────────
#
# Soft-delete alone could not hold a delete: every rewrite path keyed on
# (source, code, region) flipped ``is_active`` back on - the tender feed,
# the OPR-/CONF- learners, the match-elements custom mint - and
# ``load_corpus_bg``'s wipe+remint forgot deletions entirely because the
# seed file still held the row. ``oe_costs_tombstone`` records the killed
# claim so automatic writers skip it; only an explicit operator re-add
# (same key, changed claim) spends it.

def claim_desc_key(description: str) -> str:
    """The whitespace/case-folded description used to fingerprint a claim."""
    return " ".join((description or "").split()).lower()


def _search_fold_key(desc: str) -> str:
    """Folded text identity for the search-list display fold.

    The same 'same words' definition the matcher's identity-twin test uses:
    deabbreviated, mixed-script folded, case-insensitive, single-spaced. A
    verbatim description and its `тръба`/`тр.` spelling variants land in
    one fold; two genuinely different wordings never do.
    """
    try:
        from app.modules.cost_match.bulgarian import deabbreviate
        from app.modules.costs.matcher import _fold_mixed

        return re.sub(r"\s+", " ", _fold_mixed(deabbreviate(desc or "").strip().lower()))
    except Exception:
        return re.sub(r"\s+", " ", (desc or "").strip().casefold())


def _fold_search_echoes(rows: list[Any]) -> list[Any]:
    """Collapse same-text echo runs in a ranked search window to one card.

    Group key is :func:`_search_fold_key` - rival-priced restatements of
    one wording fold together (they still vote separately in the matcher
    lane; this list browses variants, not voters). The best-ranked member
    keeps the group's slot; the group's member count and rate spread ride
    on it as ``_echo`` so hidden rivals stay auditable in the payload
    instead of being silently merged. Rows are never dropped from the
    database - this is a display transform only.
    """
    seen: dict[str, Any] = {}
    order: list[str] = []
    members: dict[str, int] = {}
    rates: dict[str, list[float]] = {}
    for row in rows:
        key = _search_fold_key(getattr(row, "description", ""))
        members[key] = members.get(key, 0) + 1
        try:
            rate = float(row.rate) if row.rate not in (None, "") else None
        except (TypeError, ValueError):
            rate = None
        if rate is not None:
            rates.setdefault(key, []).append(rate)
        if key not in seen:
            seen[key] = row
            order.append(key)
    out: list[Any] = []
    for key in order:
        row = seen[key]
        n = members[key]
        if n > 1:
            rs = rates.get(key) or []
            row._echo = {
                "count": n,
                "rate_min": min(rs) if rs else None,
                "rate_max": max(rs) if rs else None,
            }
        out.append(row)
    return out


def cluster_identical_claims(rows: list[Any]) -> list[Any]:
    """Pull byte-identical claims into adjacent runs.

    Two rows are the same claim when description (folded), unit, rate and
    currency all agree - the price restated under several codes is one
    claim, not several answers. Each group keeps the rank of its
    best-placed member; rows inside a group keep their incoming order.
    The UI contract: twins sit side by side so an operator can spot and
    delete accidental duplicates.
    """
    groups: dict[tuple, list[Any]] = {}
    order: list[tuple] = []
    for row in rows:
        key = (
            claim_desc_key(getattr(row, "desc_key", "") or getattr(row, "description", "")),
            getattr(row, "unit", None) or "",
            str(getattr(row, "rate", "") or ""),
            (getattr(row, "currency", None) or "").strip().upper(),
        )
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)
    return [r for key in order for r in groups[key]]


def _claim_matches(
    row: Any,
    *,
    desc_key: str,
    unit: str | None,
    rate: Decimal | None,
    currency: str | None,
) -> bool:
    """Rate is a string column - Decimal-compare in Python like the fold."""
    if claim_desc_key(getattr(row, "desc_key", "") or getattr(row, "description", "")) != desc_key:
        return False
    if (row.unit or "") != (unit or ""):
        return False
    if (row.currency or "") != (currency or ""):
        return False
    try:
        return Decimal(str(row.rate)) == rate
    except (InvalidOperation, TypeError, ValueError):
        return rate is None


async def record_tombstone(
    session: AsyncSession,
    item: CostItem,
    *,
    actor_id: uuid.UUID | None = None,
) -> None:
    """Persist the claim an operator just soft-deleted."""
    from app.modules.costs.models import CostsTombstone

    region_key = item.region or ""
    existing = (
        await session.scalars(
            select(CostsTombstone).where(
                CostsTombstone.source == item.source,
                CostsTombstone.code == item.code,
                func.coalesce(CostsTombstone.region, "") == region_key,
            )
        )
    ).first()
    if existing is None:
        existing = CostsTombstone(source=item.source, code=item.code, region=item.region)
        session.add(existing)
    existing.desc_key = claim_desc_key(item.description)
    existing.unit = item.unit or ""
    existing.rate = str(item.rate or "")
    existing.currency = item.currency or ""
    if actor_id is not None:
        existing.deleted_by = actor_id
    await session.flush()


async def tombstone_blocks_write(
    session: AsyncSession,
    *,
    source: str,
    code: str,
    region: str | None,
    description: str,
    unit: str | None,
    rate: Decimal | None,
    currency: str | None,
) -> bool:
    """True when the incoming row restates a claim the operator deleted.

    Key match + claim-fingerprint match means the writer is re-stating the
    exact killed claim - suppress it. A key match whose claim changed (the
    seed file now holds a different price/text) is new evidence: the spent
    tombstone is lifted and the write proceeds.
    """
    from app.modules.costs.models import CostsTombstone

    region_key = region or ""
    row = (
        await session.scalars(
            select(CostsTombstone).where(
                CostsTombstone.source == source,
                CostsTombstone.code == code,
                func.coalesce(CostsTombstone.region, "") == region_key,
            )
        )
    ).first()
    if row is None:
        return False
    if _claim_matches(
        row,
        desc_key=claim_desc_key(description),
        unit=unit,
        rate=rate,
        currency=currency,
    ):
        return True
    await session.delete(row)
    await session.flush()
    return False


async def claim_tombstoned(
    session: AsyncSession,
    *,
    source: str,
    description: str,
    unit: str | None,
    rate: Decimal | None,
    currency: str | None,
) -> bool:
    """True when this claim was operator-deleted under ANY code.

    Learned mints (``CONF-<new position>``/``OPR-<new position>``) key on
    the position that birthed them, so a killed claim would otherwise
    remint under a fresh key on the next ruling. Keying the check on the
    claim fingerprint instead of the code closes that side door.
    """
    from app.modules.costs.models import CostsTombstone

    desc_key = claim_desc_key(description)
    if not desc_key:
        return False
    rows = (
        await session.scalars(
            select(CostsTombstone).where(
                CostsTombstone.source == source,
                CostsTombstone.unit == (unit or ""),
                CostsTombstone.currency == (currency or ""),
            ).limit(500)
        )
    ).all()
    return any(
        _claim_matches(r, desc_key=desc_key, unit=unit, rate=rate, currency=currency)
        for r in rows
    )


async def lift_tombstone(
    session: AsyncSession,
    *,
    source: str,
    code: str,
    region: str | None,
) -> None:
    """Spend a tombstone: the operator deliberately re-added the key."""
    from app.modules.costs.models import CostsTombstone

    region_key = region or ""
    row = (
        await session.scalars(
            select(CostsTombstone).where(
                CostsTombstone.source == source,
                CostsTombstone.code == code,
                func.coalesce(CostsTombstone.region, "") == region_key,
            )
        )
    ).first()
    if row is not None:
        await session.delete(row)
        await session.flush()
