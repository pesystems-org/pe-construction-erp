"""V2 signer - ``sign()`` turns how workers talk into what the work IS.

One pure, deterministic function: same text + same ``dict_hash`` ->
byte-identical signature. The lexical parse comes from ``canonical_work``
(the enumerated dictionary); this module re-projects it onto concept-IDs
and keeps the audit trail (``rules_fired``) the old pipeline dropped.

Signature = identity. Match-time judgement lives in ``gate.py``.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from functools import lru_cache

from app.modules.cost_match.bulgarian import (
    _LOCATION_RES,
    _MATERIAL_RES,
    _MIX_PHRASE_RE,
    parse_work,
    strip_boilerplate,
)
from app.modules.cost_match.hash_lane import extract_brands, resolve_chapter_family
from app.modules.cost_match.matcher import (
    _GENERIC_TERMS,
    _spec_values_overlap,
    canonical_tokens,
    normalize_text,
)
from app.modules.cost_match.vocab import dict_hash
from app.modules.cost_match.vocab.abbrevs_bg import reading_sources, readings_in
from app.modules.cost_match.vocab.attributes_bg import _ATTR_RE, attribute_classes
from app.modules.cost_match.vocab.boilerplate_bg import BOILERPLATE_FUNCTION
from app.modules.cost_match.vocab.materials_bg import MATERIAL_COVERS
from app.modules.cost_match.vocab.operations_bg import (
    ANCILLARY_OPS,
    SCOPE_TO_OP_CLASS,
)
from app.modules.cost_match.vocab.units_bg import normalize_unit
from app.modules.cost_match.work_catalog import canonical_work

# A token shaped like spec notation is evidence the spec fields already
# carry - never a word root.
_SPECISH_RE = re.compile(r"^\d|^\w*\d+\w*$|\d$")
# A dimension-label noun that introduces a number is a spec anchor - its
# value lands in ``specs``, so the label itself is claimed evidence, never
# residual demand ("на височ. 100мм", "с дебелина 5см").
_SPEC_LABEL_RE = re.compile(
    r"\b(височ\w*|височин\w*|дълж\w*|дължин\w*|широч\w*|ширин\w*|"
    r"дебелин\w*|диамет\w*|дълбочин\w*|клас\w*|класификаци\w*|"
    r"мощност\w*|производителност\w*|произв\w*|дебит\w*)\.?\s*[:=]?\s*\d", re.I)


@dataclass(frozen=True)
class Signature:
    """What a line IS - concept ids plus the roots kept for recall/debug."""

    dict_hash: str
    object_family: str | None
    object_head: str | None
    op_class: str | None
    operations: tuple[str, ...]
    unit_class: str | None
    specs: tuple[tuple[str, tuple[str, ...]], ...]
    materials: tuple[str, ...]
    readings: tuple[str, ...]
    attr_classes: tuple[str, ...]
    chapter: str | None
    word_roots: tuple[str, ...]
    rules_fired: tuple[str, ...]
    locations: tuple[str, ...] = ()
    inclusions: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()
    residual_terms: tuple[str, ...] = ()
    bundled_ops: tuple[str, ...] = ()
    object_locations: tuple[str, ...] = ()
    # Which thing of the family the row names (catalogue "kinds"); empty = the genus.
    object_kinds: tuple[str, ...] = ()
    # The words with which the row itself names the object (the family patterns' matches).
    object_name: tuple[str, ...] = ()

    def cell_key(self) -> tuple[str | None, str | None, str | None]:
        """The recall bucket: family + op-class + unit-class. ``gate``
        decides admission; the key only narrows the search space."""
        return (self.object_family, self.op_class, self.unit_class)

    def as_dict(self) -> dict:
        return asdict(self)


def _op_class(scope: str | None, operations: frozenset[str],
              obj: str | None = None) -> str | None:
    mapped = SCOPE_TO_OP_CLASS.get(scope)
    if mapped is not None:
        return mapped
    # Bill convention: "полагане/монтаж на X" on a purchasable object buys the
    # object - same price composition as the spelled-out "доставка и монтаж"
    # form. Labour classes (clean/repair/test/demolish/connect-to-existing)
    # and object-less install stay labour-on-existing.
    if "install" in operations and obj:
        return "BOTH"
    return "EXIST" if operations else None


def _word_roots(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Stemmed content roots plus the rules that shaped them.

    Spec-shaped tokens and function boilerplate are never roots; the
    dropped boilerplate is recorded as ``rules_fired`` evidence so the
    audit can see what identity the signer refused.
    """
    fired: list[str] = []
    roots: list[str] = []
    for token in canonical_tokens(text):
        if token in BOILERPLATE_FUNCTION or token in _GENERIC_TERMS:
            fired.append(f"boilerplate:{token}")
        elif _SPECISH_RE.match(token):
            fired.append(f"spec_token:{token}")
        else:
            roots.append(token)
    return tuple(roots), tuple(fired)


