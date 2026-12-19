"""V2 gate - the ordered vetoes that decide whether two signatures share
one semantic cell. A candidate that survives every veto is a VOTER; one
that fails is OUT with a named reason. There is no score inside a veto.

Veto order is cheap-to-expensive and each reason code surfaces on the
proposal card, so an auditor can replay why a row was refused.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from app.modules.cost_match.sign import (
    Signature,
    declared_specs,
    primary_ops,
    spec_conflict,
)
from app.modules.cost_match.bulgarian import _MATERIAL_RES, PURPOSE_MARK, THING_MARK
from app.modules.cost_match.vocab.materials_bg import material_covers
from app.modules.cost_match.work_catalog import (
    family_kind_ids,
    is_work_family,
    may_be_one_work,
    names_are_species,
    names_must_cover,
)
from app.modules.cost_match.vocab.objects_bg import ACCESSORY_SCOPE_ROOTS
from app.modules.cost_match.vocab.operations_bg import (
    ANCILLARY_OPS,
    op_classes_compatible,
)
from app.modules.cost_match.vocab.synonyms_bg import (
    family_entailed_residuals,
    sibling_forms,
)

# Residual-word tolerance (BUGHUNT F5, 2026-11-23): bill text is typed by hand. Same-work
# pairs were vetoed on "цветно"/"цвятно", "гъвкав"/"гъвкъв", "горещопоц."/"горещопоцинкована"
# and Latin-for-Cyrillic lookalikes ("PP" vs "РР"). A residual word counts as covered when
# the other side carries it with lookalikes folded, with ONE letter different (6+ letters),
# or as a truncation sharing 6+ leading letters. Short words stay exact.
_LOOKALIKE = str.maketrans("aceopxykmtbh", "асеорхукмтвн")
_NEAR_MIN = 6


def _one_edit(a: str, b: str) -> bool:
    """True when a and b differ by exactly one insertion, deletion or substitution."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1:] == b[i + 1:]
    return a[i:] == b[i + 1:]


@lru_cache(maxsize=262144)
def _fold_word(word: str) -> str:
    """Lowercase + Latin-lookalike fold, once per distinct word (perf Tier A2, 2026-11-23:
    the per-term x per-cover-word refold was 15 M translate calls on a 667-line run)."""
    return word.lower().translate(_LOOKALIKE)


def _near_covered(term: str, cover) -> bool:
    t = _fold_word(term)
    for c in cover:
        c2 = _fold_word(str(c))
        if t == c2:
            return True
        if len(t) >= _NEAR_MIN and len(c2) >= _NEAR_MIN:
            if _one_edit(t, c2):
                return True
            k = min(len(t), len(c2))
            if k >= _NEAR_MIN and t[:k] == c2[:k]:
                return True
    return False


def _covered(terms, cover) -> bool:
    return all(t in cover or _near_covered(t, cover) for t in terms)

# Families priced on either side of the area/volume fold: brickwork is per
# m² by doctrine, and layered earthwork (topsoil strip by depth, excavation
# by thickness) prices per m³ or per m²-of-depth - the depth spec, not the
# unit letter, carries the quantity.
_CROSS_DIM_FAMILIES = frozenset({"masonry", "earthwork"})
_CROSS_DIM = frozenset({("area", "volume"), ("volume", "area")})

# Spec classes that NAME the product variant: a pipe's Ф1000 and a cable's
# 3x1.5 section are the work's identity, not an adjustment - a row silent
# on a class the query declares cannot prove same-work on that dimension.
# The same holds for equipment ratings: a 3200 m³/h recuperator and a 150
# m³/h wall unit are different machines, a 40A and a 400A breaker different
# products, an 8-circuit collector and a 2-circuit one different sizes.
# Adjustment classes (dim_len, mpa, concrete class, pressure_pa, voltage...)
# stay conflict-only: silence there is weaker evidence, not different work.
# ``gang_count`` stays conflict-only: it mints on every arity adjective
# (``двоен``, ``единичн``, ``троен``) in any domain - as a silence-veto it
# starves ordinary lines (двоен гипсокартон, троен умивалник) whose corpus
# simply omits arity. Declared-vs-declared arity mismatch still vetoes.
# ``wattage``/``power``/``amperage``/``poles``/``cable_section``/
# ``cable_cores`` also stay conflict-only (measured on the affected-line
# counterfactual, old-vs-new identity set over the same index): spec
# declaration on those axes correlates with supply-priced rows - vendors
# spec premium products while install-labour rows stay silent - so a
# silence-veto selected the expensive pool (6W fixture median 31.6 ->
# 143.5) while healing almost nothing (wattage 11 broke/1 heal, power
# 9/1, cable axes 4+4/1, amps+poles 3/0). Declared-vs-declared rating
# mismatch still vetoes; silence is weaker evidence, not different work.
_IDENTITY_SPECS = frozenset({
    "diameter", "dn", "section", "layers",
    "flow_m3h", "flow_m3d", "milliamps", "volume_l", "sections",
    "circuits",
})

# Attr-class prefixes that name a VALUE DIMENSION: within one dimension
# (state_*, temp_*) the values contradict each other, so a row carrying a
# different value of a dimension the query asserts cannot prove same-work.
_VALUE_ATTR_DIMS = frozenset({"state", "temp", "arity", "glazing", "orient",
                              "opening", "door_class", "cargo"})

