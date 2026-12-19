"""Versioned Bulgarian work definitions shared by bills and original quotations."""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any

_CATALOG_PATH = Path(__file__).with_name('work_definitions_bg.json')
_CAT_MTIME_NS: int = 0
_CAT_CHECKED_AT: float = 0.0


def _ensure_fresh_catalog() -> None:
    """Auto-invalidate work_catalog caches when work_definitions_bg.json changes on disk."""
    global _CAT_MTIME_NS, _CAT_CHECKED_AT
    now = time.monotonic()
    if _CAT_MTIME_NS and (now - _CAT_CHECKED_AT) < 1.0:
        return
    _CAT_CHECKED_AT = now
    try:
        mt = _CATALOG_PATH.stat().st_mtime_ns if _CATALOG_PATH.exists() else 0
    except OSError:
        mt = 0
    if _CAT_MTIME_NS and mt != _CAT_MTIME_NS:
        catalog.cache_clear()
        definitions.cache_clear()
        extra_object_patterns.cache_clear()
        concept_patterns.cache_clear()
        compiled_concept_patterns.cache_clear()
        compiled_definition_patterns.cache_clear()
        compiled_kind_patterns.cache_clear()
        _one_work_index.cache_clear()
        compiled_context_op_patterns.cache_clear()
        notation.cache_clear()
        canonical_work.cache_clear()
        try:
            from app.modules.cost_match.bulgarian import parse_work
            parse_work.cache_clear()
        except Exception:
            pass
    _CAT_MTIME_NS = mt


@dataclass(frozen=True)
class WorkDefinition:
    id: str
    object_patterns: tuple[str, ...]
    notation: tuple[dict[str, Any], ...]
    # The different THINGS one family holds (a coupling family holds sleeves, flanges, plugs ...):
    # ``(kind_id, pattern)``. Two rows of the family that both name a kind and share none are
    # different objects; a row that names no kind is the genus.
    kinds: tuple[tuple[str, str], ...] = ()
    # "first": the kind named FIRST in the line is the line's kind (the head noun decides - "връзка
    # с тръби" is a connection, "засипване на изкопи" a fill); default: every kind named counts.
    kind_mode: str = "all"
    # The kind of a row the family took without any naming word (by material and bore alone).
    default_kind: str | None = None
    # Families whose rows may be THE SAME WORK as this family's, read from the other end of the phrase
    # ("фаянсова облицовка" is tiling, "облицовка от фаянсови плочки" cladding). Reviewed pairs only.
    one_work_with: tuple[str, ...] = ()
    # The family names a work done TO a thing, not a thing ("разкъртване на ..."): the thing it is
    # done to sits in the same line, so a row of that thing's family may be the same work.
    work_family: bool = False
    # "all": every naming word of the line must be named by the row. For families whose words ARE the
    # identity (a plant species is not proven by a row that names only its genus). Default "either":
    # one side's words found on the other.
    name_mode: str = "either"


@dataclass(frozen=True)
class CanonicalWork:
    definition_id: str | None
    object: str | None
    operations: tuple[str, ...]
    scope: str | None
    materials: tuple[str, ...]
    specs: dict[str, tuple[str, ...]]
    inclusions: tuple[str, ...]
    exclusions: tuple[str, ...]
    locations: tuple[str, ...]
    residual_terms: tuple[str, ...]
    bundled_ops: tuple[str, ...] = ()
    object_locations: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@lru_cache(maxsize=1)
def catalog() -> dict[str, Any]:
    path = Path(__file__).with_name('work_definitions_bg.json')
    data: dict[str, Any] = json.loads(path.read_text(encoding='utf-8'))
    if data['version'] != 1:
        raise ValueError('Unsupported Bulgarian work-definition version')
    return data