def _placed_roots(text: str, chapter: str | None) -> frozenset[str]:
    """Roots that a signature field already claimed - attributes, locations,
    abbreviation sources. They are placed evidence, so they may not also sit
    in ``residual_terms`` (residual = what the dictionary did NOT place).
    Concept-id roots like ``flooring`` stay: a foreign-family mention is
    context evidence, not a field of this row's own signature."""
    placed: set[str] = set()
    for m in _ATTR_RE().finditer(normalize_text(text)):
        placed.update(canonical_tokens(m.group(0)))
    for _name, pattern in _LOCATION_RES:
        for m in pattern.finditer(text):
            placed.update(canonical_tokens(m.group(0)))
    for source in reading_sources(text, chapter):
        placed.update(canonical_tokens(source))
    # Function boilerplate is placed too - into the refused-identity bucket
    # (rules_fired), so it may not sit in residual either. Contextual
    # boilerplate nouns (депо, транспорт) stay: outside the clause they
    # ARE work content.
    for token in normalize_text(text).split():
        if token in BOILERPLATE_FUNCTION:
            placed.update(canonical_tokens(token))
    # Stem-level admin/designator noise (the generic set): the surface-form
    # check above misses inflected stems („сметк", „помощ", „строител"), so
    # the same words must never sit in residual_terms either - they name
    # document structure, never work.
    placed.update(t for t in canonical_tokens(text) if t in _GENERIC_TERMS)
    # Prepared-mix phrases are claimed by the ``mortar`` material mint -
    # their binder words may not double-count as residual evidence.
    for m in _MIX_PHRASE_RE.finditer(text):
        placed.update(canonical_tokens(m.group(0)))
    # Brand vocabulary is a claimed material fact, never unexplained
    # residual: a brand named on only one side must stay neutral
    # (hash_lane brand-hold doctrine - absent on one side it neither
    # penalizes nor proves), so it may not sit in residual_terms as a
    # discriminating diff root.
    for _brand in extract_brands(text):
        placed.update(canonical_tokens(_brand))
    # Dimension labels introducing a numeric spec are spec evidence - the
    # value minted the spec field, so the label may not also demand residual
    # proof ("на височ. 100мм" claims "височ" into dim evidence, not demand).
    for m in _SPEC_LABEL_RE.finditer(text):
        placed.update(canonical_tokens(m.group(1)))
    # Words a material mint already claimed are placed evidence too - the
    # material's own naming span ("керамични" inside the brick mint) may
    # not also stand as unexplained residual demanding a diff proof.
    for _mat_value, _mat_pattern in _MATERIAL_RES:
        for m in _mat_pattern.finditer(text):
            placed.update(canonical_tokens(m.group(0)))
    return frozenset(placed)


@lru_cache(maxsize=131072)
def _sign_cached(text: str, unit: str | None, chapter: str | None) -> Signature:
    work = canonical_work(text)
    resolved_chapter = chapter or resolve_chapter_family(text)
    roots, fired = _word_roots(text)
    fired += tuple(f"abbr:{r}" for r in readings_in(text, resolved_chapter))
    # Attributes read the same normalized text the root pipeline reads -
    # abbreviations (``деб.`` -> ``дебелина``) must mint their attr class
    # instead of leaking the expanded stem into residual.
    attrs = attribute_classes(normalize_text(text))
    fired += tuple(f"attr:{a}" for a in attrs)
    # A root that resolves to the row's own family is placed evidence -
    # the word named the object itself ("табела" on a road_sign row is the
    # family said twice, not discriminating context). Foreign-family
    # concept roots stay: they are the co-presence channel.
    residual = (
        frozenset(t for t in work.residual_terms if not _SPECISH_RE.match(t))
        - _placed_roots(text, resolved_chapter)
        - {work.object}
    )
    if unit:
        fired += (f"unit:{unit}",)
    # The same parse canonical_work ran (both cached): the kind is read where the object was chosen.
    parsed = parse_work(strip_boilerplate(text)) if work.object else None
    kinds = tuple(sorted(parsed.kinds)) if parsed else ()
    name = tuple(sorted(parsed.name)) if parsed else ()
    fired += tuple(f"kind:{k}" for k in kinds)
    return Signature(
        dict_hash=dict_hash(),
        object_family=work.object,
        object_head=f"{work.object}:{'+'.join(kinds)}" if kinds else work.object,
        op_class=_op_class(work.scope, work.operations, work.object),
        operations=tuple(sorted(work.operations)),
        unit_class=normalize_unit(unit),
        specs=tuple(
            sorted((cls, tuple(sorted(values))) for cls, values in work.specs.items())
        ),
        materials=tuple(sorted(work.materials)),
        readings=readings_in(text, resolved_chapter),
        attr_classes=attrs,
        chapter=resolved_chapter,
        word_roots=roots,
        rules_fired=tuple(fired),
        locations=tuple(sorted(work.locations)),
        inclusions=tuple(sorted(work.inclusions)),
        exclusions=tuple(sorted(work.exclusions)),
        residual_terms=tuple(sorted(residual)),
        bundled_ops=tuple(sorted(work.bundled_ops)),
        object_locations=tuple(sorted(work.object_locations)),
        object_kinds=kinds,
        object_name=name,
    )