# ``mortar`` is a binder GENUS, not a species: asking "цименто-пясъчен
# разтвор" prices the same patching work as a вароциментова мазилка row.
# Any binder declaration covers it, and a mortar-family row (plaster,
# masonry, screed) is mortar work even when silent on materials.
_MORTAR_BINDERS = frozenset({"mortar", "cement", "sand", "lime", "gypsum",
                             "lime_cement"})
# Materials a family carries INTRINSICALLY: a plaster/masonry/screed row
# is mortar work even silent on materials, and a putty/plaster row is the
# polymer-modifier pool ("полимерна шпакловка" prices against the same
# corpus as plain "шпакловане").
_INTRINSIC_MATERIALS = {
    "mortar": frozenset({"plaster", "masonry", "screed"}),
    "polymer": frozenset({"putty", "plaster"}),
    # Latex is the conventional topcoat of the reveal-finish bundle - a
    # reveal row silent on latex is still the same priced work. NOT
    # intrinsic to paint: there the species IS the price.
    "latex": frozenset({"window_reveal"}),
}

# Families whose work is intrinsically temporary-cycle: a scaffold or
# formwork line's "монтаж и демонтаж" prices the erection AND the
# dismantling, so an install-only row is never the same scope. Everywhere
# else "доставка, монтаж и демонтаж" is the replacement cycle - the
# demolition half is usually priced on its own bill line and the install
# is the dominant priced component.
_DEMOLISH_INTRINSIC = frozenset({"scaffold", "formwork"})
# Work against or on an existing object prices differently than creating
# it - an op-silent query ("Мозаечна мазилка 1,5мм") never asks these.
_DIVERGENT_OPS = frozenset({"demolish", "dismantle", "repair", "clean", "test", "polish", "reinforce", "reconnect"})

# Ops that are the priced identity itself when a line carries no real
# headline op: a bare "Изкоп" line's excavate IS the work, never a bundled
# mention. Between such standalone earthwork lines, dig/fill distinctions
# veto; rideable ops (haul/load/compact riding inside the same headline
# work) still forgive.
_STANDALONE_PRICED_OPS = frozenset({"excavate", "fill", "backfill", "level", "prepare"})

# Constituent roots: words naming parts a composite work is made of. When
# they survive to residual they arrived as context (the priced object would
# have claimed the head slot), and a composite-system ask must not demand a
# row prove each screw, mesh or frame it implies - "XPS система вкл. дюбели,
# мрежа" prices off a plain insulation row, and "фасада AL профил" off a
# facade row built differently. The family's own rows still head these
# words, so a bare "дюбели" line keeps its identity.
_CONSTITUENT_ROOTS = frozenset({
    # Stems and their canonical concept-ids: canonical_tokens may yield
    # either form, so a constituent must be masked under both spellings.
    "профил", "profile", "конструкци", "construction", "structure",
    "дюбел", "dowel", "мреж", "mesh", "фибромреж", "fibromesh",
    "крепеж", "fastener", "анкер", "anchor", "ламел", "lamella",
    "уплътнителн", "фуг", "лепил", "adhesive", "ръце", "слои",
    "укрепващ", "армир", "подсуш", "sealant", "tape", "лента",
    "решетк", "grate", "putty",
})

# Closure consumables ride inside the priced assembly - "уплътнителна лента"
# on a window sill is bedding material the sill price already carries, the
# same class as adhesive in a tile line. A line whose object IS the
# consumable still heads its own family, so the demand only softens when the
# material arrived as a component of a bigger priced thing.
_CONSUMABLE_MATERIALS = frozenset({"tape", "sealant", "gasket"})


@dataclass(frozen=True)
class VoterVerdict:
    in_cell: bool
    veto: str | None  # the reason code that refused the candidate


@dataclass(frozen=True)
class GateStep:
    """One evaluated gate stage - the audit row ``gate(trace=True)`` emits.

    ``gate`` is the stage's stable id; ``veto`` is the exact reason code the
    refusing stage produced (head:detail, the same string non-trace callers
    get on ``VoterVerdict.veto``); ``evidence`` is the human-readable form of
    that detail for the match_trace card. ``result`` is ``pass`` or ``veto``
    - the run stops at the first veto, so the step list IS the real gate
    run, not a replayed approximation.
    """

    gate: str
    result: str  # "pass" | "veto"
    veto: str | None = None
    evidence: str | None = None


_IN = VoterVerdict(True, None)

# Pass steps carry no per-pair data, and GateStep is frozen: one shared instance per stage
# instead of a fresh object for every passed stage of every gate call (perf Tier A1,
# 2026-11-23 - 21.5 M throwaway objects on a 667-line run).
_PASS = {g: GateStep(g, "pass") for g in ('family', 'family_proof', 'object_kind', 'identity', 'op_class', 'unit_class', 'spec_window', 'spec_presence', 'chapter', 'op_direction', 'op_scope', 'material', 'object_location', 'attr_conflict', 'residual_proof', 'residual', 'accessory_scope')}