@lru_cache(maxsize=1)
def definitions() -> dict[str, WorkDefinition]:
    data = catalog()
    return {entry['id']: WorkDefinition(entry['id'], tuple(entry['object_patterns']),
                                         tuple(entry['notation']),
                                         tuple((k['id'], k['pattern']) for k in entry.get('kinds', ())),
                                         entry.get('kind_mode', 'all'), entry.get('default_kind'),
                                         tuple(entry.get('one_work_with', ())),
                                         bool(entry.get('work_family', False)),
                                         entry.get('name_mode', 'either'))
            for entry in data['families']}


@lru_cache(maxsize=1)
def _one_work_index() -> tuple[frozenset[frozenset[str]], frozenset[str]]:
    defs = definitions()
    pairs = frozenset(frozenset((name, other)) for name, d in defs.items() for other in d.one_work_with)
    return pairs, frozenset(name for name, d in defs.items() if d.work_family)


def may_be_one_work(family_a: str, family_b: str) -> bool:
    """Two different families whose rows may still be one work: a reviewed pair, or one of them is a
    work done to things (demolition) rather than a thing."""
    pairs, work_families = _one_work_index()
    return (family_a in work_families or family_b in work_families
            or frozenset((family_a, family_b)) in pairs)


def is_work_family(family: str) -> bool:
    return family in _one_work_index()[1]


def names_must_cover(family: str) -> bool:
    """True where the row must name every naming word of the line (``name_mode: all``)."""
    defn = definitions().get(family)
    return bool(defn) and defn.name_mode == "all"


def names_are_species(family: str) -> bool:
    """True where the Latin-script naming words are a species name the row must carry in full, while
    the other naming words compare as in any family (``name_mode: species`` - plants)."""
    defn = definitions().get(family)
    return bool(defn) and defn.name_mode == "species"


def family_kind_ids(family: str) -> frozenset[str]:
    """The kind ids a family declares (empty for a family with no kinds)."""
    defn = definitions().get(family)
    return frozenset(kind for kind, _pattern in defn.kinds) if defn else frozenset()


@lru_cache(maxsize=1)
def extra_object_patterns() -> tuple[tuple[str, str], ...]:
    return tuple((entry.id, pattern) for entry in definitions().values()
                 for pattern in entry.object_patterns)


@lru_cache(maxsize=8)
def concept_patterns(section: str) -> tuple[tuple[str, str], ...]:
    return tuple((entry['id'], entry['pattern']) for entry in catalog()[section])


@lru_cache(maxsize=131072)
def notation(text: str, family: str | None) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], str]:
    """Return typed parameters and text with *only recognized* notation masked.

    Technical parameters remain in the signature; masking prevents two
    spellings of the same dimension from becoming unexplained lexical words.
    An unsupported model or unit is never masked or silently translated.
    """
    definition = definitions().get(family or '')
    values: dict[str, set[str]] = {}
    spans: list[tuple[int, int]] = []
    if definition is not None:
        for rule in definition.notation:
            canonicalize = rule.get('canonicalize') or []
            for match in re.finditer(rule['pattern'], text, re.I):
                spans.append(match.span())
                for name in rule['fields']:
                    raw = match.group(name).lower()
                    # Coordinated elements price as a set: "плоча, греди,
                    # пояси и плоча" is {slab, beam, belt}, not one value.
                    # The conjunction must be a standalone word - "ивични"
                    # carries the letter "и" inside it.
                    parts = re.split(r'\s*,\s*|\s+и\s+', raw) if name == 'element' else [raw]
                    for value in parts:
                        value = value.strip()
                        if not value:
                            continue
                        if name != 'model':
                            try:
                                value = format(Decimal(value.replace(',', '.')).normalize(), 'f')
                            except ArithmeticError:
                                pass
                        canonical = False
                        for pattern, replacement in canonicalize:
                            if re.fullmatch(pattern, value, re.I):
                                value = replacement
                                canonical = True
                                break
                        if not canonical and ' ' in value:
                            # adjective+noun compounds ("стълбищни площадки")
                            # take the noun's canonical element.
                            last = value.rsplit(None, 1)[-1]
                            for pattern, replacement in canonicalize:
                                if re.fullmatch(pattern, last, re.I):
                                    value = replacement
                                    break
                        values.setdefault(name, set()).add(value)
    remainder = text
    for start, end in sorted(spans, reverse=True):
        remainder = remainder[:start] + ' ' + remainder[end:]
    return tuple(sorted((name, tuple(sorted(v))) for name, v in values.items())), remainder