def sign(text: str | None, unit: str | None = None,
         chapter: str | None = None) -> Signature:
    """``text`` -> :class:`Signature`. Deterministic per ``dict_hash``."""
    return _sign_cached(text or "", unit or None, chapter or None)


# ── Gate helpers shared with gate.py (kept beside the fields they read) ──

def declared_specs(sig: Signature) -> dict[str, set[str]]:
    return {cls: set(values) for cls, values in sig.specs}


def spec_conflict(a: Signature, b: Signature) -> str | None:
    """First spec class where both sides declare and the values disagree.

    Silence on one side is never a conflict - an undeclared spec is weaker
    evidence, not different work.
    """
    qa, qb = declared_specs(a), declared_specs(b)
    for cls in sorted(set(qa) & set(qb)):
        if qa[cls] and qb[cls] and not _spec_values_overlap(qa[cls], qb[cls]):
            return cls
    return None


_MOUNT_TAIL_OPS = frozenset({"install", "pull", "connect", "reinstall", "demolish", "dismantle"})
# Families where a second op is a stage of one priced work cycle, never
# extra scope: striking is the second half of every erect line (formwork
# and scaffold are temporary by definition).
_STRIKE_PHASE_FAMILIES = frozenset({"formwork", "scaffold"})
# Grading bundled into a compaction line on a soil bed is the prep phase
# of the same line ("подравняване и уплътняване на земно легло" is one
# norm position); a standalone "Планиране на терен" keeps level as its
# headline because no compact op rides alongside.
_LEVEL_PHASE_FAMILIES = frozenset({"earthwork", "subbase"})


def primary_ops(sig: Signature) -> frozenset[str]:
    """Operations minus the ancillary family - the veto sees the real work.
    Ancillary ops ride inside bigger lines (``изкоп`` inside ``монтаж на
    тръба``); but when they are the only ops present they ARE the work -
    a bare ``Изкоп`` line's head op is ``excavate``, not silence.
    Ops that live only inside the bundled ``вкл.`` tail are scope detail
    too (``мазилка вкл. грундиране`` is a plaster line, not a priming ask),
    so ``bundled_ops`` never headline either."""
    ops = frozenset(sig.operations) - frozenset(getattr(sig, "bundled_ops", ()) or ())
    if not ops:
        tail = frozenset(getattr(sig, "bundled_ops", ()) or ())
        if getattr(sig, "op_class", None) in {"SUPPLY", "BOTH"} and tail & _MOUNT_TAIL_OPS:
            # A supply clause whose whole labour lives in the вкл. tail
            # headlines that labour: "Доставка на пейки вкл. монтаж" prices
            # supply+install - the bundled op is not a sub-step of stated
            # work, it is the labour half the supply class already proved.
            # "мазилка вкл. грундиране" keeps prime bundled: a work-product
            # head bundles its sub-steps, never promotes them.
            ops = tail
    # Phase-ops are stages of one priced work cycle, not extra scope. A
    # candidate doing erect+strike, grade+compact, or place-rebar carries
    # the SAME op the query asks for plus its sibling phase - treating the
    # phase as divergent scope vetoes literal same work.
    fam = str(sig.object_family or "")
    if fam == "reinforcement" and "reinforce" in ops:
        # Placing reinforcement IS reinforcing - "доставка и монтаж на
        # армировка" and bare "Армировка" price the same labour.
        ops = ops - {"install"}
    if "compact" in ops and fam in _LEVEL_PHASE_FAMILIES:
        ops = ops - {"level"}
    if ops & {"install", "reinstall"} and fam in _STRIKE_PHASE_FAMILIES:
        ops = ops - {"dismantle"}
    # "свързване" riding an install/pull/bore line is the termination
    # phase of that install, never extra scope - a camera or cable row
    # that states hookup and a row that doesn't are the same priced item.
    # A lone "свързване на табло" keeps connect as its headline.
    if ops & {"install", "pull", "bore", "reinstall"}:
        ops = ops - {"connect"}
    # "пуск/изпитване" riding an install/pull/bore line is the
    # commissioning phase of that same install cycle - "доставка, монтаж
    # и пуск на инсталация" prices the installed work, not a test-only
    # line's divergent direction. A lone "изпитване" keeps test as its
    # headline.
    if ops & {"install", "pull", "bore", "reinstall"}:
        ops = ops - {"test"}
    # install as generic wrapper: when the method op names the work
    # ("полагане на битумен грунд" is priming, "направа на шлайфан бетон"
    # is polishing), install adds no scope the method doesn't already
    # carry. Restricted to families where the method IS the object -
    # "монтаж и полиране на настилка" keeps both (real two-phase scope).
    if "prime" in ops and fam == "primer":
        ops = ops - {"install", "reinstall"}
    if "polish" in ops and fam in {"concrete", "concrete_slab", "concrete_floor"}:
        ops = ops - {"install", "reinstall"}
    stripped = ops - ANCILLARY_OPS
    return stripped if stripped else ops


__all__ = [
    "Signature", "sign", "declared_specs", "spec_conflict", "primary_ops",
    "MATERIAL_COVERS",  # re-export for gate.py convenience
]