def _same_root(a: str, b: str) -> bool:
    """One word in two forms: тръба/тръби/тръбна, изкоп/изкопаване, кофраж/кофражна, улук/улуци,
    знак/знаци, шина/шини."""
    if a == b:
        return True
    k = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        k += 1
    if k >= 4 or _name_stem(a) == _name_stem(b):
        return True
    # a typing slip in a long word: контрукция / конструкция
    return len(a) >= _NEAR_MIN and len(b) >= _NEAR_MIN and _one_edit(a, b)


_NAME_ENDINGS = ("овете", "ите", "ове", "ата", "ото", "ият", "ия", "ът", "та", "то", "те",
                 "и", "а", "о", "е", "я", "ъ")
_PLURAL_SOFTENING = {"ц": "к", "з": "г"}


@lru_cache(maxsize=65536)
def _name_stem(word: str) -> str:
    """The word without its ending, the plural's softened consonant restored (улуци -> улук)."""
    for ending in _NAME_ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[:-len(ending)]
            break
    if word.endswith("ен") and len(word) >= 5:
        word = word[:-2] + "н"  # the adjective's fleeting vowel: пътен / пътна / пътни
    return word[:-1] + _PLURAL_SOFTENING.get(word[-1], word[-1])


@lru_cache(maxsize=262144)
def _names_agree(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """Two rows name the object alike when one side's naming words are all found (by root) on the
    other: "плочи" agrees with "настилка от тактилни плочи", not with "паркет". A side that names
    nothing proves nothing against the other."""
    if not a or not b:
        return True
    return (all(any(_same_root(w, v) for v in b) for w in a)
            or all(any(_same_root(w, v) for v in a) for w in b))


@lru_cache(maxsize=262144)
def _name_covered(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """Every naming word of ``a`` is found (by root) among the naming words of ``b``."""
    return all(any(_same_root(w, v) for v in b) for w in a)


def _species_agree(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """A species is its Latin name: every Latin-script naming word of ``a`` must be on ``b`` ("Spiraea
    billardii" is not "Spiraea x Vanhouttei"). The other words ("храсти", "дървета") name the genus of the
    work and agree as in any family."""
    latin = tuple(w for w in a if w.isascii())
    if latin and not _name_covered(latin, b):
        return False
    return _names_agree(tuple(w for w in a if not w.isascii()), tuple(w for w in b if not w.isascii()))


def _families_conflict(a: Signature, b: Signature) -> bool:
    """Different families conflict unless BOTH sides mention the other's
    family - genuine multi-object lines carry both families in their own
    text. A one-sided mention is context ("изкоп за легло под НАСТИЛКА"
    names the floor the bedding serves); it does not make flooring rows
    the same work. Location-placed concepts never count as evidence: a
    location says WHERE the work happens ("шпакловка по тавани" is putty
    ON a ceiling substrate), not WHAT the work is - a ceiling-construction
    row cannot prove putty identity through the query's substrate word."""
    if not (a.object_family and b.object_family) or a.object_family == b.object_family:
        return False
    # What a line only bundles past its "включително" is scope it carries along, not a second object
    # it prices: "тръби, включително топлоизолация" is a pipe line and may not vote for a line that
    # asks the insulation of pipes.
    a_mentions = (set(a.residual_terms) | set(a.word_roots)) - set(a.locations) - set(a.inclusions)
    b_mentions = (set(b.residual_terms) | set(b.word_roots)) - set(b.locations) - set(b.inclusions)
    if b.object_family in a_mentions and a.object_family in b_mentions:
        # ... and even then only where the two families can be one work read from two ends ("фаянсова
        # облицовка" / "облицовка от фаянсови плочки", "разкъртване на настилка" / "настилка -
        # разкъртване"). "Тръба с топлоизолация" and "топлоизолация на тръби" also name each other
        # and are two different things (operator ruling 2026-12-03: unproven does not vote).
        return not may_be_one_work(a.object_family, b.object_family)
    return True


def _units_compatible(a: Signature, b: Signature) -> bool:
    if not (a.unit_class and b.unit_class) or a.unit_class == b.unit_class:
        return True
    if (a.unit_class, b.unit_class) in _CROSS_DIM:
        fams = {a.object_family, b.object_family}
        return bool(fams & _CROSS_DIM_FAMILIES)
    return False


def effective_query_op_class(q_sig: Signature) -> str | None:
    """The query's op-class as the op_class stage reads it (a verbless object line
    claims BOTH). Shared with index.voters_in's group pre-check so the two can
    never disagree."""
    return q_sig.op_class or (
        "BOTH" if q_sig.object_family and not q_sig.operations else None
    )


def admits_cell_key(q_sig: Signature, r_sig: Signature) -> bool:
    """The gate stages that read ONLY the row's (family, op-class, unit-class):
    family_proof, op_class, unit_class. False here means gate() vetoes the row
    at one of those stages; True decides nothing (the full gate still runs).
    Rows sharing that key share this answer, so voters_in evaluates it once
    per key (perf, 2026-11-23)."""
    if bool(q_sig.object_family) != bool(r_sig.object_family):
        return False
    if not op_classes_compatible(effective_query_op_class(q_sig), r_sig.op_class):
        return False
    return _units_compatible(q_sig, r_sig)


def _split_thing(name) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(the words that name the object, the words that name a thing FOR it)`` - the second kind is
    stored with ``THING_MARK`` in front ("§уплътнител" beside "шахта" and the purpose mark)."""
    plain = tuple(w for w in name if not w.startswith(THING_MARK))
    thing = tuple(w[len(THING_MARK):] for w in name if w.startswith(THING_MARK))
    return plain, thing


@lru_cache(maxsize=262144)
def _things_agree(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """Two purpose-marked rows name the same thing when they share a word for it (by root). The words of
    a thing are loose - a size mark or an abbreviation rides along ("нова кан. РР" / "нова кан. същ.") -
    so one shared word is enough and only a pair with NO common word is another thing (measured
    2026-12-04: asking for a subset refused the same connection work and a guard set for its own box)."""
    return any(_same_root(w, v) for w in a for v in b)


def kind_verdict(q_kinds, r_kinds) -> str | None:
    """The kind law for two readings of ONE object family: ``kind_unproven`` when the asking side names a
    kind and the other names none (silence proves nothing), ``kind_mismatch`` when both name kinds and
    share none, None otherwise. One rule for the price gate and for the norm / analysis lane."""
    if q_kinds and not r_kinds:
        return "kind_unproven"
    if q_kinds and set(q_kinds).isdisjoint(r_kinds):
        return "kind_mismatch"
    return None


def object_proof(q_sig: Signature, r_sig: Signature) -> GateStep | None:
    """The veto of the ``object_kind`` stage for this pair, or None when the candidate names the same thing.

    The norm / analysis scorers apply its kind law (``kind_verdict``) to their own candidates.
    """
    q_kinds = getattr(q_sig, "object_kinds", ()) or ()
    r_kinds = getattr(r_sig, "object_kinds", ()) or ()
    q_name, q_thing = _split_thing(getattr(q_sig, "object_name", ()) or ())
    r_name, r_thing = _split_thing(getattr(r_sig, "object_name", ()) or ())
    if q_sig.object_family and q_sig.object_family == r_sig.object_family:
        q_for = PURPOSE_MARK in q_name
        r_for = PURPOSE_MARK in r_name
        if q_for != r_for:
            # one side names the thing, the other a thing FOR it: "пилон" and "стойка за пилон"
            return GateStep(
                "object_kind", "veto",
                f"name_mismatch:{' '.join(q_name)}:{' '.join(r_name)}",
                f"{q_sig.object_family}: one side names the object itself, the other a thing for it",
            )
        if q_for and q_thing and r_thing and not _things_agree(q_thing, r_thing):
            # both name a thing FOR the object and share no word for it: "уплътнител за шахта" and
            # "бетонен пръстен за шахта". A side whose thing has no clean name proves nothing here.
            return GateStep(
                "object_kind", "veto", f"name_mismatch:{' '.join(q_thing)}:{' '.join(r_thing)}",
                f"{q_sig.object_family}: a thing for it - query names {list(q_thing)}, candidate {list(r_thing)}",
            )
        verdict = kind_verdict(q_kinds, r_kinds)
        if verdict == "kind_unproven":
            return GateStep(
                "object_kind", "veto", f"kind_unproven:{'+'.join(q_kinds)}",
                f"{q_sig.object_family}: query names {list(q_kinds)}, candidate names no kind",
            )
        if verdict == "kind_mismatch":
            return GateStep(
                "object_kind", "veto", f"kind_mismatch:{'+'.join(q_kinds)}:{'+'.join(r_kinds)}",
                f"{q_sig.object_family}: query names {list(q_kinds)}, candidate names {list(r_kinds)}",
            )
        if not q_kinds:
            if q_name and not r_name:
                # The row has no word of its own for the object - it is in the family only by its
                # material ("асфалтобетон", "ламинат", "винилови плочи") or by a mark. It proves the
                # line's object only when the line states that material: "настилка от ламиниран
                # паркет" takes "паркет ламиниран", "тактилни плочи" does not take "винилови плочи".
                q_mat, r_mat = set(q_sig.materials), set(r_sig.materials)
                if not (q_mat & material_covers(r_sig.materials) or r_mat & material_covers(q_sig.materials)):
                    return GateStep(
                        "object_kind", "veto", f"name_unproven:{' '.join(q_name)}",
                        f"{q_sig.object_family}: query names it {list(q_name)}, candidate names no object "
                        f"word and shares no material ({sorted(q_mat)} vs {sorted(r_mat)})",
                    )
            else:
                # A row that names a kind where the line names only the family is a species of the
                # asked genus - but it must still carry the line's own words ("кабел" takes "кабел
                # СВТ", not a row that says only "СВТ").
                if names_are_species(q_sig.object_family):
                    agree = _species_agree(tuple(q_name), tuple(r_name))
                else:
                    agree = (_name_covered(q_name, r_name) if r_kinds or names_must_cover(q_sig.object_family)
                             else _names_agree(q_name, r_name))
                if not agree:
                    return GateStep(
                        "object_kind", "veto", f"name_mismatch:{' '.join(q_name)}:{' '.join(r_name)}",
                        f"{q_sig.object_family}: query names it {list(q_name)}, candidate {list(r_name)}",
                    )
    elif q_kinds and q_sig.object_family and r_sig.object_family:
        # A row of another family (the two-ends exemption of the family stage). Where it names a kind
        # the line's family also knows ("фрезоване" against "разкъртване"), the kinds decide. Where it
        # names none, it cannot prove the kind the line names - unless the line's family is a WORK
        # ("разкъртване на настилка"): then the row carries that work in its own operations.
        comparable = set(r_kinds) & family_kind_ids(q_sig.object_family)
        if comparable and comparable.isdisjoint(q_kinds):
            return GateStep(
                "object_kind", "veto", f"kind_mismatch:{'+'.join(q_kinds)}:{'+'.join(sorted(comparable))}",
                f"{q_sig.object_family}: query names {list(q_kinds)}, candidate ({r_sig.object_family}) {sorted(comparable)}",
            )
        if not comparable and not is_work_family(q_sig.object_family):
            return GateStep(
                "object_kind", "veto", f"kind_unproven:{'+'.join(q_kinds)}",
                f"{q_sig.object_family}: query names {list(q_kinds)}, candidate is of family {r_sig.object_family!r}",
            )
    return None


def _gate_steps(q_sig: Signature, r_sig: Signature):
    """The ordered veto stages, yielded as they evaluate.

    Each stage yields one :class:`GateStep` and returns on veto, so a
    consumer that iterates sees every checked gate in order plus the one
    that refused (or all passes for a voter). ``gate`` itself iterates
    this - the trace and the boolean verdict come from the same run.
    """
    if _families_conflict(q_sig, r_sig):
        yield GateStep(
            "family", "veto", f"family_mismatch:{q_sig.object_family}:{r_sig.object_family}",
            f"object family {q_sig.object_family!r} vs {r_sig.object_family!r}",
        )
        return
    yield _PASS["family"]
    # Unproven vetoes: a voter must carry positive evidence of the asked
    # work. Silence is not agreement - a row that never signed an object
    # family ("Пясък", "БЕТОНОВОЗ") or a query that names no object cannot
    # prove same-work, so the silent pair goes to the drawer, not the
    # median. Symmetric: whichever side is silent, identity is unproven.
    if bool(q_sig.object_family) != bool(r_sig.object_family):
        yield GateStep(
            "family_proof", "veto", f"family_unproven:{q_sig.object_family}:{r_sig.object_family}",
            f"object family proven on one side only ({q_sig.object_family!r} vs {r_sig.object_family!r})",
        )
        return
    yield _PASS["family_proof"]
    # A query carrying neither family nor residual is a bare code or noise -
    # "C.3.1" has no work identity, so EVERY silent row looks compatible.
    # Two empties are not evidence of anything: unresolved, not a median.
    # Word-roots are the exception: a terse line that signs no family still
    # carries its whole identity in its roots - "ЗАСИПВАНЕ С ТРАМБОВАНЕ" is
    # identical to the corpus row it names. A row containing every query
    # root is the same work said back, so the roots prove what the family
    # field could not. The >=2 floor keeps a lone root ("изкоп") from
    # standing for whole families; locations never count - where is not
    # what. Every later gate (op-class, unit, spec) still runs unchanged.
    if not q_sig.object_family and not q_sig.residual_terms:
        q_roots = set(q_sig.word_roots) - set(q_sig.locations or ())
        row_roots = (set(r_sig.word_roots) | set(r_sig.residual_terms)) - set(
            r_sig.locations or ()
        )
        proven = (len(q_roots) >= 2 and q_roots <= row_roots) or (
            # Terse lines carry their whole identity in one root: an exact
            # root-set match is the same sparse work said back ("ЗАТРЕВЯВАНЕ"
            # answers "Затревяване"). A lone root may still not CONTAIN into
            # a richer row - "изкоп" alone names no diggable object.
            bool(q_roots) and q_roots == row_roots
        )
        if not proven:
            yield GateStep(
                "identity", "veto", "identity_unproven",
                "query signed no object family and no residual terms",
            )
            return
        yield GateStep(
            "identity", "pass",
            f"roots_identity:{','.join(sorted(q_roots))}",
            "identity proven by word-roots containment",
        )
    else:
        yield _PASS["identity"]
    # Bill convention, query side only: a verbless object line is a work
    # order for delivery+installation - "спирателни кранове ф1/2" [бр.]
    # prices the mounted valve, it does not mean "direction unknown".
    # The query therefore claims BOTH so labour-on-existing (EXIST:
    # level/haul-only/repair) and delivery-only (SUPPLY) rows may not
    # vote. Corpus rows keep their honest-neutral None: a bare corpus
    # row is genuinely ambiguous (it may be a supply price), so the
    # default is never minted onto stored signatures.
    eff_q_class = effective_query_op_class(q_sig)
    if not op_classes_compatible(eff_q_class, r_sig.op_class):
        yield GateStep(
            "op_class", "veto", f"opclass_mismatch:{eff_q_class}:{r_sig.op_class}",
            f"op-class {eff_q_class!r} vs {r_sig.op_class!r}",
        )
        return
    yield _PASS["op_class"]
    if not _units_compatible(q_sig, r_sig):
        yield GateStep(
            "unit_class", "veto", f"unit_mismatch:{q_sig.unit_class}:{r_sig.unit_class}",
            f"unit class {q_sig.unit_class!r} vs {r_sig.unit_class!r}",
        )
        return
    yield _PASS["unit_class"]
    conflict = spec_conflict(q_sig, r_sig)
    if conflict:
        q_decl, r_decl = declared_specs(q_sig), declared_specs(r_sig)
        yield GateStep(
            "spec_window", "veto", f"spec_conflict:{conflict}",
            f"{conflict}: query {sorted(q_decl.get(conflict) or [])} vs candidate {sorted(r_decl.get(conflict) or [])}",
        )
        return
    yield _PASS["spec_window"]
    missing = sorted(
        cls for cls in declared_specs(q_sig).keys() & _IDENTITY_SPECS
        if cls not in declared_specs(r_sig)
    )
    if missing:
        yield GateStep(
            "spec_presence", "veto", f"spec_unproven:{','.join(missing)}",
            f"candidate silent on identity spec(s): {', '.join(missing)}",
        )
        return
    yield _PASS["spec_presence"]
    if (
        q_sig.chapter
        and r_sig.chapter
        and q_sig.chapter != r_sig.chapter
    ):
        yield GateStep(
            "chapter", "veto", f"chapter_mismatch:{q_sig.chapter}:{r_sig.chapter}",
            f"chapter {q_sig.chapter!r} vs {r_sig.chapter!r}",
        )
        return
    yield _PASS["chapter"]
    q_ops, r_ops = primary_ops(q_sig), primary_ops(r_sig)
    # A bare family/material line is op-silent by grammar, not by meaning:
    # "Мозаечна мазилка водоустойчива 1,5мм" [м2] asks the applied-plaster
    # price, and rows carrying constructive ops (install, prime) ARE that
    # price. Divergent-direction work (demolish, repair, clean) on the
    # same object is still different work and stays vetoed.
    silent_q = not q_ops and bool(r_ops) and r_ops.isdisjoint(_DIVERGENT_OPS)
    if bool(q_ops) != bool(r_ops):
        if silent_q:
            pass
        elif not q_ops:
            yield GateStep(
                "op_direction", "veto",
                f"op_incompatible:{','.join(sorted(r_ops & _DIVERGENT_OPS))}",
                f"query op-silent; candidate divergent op(s): {','.join(sorted(r_ops & _DIVERGENT_OPS))}",
            )
            return
        else:
            yield GateStep(
                "op_direction", "veto",
                f"op_unproven:{','.join(sorted(q_ops))}:{','.join(sorted(r_ops))}",
                f"query op(s) {sorted(q_ops)} not proven by candidate op(s) {sorted(r_ops)}",
            )
            return
    yield _PASS["op_direction"]
    # Real ops must agree modulo bundled ancillary ops: a row performing
    # extra REAL work (install+repair patching vs install-only new paving)
    # or missing asked-for real work is a different priced item. Ancillary
    # ops (haul/load/clean riding inside a bigger line) never split a cell.
    # Forgiveness covers rideable ops only: when both sides' ops are
    # entirely ancillary, primary_ops kept them as the headline work, so
    # dig vs fill vs backfill is a different priced item and must veto.
    # Lines with a real headline op never reach this subtraction with
    # ancillary members - primary_ops already stripped them.
    extra = (q_ops ^ r_ops) - (ANCILLARY_OPS - _STANDALONE_PRICED_OPS)
    # Rider forgiveness needs a shared standalone headline: "изкоп с натоварване и
    # превоз" vs "изкоп" share excavate, so load/haul ride along. When NEITHER side
    # carries a standalone priced op, the riders ARE the work - "Превоз на земни маси"
    # vs "Уплътняване на земни почви" vs "Натоварване с багер" are separate bill
    # positions and must not collapse to an empty op set (BUGHUNT F6, 2026-11-23).
    if not (q_ops & _STANDALONE_PRICED_OPS) and not (r_ops & _STANDALONE_PRICED_OPS):
        extra = q_ops ^ r_ops
    # Replacement-cycle forgiveness: when the query bundles "демонтаж" into
    # an install line on permanent work, an install-only row is still the
    # same priced item - the removal scope is forgiven (never the reverse:
    # a row doing extra demolition the query didn't ask for stays vetoed).
    if (extra & {"demolish", "dismantle"}
            and (q_ops & {"demolish", "dismantle"})
            and "install" in r_ops
            and str(q_sig.object_family) not in _DEMOLISH_INTRINSIC):
        extra = extra - {"demolish", "dismantle"}
    # A silent-query row already proved constructive direction above; its
    # whole op set is "extra" by subtraction only, not by meaning.
    if extra and not silent_q:
        yield GateStep(
            "op_scope", "veto", f"op_incompatible:{','.join(sorted(extra))}",
            f"different op scope - asymmetric real op(s): {','.join(sorted(extra))}",
        )
        return
    yield _PASS["op_scope"]
    # Material evidence: parquet and asphalt are both "flooring", but they
    # are different work at different prices. Every material the query
    # names must be covered by the row's declared materials (the materonym
    # graph expands compounds to constituents); a row silent on material
    # covers nothing - drawer, not median. A query naming no material asks
    # the genus - every declared material is a species and stays a voter.
    q_mat = set(q_sig.materials)
    # Closure consumables minted as ride-along components never demand -
    # the sill's sealing strip is bundled bedding, not a material ask.
    # The guard holds only when the ask heads a real priced object; a line
    # that IS the consumable keeps the material demand.
    if q_sig.object_family:
        q_mat -= _CONSUMABLE_MATERIALS
    for genus, families in _INTRINSIC_MATERIALS.items():
        if genus in q_mat and str(r_sig.object_family) in families:
            q_mat.discard(genus)
    if ("mortar" in q_mat
            and set(r_sig.materials) & _MORTAR_BINDERS):
        q_mat.discard("mortar")
    uncov = q_mat - material_covers(r_sig.materials)
    # A material the row carries inside its bundled ``вкл.`` scope is still
    # material evidence - inclusion roots are stems the material patterns
    # match directly ("вкл. гипсова шпакловка" proves gypsum).
    if uncov and r_sig.inclusions:
        incl_text = " ".join(r_sig.inclusions)
        uncov = {m for m in uncov
                 if not any(value == m and pattern.search(incl_text)
                            for value, pattern in _MATERIAL_RES)}
    if uncov:
        yield GateStep(
            "material", "veto",
            "material_uncovered:"
            f"{','.join(sorted(q_mat))}:{','.join(sorted(set(r_sig.materials)))}",
            f"uncovered material(s) {sorted(uncov)} - query {sorted(q_mat)} vs candidate {sorted(set(r_sig.materials))}",
        )
        return
    yield _PASS["material"]
    # Object-type locations: an adjectival surface qualifier is part of
    # WHAT the object is - "покривни сифон" is a roof siphon, a different
    # product than "подови сифон". Two sides that both prove object
    # locations and share none name different work; silence stays
    # compatible - a row that never said where its siphon sits has not
    # contradicted roof. Prepositional substrate ("сифони по покриви")
    # is plain ``locations`` evidence, not object identity, and does not
    # feed this stage - it enters only through book_median's narrower
    # location-matched arbitration subset.
    q_objloc = set(getattr(q_sig, "object_locations", ()) or ())
    r_objloc = set(getattr(r_sig, "object_locations", ()) or ())
    if q_objloc and r_objloc and q_objloc.isdisjoint(r_objloc):
        yield GateStep(
            "object_location", "veto",
            "object_location_conflict:"
            f"{','.join(sorted(q_objloc))}:{','.join(sorted(r_objloc))}",
            f"object location {sorted(q_objloc)} vs {sorted(r_objloc)}",
        )
        return
    yield _PASS["object_location"]
    # Value-dimension attributes: "ново изграждане" (state_new) vs
    # "ремонт на съществуваща настилка" (state_existing), "временни знаци"
    # (temp_temporary) vs "постоянни" (temp_permanent) - the values inside
    # one dimension contradict each other. Synonym attrs (height/width/...)
    # and one-sided silence never veto: different mention is weaker
    # evidence, not different work.
    attr_veto: str | None = None
    attr_evidence: str | None = None
    for dim in _VALUE_ATTR_DIMS:
        q_vals = {a for a in q_sig.attr_classes if a.startswith(dim + "_")}
        r_vals = {a for a in r_sig.attr_classes if a.startswith(dim + "_")}
        if q_vals and r_vals and q_vals.isdisjoint(r_vals):
            attr_veto = f"attr_conflict:{dim}:{','.join(sorted(q_vals ^ r_vals))}"
            attr_evidence = f"{dim}: query {sorted(q_vals)} vs candidate {sorted(r_vals)}"
            break
    if attr_veto:
        yield GateStep("attr_conflict", "veto", attr_veto, attr_evidence)
        return
    yield _PASS["attr_conflict"]
    # One family holds different THINGS: a coupling family holds sleeves, flanges and plugs, a
    # luminaire family street lanterns and floodlights - and many families hold things the
    # dictionary has no kind for yet, told apart only by the words that name them.
    # Operator ruling 2026-12-03 ("питат за круши - слагаме цена на круши"; no more than 5% of the votes
    # may name the object otherwise): the proof is strict. A line that names a kind takes only rows that
    # name that kind - a row silent on the kind proves nothing. Where the dictionary knows no kind on
    # either side, the rows must name the object with the same words (same root); a line that names
    # only the family itself asks the genus and takes its species.
    step = object_proof(q_sig, r_sig)
    if step is not None:
        yield step
        return
    yield _PASS["object_kind"]
    # Same-work proof inside the family: the residual evidence (the words
    # the dictionary could not place) must be subset-compatible in either
    # direction - "изкоп за земно легло" ({земн,легл}) votes on the richer
    # line because its whole evidence is contained; "изкоп в скална почва"
    # ({скал,почв}) is a different excavation and never a voter. A row that
    # keeps no residual while the query carries discriminating residual
    # proves nothing about the asked specifics - unless the query's extras
    # were all bundled-marked ("фаянс вкл. лепило" can still price off a
    # plain tile row; the bundle is soft scope, not identity).
    q_res, r_res = set(q_sig.residual_terms), set(r_sig.residual_terms)
    # Bundled ``вкл.`` scope is soft scope, never identity: parts and stages
    # the line declares as included ("вкл. лепило, дюбели, фибромрежа") may
    # not demand proof from the other side - the material and accessory
    # stages already treat inclusion evidence exactly this way.
    q_res -= set(q_sig.inclusions)
    r_res -= set(r_sig.inclusions)
    # System constituents ride inside composite lines and are likewise
    # non-demanding: "окачена фасада AL профил" and "окачена фасада от
    # еталбонд на метална конструкция" name the same facade - профил and
    # конструкция are the frame the system is made of, not different work.
    q_res -= _CONSTITUENT_ROOTS
    r_res -= _CONSTITUENT_ROOTS
    # Sibling-root coverage: residual wording differs on the surface while
    # folding to one parent root - "хумус" placed on the row covers the
    # query's residual "почв" (same parent). Placed evidence counts: a root
    # the signature claimed into a field still names the same work, so the
    # other side's word_roots may cover a residual term. Extra residual on
    # the candidate stays context; uncovered QUERY residual is the veto.
    r_cover = r_res | set(r_sig.word_roots) | set(r_sig.materials)
    q_cover = q_res | set(q_sig.word_roots) | set(q_sig.materials)
    r_expand = r_cover | {s for t in r_cover for s in sibling_forms(t)}
    q_expand = q_cover | {s for t in q_cover for s in sibling_forms(t)}
    # Family-entailed nouns: once the family itself is proven equal, the
    # nouns the family name already means ("earthwork" IS soil-layer work)
    # stop being discriminating evidence - a row may omit them entirely.
    entailed: frozenset = frozenset()
    if q_sig.object_family and q_sig.object_family == r_sig.object_family:
        entailed = family_entailed_residuals(q_sig.object_family)
    if (
        q_res
        and not r_res
        and not q_res <= set(q_sig.inclusions)
        and not _covered(q_res, r_expand | entailed)
    ):
        yield GateStep(
            "residual_proof", "veto", "residual_unproven",
            f"query residual {sorted(q_res)} unproven - candidate signed no residual",
        )
        return
    yield _PASS["residual_proof"]
    if (
        q_res
        and r_res
        and not (_covered(q_res, r_expand | entailed) or _covered(r_res, q_expand | entailed))
    ):
        yield GateStep(
            "residual", "veto", f"work_mismatch:{','.join(sorted(q_res ^ r_res))}",
            f"residual terms differ: {','.join(sorted(q_res ^ r_res))}",
        )
        return
    yield _PASS["residual"]
    # Extra residual on the candidate is presumptive context (corpus rows
    # describe richly: пласт, покритиет) - EXCEPT roots that head accessory
    # work lines (ъгли/ръбохранител = corner-bead scope). Those name a
    # separately priced object the query never asked for: narrower work.
    extra_scope = (r_res - q_res - set(r_sig.inclusions)) & ACCESSORY_SCOPE_ROOTS
    if extra_scope:
        yield GateStep(
            "accessory_scope", "veto", f"accessory_scope:{','.join(sorted(extra_scope))}",
            f"candidate adds accessory scope: {','.join(sorted(extra_scope))}",
        )
        return
    yield _PASS["accessory_scope"]


def gate(
    q_sig: Signature,
    r_sig: Signature,
    *,
    trace: bool = False,
) -> VoterVerdict | tuple[VoterVerdict, list[GateStep]]:
    """``r_sig`` is admitted to ``q_sig``'s voter cell iff no veto fires.

    With ``trace=True`` returns ``(verdict, steps)`` - the same run's stage
    list, one :class:`GateStep` per gate evaluated up to and including the
    refusing one (all passes for a voter). The veto code on the verdict is
    identical either way.
    """
    steps: list[GateStep] = []
    for step in _gate_steps(q_sig, r_sig):
        if trace:
            steps.append(step)
        if step.result == "veto":
            verdict = VoterVerdict(False, step.veto)
            return (verdict, steps) if trace else verdict
    verdict = _IN
    return (verdict, steps) if trace else verdict


# Drawer "closest non-identical" distance: the later the gate stage that
# refused a row, the closer the work it describes. A row refused on
# accessory/residual scope survived family, unit, spec, op and material
# checks - it is nearer than a row refused at the family door. Within one
# stage the evidence score still orders.
_NEAR_RANK = (
    "accessory_scope",
    "work_mismatch",
    "residual_unproven",
    "name_mismatch",
    "name_unproven",
    "kind_unproven",
    "kind_mismatch",
    "object_location_conflict",
    "attr_conflict",
    "material_uncovered",
    "op_incompatible",
    "op_unproven",
    "chapter_mismatch",
    "spec_unproven",
    "spec_conflict",
    "unit_mismatch",
    "opclass_mismatch",
    "identity_unproven",
    "family_unproven",
    "family_mismatch",
)


def veto_distance(veto: str | None) -> int:
    """Rank a refused candidate's structural distance from the query."""
    if not veto:
        return len(_NEAR_RANK) + 1
    for i, prefix in enumerate(_NEAR_RANK):
        if veto.startswith(prefix):
            return i
    return len(_NEAR_RANK)


__all__ = ["GateStep", "VoterVerdict", "gate", "veto_distance"]