# Tokens that are spec notation, not vocabulary: a dimension, a rating, a
# diameter is already compared through the signature's typed spec fields.
# Whatever its spelling, it must never count as unexplained residual words.
_SPEC_TOKEN_RE = re.compile(
    r"^(?:"
    r"\d+(?:[.,]\d+)?"
    r"|[a-zа-я]"
    r"|(?:[oо]|ф|dn|м)\d+(?:[.,]\d+)?"
    r"(?:mm\d*|cm\d*|dm|мм\d*|см\d*|дм|m\d?|м\d?|kg|g|t|кг|г|т|kw|kva|mw|квт?|ква|мв|"
    r"w|вт|v|в|a|а|ma|ма|pa|па|mpa|мпа|l|л|hz|гц|db|дб|kn|кн|бр|s|h|с|ч|ден|д|год)?"
    r"|\d+(?:[.,]\d+)?(?:mm\d*|cm\d*|dm|m\d?|kg|g|t|kw|kva|mw|w|v|a|ma|pa|mpa|l|hz|db|kn|"
    r"мм\d*|см\d*|м\d?|кг|г|т|квт?|ква|мв|вт|в|а|ма|па|мпа|л|гц|дб|кн|м|бр|s|h|с|ч|ден|д|год|mm|cm|m)"
    r"|(?:mm|cm|dm|m|мм|см|дм|м|kg|кг|kw|квт?|ква|mpa|мпа|db|дб|kn|кн|бр|ghz?|гц)\d*"
    r"|[α-ω]"
    r"|\d+[xх×]\d+(?:[.,]\d+)?(?:[xх×]\d+(?:[.,]\d+)?)?(?:mm2?|cm|мм2?|см)?"
    r"|\d+/\d+"
    r"|[cvbсв]\d+(?:/\d+)?"
    r"|ф\s*\d+(?:[.,]\d+)?(?:mm|мм)?"
    r"|dn\d+|ip\d+|pn\d+|sdr\d+|sn\d+"
    r"|q\s*[а-яa-z]{1,3}\s*(?:[=:]\s*\d+(?:[.,]\d+)?)?"
    r")$", re.I)


# The materonym cover graph lives in the vocabulary data layer
# (``vocab.materials_bg``); re-exported here so existing callers keep
# resolving while the old pipeline retires.
from app.modules.cost_match.vocab.materials_bg import (
    MATERIAL_COVERS,  # noqa: F401
)


def _spec_claimed(token: str, specs: dict[str, frozenset[str]],
                  claimed_nums: set[str]) -> bool:
    """True when ``token`` - a spec-shaped word - is already represented in
    ``specs``: typed under the same class with subset values, or every
    numeral it carries appears among the filed values. Anything else is a
    spec the parser could not place and must survive as residual evidence.
    Non-spec vocabulary is not this function's question - it stays.
    """
    if not _SPEC_TOKEN_RE.fullmatch(token):
        return False
    from app.modules.cost_match.matcher import extract_specs
    own = extract_specs(token)
    if own and all(set(values) <= set(specs.get(cls, ()))
                   for cls, values in own.items()):
        return True
    parts = re.findall(r"\d+(?:[.,]\d+)?(?:/\d+(?:[.,]\d+)?)?", token)
    if not parts:
        return True
    # A zero-valued spec token is decimal-tail debris: "над 1.0 м" files
    # ``>=1`` and the tokenizer's decimal split leaves ".0 м" behind as
    # "0м"/"00m". A zero dimension names nothing - it is not evidence.
    if not any('/' in p for p in parts):
        try:
            if all(Decimal(p.replace(',', '.')) == 0 for p in parts):
                return True
        except ArithmeticError:
            pass
    try:
        for part in parts:
            if '/' in part:
                num, den = part.split('/', 1)
                if not Decimal(den):
                    return False
                number = format(Decimal(num) / Decimal(den), 'f')
            else:
                number = format(Decimal(part.replace(',', '.')).normalize(), 'f')
            if number not in claimed_nums and not any(
                c.endswith("." + number.lstrip("0")) for c in claimed_nums if "." in c
            ):
                return False
        return True
    except ArithmeticError:
        return False


from app.modules.cost_match.vocab.materials_bg import (  # noqa: F401
    material_covers,
    material_queries,
)


# Unit annotations inside descriptions ("(М2)", "кг/м2") are quantities,
# never work vocabulary: a residual 'м2' admits every area-priced row to
# every object-less query and charges unit noise as unexplained evidence.
_UNIT_RESIDUAL_STEMS = frozenset(
    {'м', 'м2', 'м3', 'мм', 'мм2', 'см', 'дм', 'км',
     'кг', 'г', 'гр', 'т', 'л', 'мл', 'бр', 'хл', 'пак',
     'квт', 'вт', 'в', 'а', 'kw', 'w', 'v', 'a', 'pcs',
     'm', 'm2', 'm3', 'mm', 'cm', 'kg', 'g', 't', 'l', 'ml'}
)


_MARKETING_TAIL_RE = re.compile(
    r"цена|лв|eur|промо|отстъпк|намален|разпродаж|сухстро|топ\s*цен", re.I)
_FOOTER_SENTENCE_RE = re.compile(
    r"[\s.,;:-]+крайн(а|и|ата|ите)\s+цен(а|и)\.?\s*$", re.I)


def strip_marketing_tail(text: str) -> str:
    """Drop trailing supplier marketing, not specs.

    Footers ride inside scraped descriptions two ways: a pipe tail
    ("лента - Хардекс | Топ цена от СУХСТРОЙ") or a trailing sentence
    (". крайна цена" on operator exports). A pipe is also a spec
    separator ("| 2700 K | 3300 lm"), so a digit-bearing or
    non-marketing tail is work data and stays.
    """
    text = _FOOTER_SENTENCE_RE.sub("", text)
    match = re.search(r"\s*\|([^|]*)$", text)
    if not match:
        return text
    tail = match.group(1)
    if re.search(r"\d", tail) is None or _MARKETING_TAIL_RE.search(tail):
        return text[:match.start()].rstrip()
    return text


@lru_cache(maxsize=8)
def compiled_concept_patterns(section: str) -> tuple[tuple[str, re.Pattern[str]], ...]:
    return tuple((name, re.compile(pattern, re.I)) for name, pattern in concept_patterns(section))


@lru_cache(maxsize=1)
def compiled_definition_patterns() -> dict[str, tuple[re.Pattern[str], ...]]:
    return {
        name: tuple(re.compile(p, re.I) for p in defn.object_patterns)
        for name, defn in definitions().items()
    }


@lru_cache(maxsize=1)
def compiled_kind_patterns() -> dict[str, tuple[tuple[str, re.Pattern[str]], ...]]:
    """``family -> ((kind_id, compiled pattern), ...)`` for the families that declare kinds."""
    return {
        name: tuple((kind, re.compile(pattern, re.I)) for kind, pattern in defn.kinds)
        for name, defn in definitions().items() if defn.kinds
    }


def kinds_named(family: str, main: str) -> frozenset[str]:
    """The kinds of ``family`` that ``main`` (a normalized head clause) names - the one reading of a kind,
    for ``parse_work`` and for a lane that has to read a candidate's kind without the whole parse.
    ``kind_mode: first`` keeps the earliest hit; no default kind is supplied here."""
    hits = [(m.start(), kind) for kind, pattern in compiled_kind_patterns().get(family, ())
            if (m := pattern.search(main))]
    if hits and definitions()[family].kind_mode == 'first':
        hits = [min(hits)]
    return frozenset(kind for _pos, kind in hits)


@lru_cache(maxsize=1)
def compiled_context_op_patterns() -> tuple[tuple[str, frozenset[str], re.Pattern[str]], ...]:
    return tuple(
        (rule['id'], frozenset(rule['objects']), re.compile(rule['pattern'], re.I))
        for rule in catalog().get('context_operations', [])
    )


_FUSED_PREFIX_RE = re.compile(r"\b(рвс|пвц|тр|pvc)(ф\d)", re.I)


@lru_cache(maxsize=131072)
def canonical_work(text: str) -> CanonicalWork:
    _ensure_fresh_catalog()
    from app.modules.cost_match.bulgarian import _ANCILLARY_DETAIL_RES, _LOCATION_RES, deabbreviate, parse_work, strip_boilerplate
    from app.modules.cost_match.matcher import _ATTRIBUTE_RES, _GENERIC_TERMS, _PROCESS_CONCEPTS, _head_text, canonical_tokens

    text = strip_boilerplate(text)
    parsed = parse_work(text)
    _, remainder = notation(deabbreviate(text), parsed.object)
    remainder = strip_marketing_tail(remainder)
    compiled_patterns: list[re.Pattern[str]] = list(_ANCILLARY_DETAIL_RES)
    keep_ops = set(parsed.operations) | {'install', 'backfill', 'excavate', 'compact'}
    compiled_patterns.extend(
        pat for name, pat in compiled_concept_patterns('operations')
        if name in keep_ops
    )
    compiled_patterns.extend(
        pat for name, pat in compiled_concept_patterns('materials')
        if name in parsed.materials
    )
    compiled_patterns.extend(
        pat for value, pat in _LOCATION_RES
        if value in parsed.locations
    )
    compiled_patterns.extend(pat for _, pat, _ in _ATTRIBUTE_RES)
    def_pats = compiled_definition_patterns().get(parsed.object or '')
    if def_pats is not None:
        compiled_patterns = list(def_pats) + compiled_patterns
        compiled_patterns.extend(
            pat for op_id, objs, pat in compiled_context_op_patterns()
            if op_id in parsed.operations and parsed.object in objs
        )
    for pat in compiled_patterns:
        remainder = pat.sub(' ', remainder)
    remainder = _FUSED_PREFIX_RE.sub(r"\1 \2", remainder)
    spec_map = dict(parsed.specs)
    # A spec-shaped word may leave residual_terms only when the signature
    # provably carries that fact: "SN8" excluded while "sn:8" is filed is
    # the same evidence counted once; "200" excluded while nothing filed
    # it is evidence destroyed. ``DN/OD 200 SN8`` loses its whole identity
    # when the extractor fails, so unclaimed spec tokens stay as residual.
    claimed_nums: set[str] = set()
    for values in spec_map.values():
        for value in values:
            for num in re.findall(r"\d+(?:[.,]\d+)?", value):
                try:
                    claimed_nums.add(format(Decimal(num.replace(',', '.')).normalize(), 'f'))
                except ArithmeticError:
                    pass
    residual = {t for t in canonical_tokens(_head_text(remainder))
                if t not in _PROCESS_CONCEPTS and t not in _GENERIC_TERMS
                and t not in _UNIT_RESIDUAL_STEMS and len(t) > 1
                and not _spec_claimed(t, spec_map, claimed_nums)}
    return CanonicalWork(
        definition_id=parsed.object if parsed.object in definitions() else None,
        object=parsed.object,
        operations=tuple(sorted(parsed.operations)), scope=parsed.scope,
        materials=tuple(sorted(parsed.materials)),
        specs={key: tuple(sorted(values)) for key, values in parsed.specs},
        inclusions=tuple(sorted(parsed.tail)), exclusions=tuple(sorted(parsed.excluded)),
        locations=tuple(sorted(parsed.locations)),
        residual_terms=tuple(sorted(residual)),
        bundled_ops=tuple(sorted(parsed.bundled_ops)),
        object_locations=tuple(sorted(parsed.object_locations)),
    )


# Tender-analysis seed rows are column-shifted: the description lives in
# ``no``, ``desc`` carries the unit token and ``unit`` the per-unit quantity.
# A bare unit token in ``desc`` with a text ``no`` is that shape - never a
# product name, so loading it verbatim mints a priced row with no identity.
_TENDER_DESC_UNITS = frozenset(
    {'бр', 'бр.', 'мсм', 'м', 'м2', 'м3', 'м²', 'м³', 'мм', 'см',
     'кг', 'г', 'гр', 'т', 'тн', 'л', 'мл', 'км', 'компл', 'компл.', 'ч',
     'ч.ч.', 'ч.ч', 'чч', 'чел.ч', 'чов.ч', 'р.д.'}
)


def row_description_unit(item: dict) -> tuple[str, str]:
    """``(description, unit)`` for a seed row, un-shifting tender-analysis rows."""
    desc = str(item.get("desc") or item.get("name") or "").strip()
    unit = str(item.get("unit") or "").strip()
    name_in_no = str(item.get("no") or "").strip()
    # A letter-bearing ``no`` paired with a unit-or-fragment ``desc`` is the
    # shifted tender shape; no real product name is under 4 characters.
    no_is_text = (
        len(name_in_no) >= 3
        and name_in_no.casefold() not in {'none', 'null', 'nan', '-', 'нет'}
        and re.search(r"[а-яА-Яa-zA-Z]", name_in_no) is not None
        and name_in_no.casefold() not in _TENDER_DESC_UNITS
    )
    if no_is_text and (desc.casefold() in _TENDER_DESC_UNITS or len(desc) < 4):
        return name_in_no, desc
    return desc, unit


# Pinned digest of the stored corpus signature schema so incremental
# vocabulary additions in work_definitions_bg.json never invalidate the whole
# database index between full rebuilds.
CANONICAL_CATALOG_DIGEST = "959ab140e772133d85b1e8ca9df2708ce7ef8ed97a571b08eda94cb77b712553"


@lru_cache(maxsize=1)
def catalog_digest() -> str:
    return CANONICAL_CATALOG_DIGEST


@lru_cache(maxsize=131072)
def _work_metadata_cached(text: str) -> dict[str, Any]:
    work = canonical_work(text).as_dict()
    # The fingerprint groups same-work rows for price-conflict judgment,
    # so its op vocabulary must be the FAMILIES the retrieval boundary
    # uses - 'разваляне' (dismantle) and 'отстраняване' (demolish) are one
    # unmake family - and it must not record ancillary riders as identity
    # ('отстраняване' minting excavate would split the same removal work).
    # The stored work.operations keeps the precise ids for the gate.
    from app.modules.cost_match.vocab.operations_bg import (
        ANCILLARY_OPS, op_families,
    )
    hashed = dict(work)
    hashed['operations'] = sorted(
        op_families(set(work.get('operations') or ()) - ANCILLARY_OPS)
    )
    encoded = json.dumps(hashed, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return {'schema_version': catalog()['version'], 'catalog_digest': catalog_digest(), 'work': work,
            'fingerprint': sha256(encoded.encode('utf-8')).hexdigest(),
            'interpretation_status': 'deterministic_unverified'}


def work_metadata(text: str) -> dict[str, Any]:
    cached = _work_metadata_cached(text)
    return {**cached, 'work': dict(cached['work'])}
