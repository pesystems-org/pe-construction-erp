# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""International, explainable text matcher for cost-database lookup.

This module is the pure, database-free core of cost matching. It compares a
free-text BoQ item or CAD element description against candidate cost-database
entries and returns a confidence score plus a plain-language explanation of
why that score was reached.

Why it exists
-------------
Construction descriptions arrive in many languages and unit systems. A wall
labelled "Stahlbetonwand" (de), "mur en beton arme" (fr), "muro de hormigon
armado" (es) or "железобетонная стена" (ru) should all match the same
"reinforced concrete wall" cost item. This matcher folds accents, normalises
units across metric and imperial, and maps a curated multilingual synonym set
onto shared concept tokens so the comparison happens on meaning, not spelling.

How the confidence score is computed
------------------------------------
The score is a value in ``[0.0, 1.0]`` built from transparent factors,
all returned in :class:`MatchScore.factors` so a user can audit any result.

Evidence, not coverage, drives the score. A bill line's words are claims;
the ones a corpus row actually answers are the evidence, and the ones no
row answers explain nothing - "стълби" in "Полагане на гранит-стълби" says
where the granite goes, it does not make the granite price weaker. So:

    base = 0.40 + 0.30 * min(shared_content, 2) + 0.05 * extra
           + 0.15 * shared_action_family + 0.10 * shared_spec_value
    confidence = round(base * unit_factor * action_factor, 4)

with these honest guards:

1. ``no_content_overlap`` - zero shared content tokens scores 0.0.
   Process words ("доставка и монтаж") never count as content.
2. ``thin_content_coverage`` - exactly one shared noun with no action or
   spec corroboration stays below the review floor (the patch-panel
   priced as lintel panels is a bridge, not evidence).
3. ``unit_factor`` / ``action_factor`` / ``spec_conflict`` - multipliers
   that only reduce: incompatible units, opposite job families
   (demolition vs installation), or declared specs that disagree.

``query_coverage``, ``term_overlap``, ``matched_tokens`` and
``candidate_coverage`` are still reported as factors - coverage informs
the audit and breaks ties (the simpler, fully-explained row wins), it
just no longer dilutes the score.

A normalised exact-string equality short-circuits to ``1.0`` before any of
the above. Scores at or above :data:`HIGH_CONFIDENCE` are treated as
confident; between :data:`REVIEW_CONFIDENCE` and that as needs-review; below
it as no confident match, in which case a short hint tells the user what to
try next.

Everything here is deterministic and free of I/O, so it is trivially unit
testable and safe to run on any input, including regex metacharacters.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
import dataclasses
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any

from app.modules.cost_match.messages import DEFAULT_LOCALE, translate
# Text fold mechanics live in the leaf module now; re-exported so existing
# ``from ...matcher import fold_accents`` callers keep resolving.
from app.modules.cost_match.textnorm import fold_accents

# ── Latin/Cyrillic confusable folding ──────────────────────────────────────
# Bulgarian bills and price books routinely mix Latin lookalike letters into
# Cyrillic words ("ОCТЪКЛЯВАHE" with a Latin C and H). Before this fold the
# two spellings were different tokens, so a line and its corpus twin never
# met. Applied only to words that already contain a Cyrillic character, so
# genuine Latin words (LED, PoE, PVC) are never damaged. Ported from the
# costdb language (tenderops/platform/app/costdb.py: LAT2CYR) - matcher and
# corpus must speak the same language.
_LATIN_TO_CYRILLIC = str.maketrans(
    {
        "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н", "K": "К",
        "M": "М", "O": "О", "P": "Р", "T": "Т", "X": "Х", "Y": "У",
        # "V"/"v" is not a textbook homoglyph but bills type acronyms on a
        # mixed keyboard: "РVС" (Cyrillic Р, Latin V, Cyrillic С) is PVC.
        "V": "В", "v": "в",
        "a": "а", "c": "с", "e": "е", "h": "н", "i": "и", "k": "к",
        "m": "м", "o": "о", "p": "р", "t": "т", "x": "х", "y": "у",
    }
)
_CYRILLIC_RE = re.compile(r"[А-Яа-я]")

# OCR/leetspeak digit homoglyphs inside Cyrillic words: "ХОРИ3ОНТАЛНА" is
# хоризонтална typed with a digit, "БЕ3" is без, "6АСЕИН" is басейн. Folded
# only in strict Cyrillic context - a digit beside another digit or inside
# a spec token ("B500B", "10см", "м3", "ф6") is a number, never a letter.
_DIGIT_HOMOGLYPH_UP = str.maketrans({"0": "О", "3": "З", "4": "Ч", "6": "Б"})
_DIGIT_HOMOGLYPH_LO = str.maketrans({"0": "о", "3": "з", "4": "ч", "6": "б"})
_DIGIT_BETWEEN_CYR = re.compile(r"[А-Яа-я][0346][А-Яа-я]")
_DIGIT_WORD_START = re.compile(r"^[0346][А-Яа-я]")
_DIGIT_WORD_END = re.compile(r"[А-Яа-я]{2,}[0346]$")
# "3х4мм2" is three cores of four square millimetres: the Cyrillic "х" between two digits is the
# multiplication sign, so the digits beside it are numbers. Folded as lookalike letters the token
# became "зхчмм2" - a word no dictionary holds - and the cable's size left the line.
_DIGIT_X_DIGIT = re.compile(r"\d[хХ]\d")
# A space lost between two words, the second one capitalised: "наТабло", "монтажНа". Only inside
# Cyrillic text and only before a capital that starts a lower-case word, so Latin product names
# written in camel case and all-caps lines stay as typed.
_GLUED_WORDS_RE = re.compile(r"(?<=[а-я])(?=[А-Я][а-я]{2,})")


def split_glued_words(text: str) -> str:
    """``наТабло`` -> ``на Табло``: the space a typist dropped between two Cyrillic words."""
    return _GLUED_WORDS_RE.sub(" ", text) if text else text


def _fold_digit_homoglyphs(word: str) -> str:
    if _DIGIT_X_DIGIT.search(word):
        return word
    first_cyr = _CYRILLIC_RE.search(word)
    table = _DIGIT_HOMOGLYPH_UP if first_cyr and first_cyr.group(0).isupper() else _DIGIT_HOMOGLYPH_LO

    def repl(m: re.Match) -> str:
        return m.group(0).translate(table)

    out = _DIGIT_BETWEEN_CYR.sub(repl, word)
    while _DIGIT_BETWEEN_CYR.search(out):
        out = _DIGIT_BETWEEN_CYR.sub(repl, out)
    out = _DIGIT_WORD_START.sub(repl, out)
    if _DIGIT_WORD_END.search(out) and not re.search(r"[мМ]3$", out):
        out = _DIGIT_WORD_END.sub(repl, out)
    return out


@lru_cache(maxsize=65536)
def _deconfuse_word(word: str) -> str:
    """Fold Latin lookalikes into Cyrillic when the word is already Cyrillic."""
    if not _CYRILLIC_RE.search(word):
        return word
    # A latin-code prefix of >=2 letters (FTP4х2х0,5, UTP5e, SFTP, Cat6a
    # designations) marks the token as a latin designation with a Cyrillic
    # unit tail, not a Cyrillic word with lookalike letters - folding it
    # would destroy the designation the vocabulary keys on.
    if re.match(r"^[A-Za-z]{2,}[A-Za-z0-9]*[А-Яа-я]", word):
        return word
    folded = word.translate(_LATIN_TO_CYRILLIC)
    # A recognised technical designation (свт/ввг/пвв/швпс/рвс/савт/тчп…
    # cable codes, steel grades) glued to a digit is a size suffix, not a
    # homoglyph: "СВТ3" must survive as the code the vocabulary keys on,
    # while "БЕ3"/"ХОРИ3ОНТАЛНА" still fold to без/хоризонтална.
    if _TECH_CODE_PREFIX.match(folded) and re.search(r"\d", folded):
        return folded
    return _fold_digit_homoglyphs(folded)


# Cable/wire technical designations glued to their core-size digits:
# "СВТ3x1,5", "ВВГ4х25", "ПВВ3x1,5", "ШВПС2х0,5" - the letters name the
# product line, the digits its section. A digit there is a size, never a
# Cyrillic homoglyph (свт3 is not "свтз").
_TECH_CODE_PREFIX = re.compile(
    r"^(?:свт|савт|ввг|свб|пвв|швпс|тчп|рвс|пвс|вббшв|кпп|пв-?а|ас|сип|мпг|"
    r"h07v|nyy|nhxh|cyky|rg\d{1,2}|vvt|нгд|кгм|вгм)", re.I)


_FUSED_SPEC_RE = re.compile(r"^(рвс|пвц|тр)(ф\d.*)$")


def _split_fused(token: str) -> list[str]:
    """``рвсф25`` is ``рвс`` + ``ф25``: material prefix glued to the diameter
    mark yields two tokens, matching how the twin row is written."""
    match = _FUSED_SPEC_RE.match(token)
    return [match.group(1), match.group(2)] if match else [token]

# ── Confidence bands ────────────────────────────────────────────────────────

HIGH_CONFIDENCE = 0.75
"""At or above this score a match is shown as confident (green)."""

REVIEW_CONFIDENCE = 0.30
"""Between this and :data:`HIGH_CONFIDENCE` a match is flagged needs-review.

The floor sits where a suggestion still carries a real lexical overlap with the
line - a related item a person can accept, reject, or correct. Below it the
best candidate is still recorded and shown in the review queue for context,
but the tier says the base holds no equivalent worth deliberating over."""

_UNIT_MISMATCH_PENALTY = 0.55
"""Multiplier applied when query and candidate units differ in dimension."""

_COVERAGE_WEIGHT = 0.65
_OVERLAP_WEIGHT = 0.35

# Concept tokens that describe *what kind of work* the row is, not what it
# is made of. When a suggested catalogue row carries one of these and the
# bill line does not, the suggestion is a different job (renovation where
# the line is new work, demolition where it is installation) and must not
# read as a confident match - see ``candidate_extra_spec`` in score_match.
_WORK_MODIFIERS = frozenset({"demolition", "repair"})

_ACTION_MISMATCH_PENALTY = 0.5
"""Multiplier when the bill line and the catalogue row belong to different
action families - demolition priced as installation, or the reverse."""

# Concepts that name *which job* the row is. The concept table turns each
# surface verb ("демонтаж", "полагане", "ремонт") into one of these tokens,
# so the family check reads the same canonical sets the overlap score uses.
# Delivery/haulage/cleaning stay out: nearly every line says "доставка", so
# those concepts carry no work-type signal worth penalising on.
_ACTION_CONCEPTS = frozenset({"demolition", "installation", "repair"})

# Process concepts describe *what is done* to the item, not *what it is*.
# Nearly every Bulgarian bill line starts "доставка и монтаж на", so letting
# these tokens count towards coverage lets a shared prefix bridge unrelated
# objects - a patch panel priced as lintel panels, a power block priced as a
# comms cabinet. They still feed ``action_factor`` separately; exclusion
# affects only the content overlap. ``demolition`` and ``repair`` stay in
# content on purpose: generic action-family corpus rows ("Демонтаж",
# "Ремонт") are legitimate rates and remain reachable only through it.
_PROCESS_CONCEPTS = frozenset(
    {"delivery", "installation", "cleaning", "haulage"}
)

# Generic mass nouns carried by almost every corpus row ("работа",
# "система", "комплект", "труд и материали"). Stored as the post-stem forms
# ``canonical_tokens`` produces. They name no product, so a line whose only
# shared words are these has no evidence of equivalence.
_GENERIC_TERMS = frozenset(
    {"работ", "рабо", "систем", "услуг", "комплект", "материал", "труд", "оборуд", "оборудван", "елемент",
     # Generic work-nouns: „съоръжение/уред" name a facility/device, never
     # the priced work - same class as „оборудван/систем/инстала".
     "съоръжен", "съоръж", "уред",
     # A bare "панел" names no product - patch panels, lintel panels and
     # ceiling panels are different things sharing only a shape. The word
     # may still corroborate a match; it may never carry one alone.
     "панел",
     # Example-clause markers ("напр. \"Рьофикс 510\" или еквивалентна")
     # survive inside the head because they precede the „крайна цена" tail.
     # They name no product - every verbose pricelist row carries them.
     "напр", "наприм", "еквивалент",
     # Price-footer boilerplate („крайна цена", „Топ цена от СУХСТРОЙ")
     # leaks past the tail-stripper whenever it sits mid-text or behind a
     # "|" separator. Stems stay distinct: „краи" is not „краищ" (edges),
     # „цена" is not „ценов" (оферта), „топ" is not „топл" (топла вода).
     "цена", "краи", "топ",
     # Property-marker words („цвят по каталог", „1 мод.", „тип пирон"):
     # they flag a following spec, they are never work identity themselves.
     # „размер/вариант/серия/артикул" are the same document-structure
     # nouns - the number after them is the spec, not the noun.
     "цвят", "мод", "тип", "размер", "вариант", "вариан", "серия", "сери", "артикул",
     # „RAL 9010" - the standard-name is a spec label, the number after it
     # (specish, already filtered) is the spec. Same class as „цвят/мод".
     "ral",
     # Space nouns name where work happens, never the work - and their
     # stems are unstable (помещение -> помещ/помещен/помещениет), so every
     # observed stem is masked. „пом" is the clipped stem of „помощни
     # работи" (auxiliary-works clause marker, „помощ" is already here).
     "помещ", "помещен", "помещениет", "пом",
     # „хора" alone means "people" - never work identity (the accessibility
     # claim rides on „увреждан/инвалид", which has its own attr class).
     "хора",
     # Latin/Cyrillic unit-model junk that survives specish („tb", „нм"):
     # measured in veto diffs as pure noise - no identity content.
     "tb", "нм",
     # Product-suffix junk: „Vidiwoll HI" - the model letter trail is a
     # catalog suffix, never work identity. Same class as „tb/нм".
     "hi",
     # Bill-section designators: „помощна сметка Пк-2", „строителна и монтажна
     # части" point at a document chapter, never at the work. „пк" also
     # abbreviates unrelated products - masked either way since it can never
     # prove identity. „помощ" is the „auxiliary" qualifier; „сметк" the bill.
     "пк", "сметк", "помощ", "строител", "част",
     # Standard PE/cast-iron fitting catalog prefixes (Намалител Гладък НГ,
     # Тройник Гладък ТГ, Коляно Гладко КГ, Предфланшова Връзка ПФВ, Фланец
     # Заглушен Фз, Редуциращ Фланец РФ, Коляно Фланшово с пета КФп, РЧК).
     "нг", "тг", "кг", "пфв", "фз", "рф", "кфп", "рчк",
    # Document-reference nouns: „съгласно схеми и арх. детайли" cites the
    # design papers, never the work. Same class as „по проект" boilerplate.
    # „виж/вж" are the see-drawing references themselves („вж. чертеж 8").
    "схем", "детаил", "архитектур", "чертеж", "осигур", "общот", "общ", "виж", "вж",
    # Method/instrument words describe HOW, not WHAT - „с багер" vs
    # ръчно are the same demolition priced by scope, not by machine.
    "багер", "excavator", "ръчн", "механизиран",
    # RAL-family colour names („цвят антрацит") are property values -
    # the „цвят" marker already mints the attr class.
    "антрацит",
    # Measurement-unit junk that follows a number („3.0 HP", „2,20kW"):
    # the value is the spec, the unit token names no work.
    "hp", "kw", "квт", "mpa", "мпа", "od",
    # Scope/spec-noun words: „частично в помещения", „в два слоя",
    # „стоманена конструкция" - the number or the object carries the fact;
    # the qualifier never prices alone. („открит" stays demanded:
    # exposed-vs-concealed mounting is a real price difference; „първ/втор"
    # would eat „първичен/вторичен" circuits.)
    "частич", "слой", "слоя", "слои", "конструкция",
    # „последен слой" - layer-position ordinal; the spec channel carries
    # the count, the ordinal alone never prices.
    "послед",
    # „Мярката включва/предвижда" - the tender's own measure reference,
    # outline-filler like the ЕСМ prefixes it survives.
    "мярк",
    # Product-line / count / body-target junk: „Проф. серия" names a range
    # not a work; „две букси" is the count the spec already carries;
    # „сешоар за ръце" - hands are the served user, never the priced work.
    "проф", "професионал", "две", "ръце",
    # Measured Hisarya audit noise (2,533-line sweep): qualifiers that mark
    # a property/spec the spec channel already carries, packaging nouns,
    # and venue-user designators - none ever names the priced work.
    # „крайстен/краистен" is countertop edge-banding (a property of плот),
    # „дебит" the flow label whose value the spec owns, „възрастни/детски"
    # the pool-user designation, „циркулационна" the ornamental pump
    # prefix, „чувал/торба/опаковка" packaging, „универсал" a model word,
    # „специализиран/работно състояние" qualifier boilerplate. Excluded on
    # evidence: „прав" eats the правя/направя op stems; „гладк" is the
    # smooth-vs-socket fitting class; „наклон" is a slope spec; „водн" is
    # the water-domain adjective; „открит" stays demanded (exposed-mount).
    "крайстен", "краистен", "дебит", "възраст", "детск", "циркулацион",
    "чувал", "bag", "торб", "опаковк", "универсал", "специализиран", "състояни"}
)

# Evidence-driven confidence. Shared *content* is what proves a match -
# words the line spends on context (where the work happens, why, which
# standard) cannot subtract what they never contained. A line that names
# the product and the action deserves near-full trust even inside a long
# sentence; a line sharing one bare noun deserves suspicion.
_MATCH_BASE = 0.40
"""One corroborated content token already means a real family hit."""

_MATCH_PER_TOKEN = 0.30
"""The second shared content token - "полагане" + "гранит(огрес)" - lands
the pair in the confident band, the way an estimator reads it."""

_MATCH_EXTRA_TOKEN = 0.05
"""Diminishing returns past two tokens; extra agreement still counts."""

_ACTION_BONUS = 0.15
"""The bill and the row agree on which job this is (монтаж, демонтаж)."""

_SPEC_BONUS = 0.10
"""A declared spec class agreeing on a value corroborates the pairing."""


# ── Scope intent ────────────────────────────────────────────────────────────
# The corpus mixes price kinds a bill line must not confuse: bare materials,
# labour rates, machine days and composite work rates. A line's verb prefix
# declares which kind it is asking for ("Доставка на X" -> material,
# "Доставка и монтаж на X" -> work). The candidate's own scope travels in
# ``payload["scope"]``; the service applies a soft penalty on mismatch.
SCOPE_MATERIAL = "material"
SCOPE_WORK = "work"
SCOPE_ANY = "any"

# Concepts whose presence means the line prices a job, not a supply.
# delivery/haulage alone mean material supply; installation/demolition/
# repair/cleaning mean labour-inclusive work.
_WORK_INTENT_CONCEPTS = frozenset(
    {"installation", "demolition", "repair", "cleaning"}
)


def query_scope_intent(text: str | None) -> str:
    """Which price kind a bill line is asking for.

    ``"material"`` for supply-only lines ("Доставка на керемиди"),
    ``"work"`` once any work action is declared ("Доставка и монтаж",
    "Полагане на", "Демонтаж"), and ``"any"`` when the line carries no verb
    signal at all - an actionless line must not be penalised into a scope it
    never stated.
    """
    concepts = set(canonical_tokens(text)) & (_PROCESS_CONCEPTS | _ACTION_CONCEPTS)
    if concepts & _WORK_INTENT_CONCEPTS:
        return SCOPE_WORK
    if "delivery" in concepts or "haulage" in concepts:
        return SCOPE_MATERIAL
    return SCOPE_ANY


# Candidate scopes that satisfy each query intent. "composite" and "unknown"
# rows stay compatible with everything: a composite rate honestly contains
# the material a supply line needs, and an unscoped row must not be excluded
# on a guess. Only the four price-kind walls are enforced.
_SCOPE_CONFLICTS = {
    SCOPE_MATERIAL: frozenset({"labor", "machine", "service"}),
    SCOPE_WORK: frozenset({"material"}),
}


def scopes_conflict(query_intent: str, candidate_scope: str | None) -> bool:
    """Whether a candidate's price kind contradicts the line's declared need.

    ``candidate_scope`` values come from the corpus metadata (``material``,
    ``labor``, ``machine``, ``service``, ``composite``, ``unknown``); an
    empty or unknown scope can never conflict.
    """
    if not candidate_scope or candidate_scope in ("unknown", "composite"):
        return False
    return candidate_scope in _SCOPE_CONFLICTS.get(query_intent, frozenset())


# ── Accent folding and normalisation ────────────────────────────────────────

# Characters that do not decompose under NFKD but have a well-known Latin
# fold. Kept explicit so German, Scandinavian and Slavic-Latin spellings all
# collapse to a shared form before comparison.

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_HEX_CR_RE = re.compile(r"_x[0-9a-f]{4}_", re.I)
_QUOTED_SPAN_RE = re.compile(r"(?<!\d)[\"„“][^\"„“”]{1,80}[\"“”]")
# Only an example-marker turns a quoted span into an illustration:
# ``напр. "Рьофикс 510"`` or ``или еквивалентна "X"`` are not the ask.
# A quoted span after the OBJECT itself (``грунд "бетон-контакт"``,
# ``лента "термосвиваема"``) is a product-type designation - real work
# evidence that must reach the signature, not illustration noise.
_EXAMPLE_MARKER_RE = re.compile(
    r"(?:напр\w*|наприм\w*|примерн\w*|еквивалент\w*|аналог\w*|заместител\w*)",
    re.I,
)
# A quoted span after a locative/setting preposition is a place or
# setting label, not a product designation: ``в "асфалт"`` names the
# surface zone the pipe is laid in - the work is not composed of its
# location. Composition/role prepositions (``от``, ``с``, ``за``) are
# deliberately absent: ``от "ПЕ"`` or ``с "разединител"`` would be
# product evidence.
_LOCATIVE_QUOTE_RE = re.compile(
    r"\b(?:в|във|на|по|при|под|над|около|между|през|сред|край|до|пред|"
    r"зад|върху|извън|вътре|покрай|срещу|из)\s*$",
    re.I,
)
# A quoted span after a message-carrying noun is the product's printed
# content, not an example illustration: лента "Внимание! Оптичен кабел",
# табела "Стоп", надпис "Вход". The span must not tokenize (``кабел``
# inside it would claim a family) nor vanish (the message IS the product)
# - fold it to the ``надпис`` marker the vocabulary can place.
_MESSAGE_OBJECT_QUOTE_RE = re.compile(
    r"(\b(?:лент\w*|табел\w*|надпис\w*|етикет\w*|надпис\w*))\s*[\"„“][^\"„“”]{1,80}[\"“”]")
_SLASH_VENDOR_RE = re.compile(r"(?<!\w)/[А-ЯA-ZЁ][\w]*\s*/")
_FUSED_MAT_RE = re.compile(r"\b(рвс|пвц|тр|pvc)(ф\d)")





def _strip_example_spans(text: str) -> str:
    """Drop workbook corruption and example-product spans before any
    vocabulary or spec work.

    ``_x000d_`` is openpyxl's escaped CR leaking as a literal token; a
    quoted ``"Рьофикс 510"`` after ``напр.`` is an illustration, not an
    identity ask - and its trailing number must never read as an inch
    spec; ``/Винербергер/`` is a slash-wrapped vendor name (unlike the
    lower-case ``/доставка и монтаж/`` scope wrappers, which stay).
    """
    text = _HEX_CR_RE.sub(" ", text)
    text = _MESSAGE_OBJECT_QUOTE_RE.sub(r"\1 надпис", text)
    # A quote directly after a digit is an inch mark (``Ф2"``), not a
    # string delimiter - the lookbehind keeps it out of the span rule.
    # Only example-marked quoted spans are illustrations; designations
    # (грунд "бетон-контакт") are the ask itself and stay as evidence.
    text = _QUOTED_SPAN_RE.sub(
        lambda m: " "
        if _EXAMPLE_MARKER_RE.search(text[max(0, m.start() - 60): m.start()])
        or _LOCATIVE_QUOTE_RE.search(text[: m.start()])
        else m.group(0),
        text,
    )
    text = _SLASH_VENDOR_RE.sub(" ", text)
    return text


@lru_cache(maxsize=131072)
def normalize_text(text: str | None) -> str:
    """Lower-case, fold accents and collapse whitespace to a canonical form.

    Punctuation and regex metacharacters are treated as plain separators, so
    input such as ``"C30/37 [*+]"`` is handled safely and never compiled as a
    pattern. Dimension numbers are glued to a single Latin-unit token, so a
    bill's ``"d = 5см"`` and a catalogue's ``"5 см"`` / ``"5cm"`` produce the
    same token ``5cm`` - specification digits only help when written
    differently on the two sides.
    """
    if not text:
        return ""
    from app.modules.cost_match.bulgarian import deabbreviate

    folded = fold_accents(_strip_example_spans(deabbreviate(split_glued_words(text)))).lower()
    # A material prefix fused to the diameter mark is two tokens:
    # ``рвсф25``/``pvcф110`` -> ``рвс ф25``/``pvc ф110``.
    folded = _FUSED_MAT_RE.sub(r"\1 \2", folded)
    # Spec-fold passes, symmetric on both sides: ``5х25``/``5x25``/``5×25``
    # unify on Latin ``x``, and a run of 3+ letters glued to digits splits
    # (``СВТ3`` -> ``свт 3``) while short spec markers keep glued
    # (``Ф110``, ``PN10``, ``C30``).
    folded = _X_SEP_RE.sub("x", folded)
    folded = _ALNUM_SPLIT_RE.sub(" ", folded)
    folded = _DIM_RE.sub(_dim_token, folded)
    tokens = [part for t in _TOKEN_RE.findall(folded)
              for part in _split_fused(_deconfuse_word(t))]
    return " ".join(tokens)


# ``x``/``х``/``×`` between digits is the same cross-section separator.
_X_SEP_RE = re.compile(r"(?<=\d)[xх×](?=\d)")
# A letter-run of 3+ characters glued to a digit is a word boundary the
# writer omitted ("СВТ3", "PVC40"); short glued markers ("Ф110", "PN10",
# "C30") are spec tokens and stay whole.
_ALNUM_SPLIT_RE = re.compile(r"(?<=[^\W\d_]{3})(?=\d)")


# ``50 мм``, ``5см``, ``5 cm`` -> ``50mm`` / ``5cm`` / ``5cm``. Cyrillic unit
# letters fold onto the Latin canonical so spec tokens match across scripts.
_DIM_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(мм|cm|mm|см|м2|m2|м3|m3|м|m)(?![\w])",
    re.UNICODE,
)
_DIM_UNIT = {"мм": "mm", "mm": "mm", "cm": "cm", "см": "cm",
             "м2": "m2", "m2": "m2", "м3": "m3", "m3": "m3",
             "м": "m", "m": "m"}


def _dim_token(m: re.Match[str]) -> str:
    return f"{m.group(1).replace(',', '.')}{_DIM_UNIT[m.group(2)]}"


# ── Boilerplate tails ───────────────────────────────────────────────────────
#
# A BOQ line's "вкл(ючително)…" clause and a corpus row's ". крайна цена"
# suffix are the SAME marking: both declare a final composite price where
# incidentals are rolled in. Neither is product identity - "Доставка и
# полагане на геотекстил" is the same item whether the bill spells out
# ", включително всички свързани с това разходи, съгласно изискванията на ТС"
# or the corpus appends ". крайна цена". A "съгласно …" standards reference
# is the same class of noise. Scoring reads only the head before the first
# such marker: a twin head is a twin match, and boilerplate words can never
# buy pool membership or inflate coverage.
_TAIL_MARKERS = (
    "вкл",
    "включително",
    "включва",
    "включващ",
    "съгласно",
)


# A comma separates the work phrase from its tail of inclusions/specs -
# except the decimal comma inside measures ("H=5,5 м", "ф110,5"), which
# sits between two digits and must never split the head.
_COMMA_SPLIT_RE = re.compile(r"(?<!\d),(?!\d)")


def comma_head(text: str | None) -> str:
    """The text up to the first list comma - the core work phrase.

    "Доставка и монтаж на стоманотръбен стълб до H=5,5 м., вкл. фундамент"
    heads at "…до H=5,5 м.": the decimal comma inside the measure does not
    split, the clause comma does. Falls back to the whole string so a
    comma-less line keeps its identity.
    """
    if not text:
        return ""
    m = _COMMA_SPLIT_RE.search(text)
    head = text[: m.start()] if m else text
    return normalize_text(head).strip()


def comma_heads_match(query: str | None, candidate: str | None) -> bool:
    """Whether both sides state the same work phrase before the first comma.

    Equal normalised heads, or equal canonical token sets (word-order
    variants like "монтаж на рогатка" / "рогатка - монтаж"), qualify. A
    one-content-token head ("демонтаж") is too generic to evidence
    sameness and never qualifies.
    """
    q_head, c_head = comma_head(query), comma_head(candidate)
    if not q_head or not c_head:
        return False
    if q_head == c_head:
        return True
    q_toks = set(canonical_tokens(q_head))
    c_toks = set(canonical_tokens(c_head))
    meaningful = {t for t in q_toks if len(t) > 1}
    return len(meaningful) >= 2 and q_toks == c_toks


@lru_cache(maxsize=131072)
def _head_text(text: str | None) -> str:
    """Normalised text truncated at the first boilerplate tail marker.

    Returns the product-identity head - the part that names WHAT the row is.
    ``крайна`` only cuts when followed by ``цена`` ("крайна точка" names a
    real endpoint, not a price clause). If truncation would leave nothing
    (a line that IS all boilerplate), the full normalised text is kept so
    nothing ever scores empty.
    """
    from app.modules.cost_match.bulgarian import identity_text

    if text and _CYRILLIC_RE.search(text):
        return identity_text(text)
    norm = normalize_text(text)
    if not norm:
        return ""
    words = norm.split()
    cut = len(words)
    for i, w in enumerate(words):
        if w in _TAIL_MARKERS or (
            w == "краина" and i + 1 < len(words) and words[i + 1] == "цена"
        ):
            cut = i
            break
    head = " ".join(words[:cut]).strip()
    return head or norm


# ── Specification conflicts ────────────────────────────────────────────────
#
# Digit-bearing spec markers are facts, not keywords: a bill line declaring
# ``Ф75`` must never price a catalogue row declaring ``Ф110``, no matter how
# close the surrounding words are. Specs are read from the normalised text,
# so glued (``ф75``) and spaced (``ф 75``) spellings meet on one value, and
# ``_DIM_RE`` has already folded ``5 см``/``5cm``/``5cm`` into ``5cm``.
#
# A conflict exists only when BOTH sides declare the same spec class and
# share no value - a row silent on diameter may still be the right generic
# price, and silence is never a conflict.

_SPEC_CONFLICT_PENALTY = 0.5
"""Multiplier when query and candidate declare the same spec class with
disjoint values. Halving a strong match drops it out of the confident band
into review - a declared ``Ф75`` vs ``Ф110`` is a different product, but the
candidate is still shown for context rather than discarded outright."""

_SPEC_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # diameter: ф75 / Ф 110 / F63 (bills type the Cyrillic ф as Latin f
    # constantly) / DN63 / d=400 / d 200 / Ø ø ∅ (already folded to ф by
    # ``_DIAMETER_GLYPHS``) / a typed Latin ``o200`` - the Latin-o form
    # only counts glued, ``o 200`` would be the Portuguese article "o".
    ("diameter", re.compile(r"(?:\b(?:ф|f|dn|дн|od)\s*=?\s*|\b[oо])(\d+(?:[.,]\d+)?)")),
    # ``d`` alone also means "depth/thickness": ``d = 25см`` on a wall is a
    # dimension, not a pipe bore - a unit right after the number hands the
    # fact to dim_len instead. The ``\b`` forbids mid-number backtracking
    # (``d=200мм`` must not mint a phantom "20" bore).
    ("diameter", re.compile(r"\bd\s*=?\s*(\d+(?:[.,]\d+)?)\b(?!\s*(?:mm|cm|m|мм|см|м)\b)")),
    # ``D-``/``д-``/``диам.`` (диаметър convention on vessels/HVAC
    # equipment): ``D-900мм`` is a tank bore, never depth - the hyphen is
    # the marker (``d=45``/``d 45`` stay depth → dim_len) and the unit
    # suffix is allowed. Spec text reaches this arm already lowercased.
    ("diameter", re.compile(r"\b(?:d|д)\s*-\s*(\d+(?:[.,]\d+)?)\s*(?:мм|mm|см|cm)?\b")),
    # pressure class: PN10 / pn 16 / пн10
    ("pressure", re.compile(r"\b(?:pn|пн)\s*(\d+(?:[.,]\d+)?)")),
    # pipe wall ratio: SDR11 / sdr 17
    ("sdr", re.compile(r"\b(?:sdr|сдр)\s*(\d+(?:[.,]\d+)?)")),
    # ring stiffness: SN4 / SN 8 / SN16 / сн8
    ("sn", re.compile(r"\b(?:sn|сн)\s*(\d+)\b")),
    # concrete class: EU ``C30/37`` (Latin or Cyrillic С) or Bulgarian
    # ``В20`` glued - the spaced ``в 20`` form is read only behind a class
    # context word (``клас В 25``, ``бетон в 20``, ``кл. 20``), because bare
    # ``в`` is also the preposition "in".
    ("concrete", re.compile(r"\b[cс]\s*(\d+)\s*/\s*(\d+)\b|\bв(\d+(?:[.,]\d+)?)|(?:(?:клас|марка|бетон)\s+в|кл\.?\s*в?)\s*(\d{1,2})\b")),
    # dims glued or spaced, Latin or Cyrillic units (Bulgarian bills write
    # ``8 см``/``25 см.``/``0,50 м`` constantly): 50mm / 5 cm / 0.10 m.
    # Longer units precede ``m``/``м`` so ``мм`` never degrades to metres.
    # A unit followed by ``/`` is a RATE denominator (``м3/ч``, ``м/ден``,
    # ``м2/смяна``), not a dimension of the work - the rate spec classes
    # (flow_m3h, per-distance units) own those numbers.
    ("dim_len", re.compile(r"(\d+(?:[.,]\d+)?)\s*(mm|cm|мм|см|m|м)\b(?!\s*/)")),
    ("dim_area", re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:m2|м2|m²|м²|кв\.?\s*м)\b(?!\s*/)")),
    ("dim_vol", re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:m3|м3|m³|м³|куб\.?\s*м)\b(?!\s*/)")),
    # size pair/triple: дограма 90/120, рамка 600/400, бордюри 15/25/50 - written
    # with a slash or cross. The lookbehind keeps concrete classes (C30/37, В20)
    # and codes (IS-100A/3P) from reading as size pairs: a letter or dash directly
    # before the first number means it is not a bare dimension pair.
    ("dim_pair", re.compile(r"(?<!\w)(?<!\w-)(\d+(?:[.,]\d+)?)\s*[/xх×]\s*(\d+(?:[.,]\d+)?)(?:\s*[/xх×]\s*(\d+(?:[.,]\d+)?))?")),
    # rated current: 16A / 40А (cyrillic) / 63a - glued or spaced
    ("amperage", re.compile(r"(\d+(?:[.,]\d+)?)\s*[aа](?![\w])")),
    # residual current: 30mA / 300ma - must run before the poles/ampere
    # reads so ``30mA`` is never mistaken for a bare ``a`` value
    ("milliamps", re.compile(r"(\d+(?:[.,]\d+)?)\s*ma(?![\w])")),
    # poles: 1p / 2p / 3p / 4p (latin or cyrillic р), e.g. IS-100A/3P
    ("poles", re.compile(r"(\d)\s*[pр](?![\w])")),
    # power: 130kW / 5.5квт / 45kVA - value carries the unit so kW and kVA
    # products never share a spec class value
    ("power", re.compile(r"(\d+(?:[.,]\d+)?)\s*(kw|kva|mw|квт|ква|мвт)(?![\w])")),
    # rack units: панел 1U / 2U
    ("rack_unit", re.compile(r"(\d+)\s*u(?![\w])")),
    # positional variant markers common in bills: П1 / П4 / п6
    ("variant", re.compile(r"(?<![\w])п\s*(\d+)(?![\w])")),
    # elevation level: ``кота +3,60`` / ``-3,60`` - a bare signed one- or
    # two-digit number is a level mark, not a price-relevant dimension.
    # ``compare_work`` ignores this class entirely.
    ("level", re.compile(r"(?<![\w.,])([+-]\d{1,2}(?:[.,]\d+)?)")),
    # volume: ``V=120`` / ``V 120л`` - boiler/tank capacity. ``л`` alone is
    # always litres; bare ``V=`` is the bill convention for volume (voltage
    # reads ``220V``/``U=``, never ``V=220``). A ``V=`` number followed by a
    # rate denominator is a FLOW spec (``V=2500м3/час``), not tank volume.
    ("volume_l", re.compile(
        r"\bv\s*=\s*(\d+(?:[.,]\d+)?)(?!\d)(?!\s*(?:[mм]3|[mм]³|л|куб\.?\s*м)\s*/)"
        r"|(\d+(?:[.,]\d+)?)\s*л\b(?!\s*/)")),
    # conductor cross-section: 35мм2 / 2.5mm² - glued or spaced, any script.
    ("section", re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:mm2|мм2|mm²|мм²|кв\.?\s*мм)\b")),
    # wattage: ``40W`` / ``40 W`` / ``40 вт`` is a point; ``10-29W`` is a
    # declared range that mints two bound values (``>=10``, ``<=29``) so the
    # envelope logic can tell a 24W card inside it from a 40W card outside.
    # kW/kVA/мвт stay on the ``power`` class - its values carry the unit, so
    # a bare W never aliases into them. ``до 29W``/``над 10W`` mint bounds
    # through the same prefix scan dim_len uses.
    ("wattage", re.compile(
        r"(?:(\d+(?:[.,]\d+)?)\s*[-–—]\s*)?(\d+(?:[.,]\d+)?)\s*(?:w|вт)\b(?!\w)")),
    # ingress protection: IP65 / IP-44 / ИП 54 - two digits, never the model
    # tail of a camera code (IP-310, OWL 4G).
    ("protection_ip", re.compile(r"(?<!\w)[iі][pр]\s*[-–]?\s*(?<!\d)(\d{2})(?!\d)")),
    # radiator section count: 4 глидера / 5 глидера / 6 члена.
    ("sections", re.compile(r"\b(\d+)\s*(?:глидер\w*|член\w*)\b")),
    # modulus / compressive strength: E=450 MPa / 30 MPa / 350мпа
    ("mpa", re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:mpa|мпа)\b")),
    # load / force rating: 50 kN / 125 кн
    ("force_kn", re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:kn|кн)(?!/)\b")),
)

# Ply/coat count names the product variant (1-ply vs 2-ply membrane is a
# different spec and a different price), so it is an identity spec like
# diameter - and bills write the count as a word (``два пласта``) as often
# as a digit (``2 слоя``), which is why it scans outside the _HAS_DIGIT_RE
# gate in _extract_specs_from_norm. Layer nouns are enumerated explicitly
# so ``пластмаса``/``наслояване``/``слойка`` never mint a count; ``бр.``
# between numeral and noun is tolerated (``3 бр. слоя``).
_LAYERS_NUM_WORDS = {
    "един": "1", "една": "1", "едно": "1",
    "два": "2", "две": "2", "дву": "2",
    "три": "3", "четири": "4",
}
# ``_normalized_parse_text`` folds й->и, so the noun set must name both
# surface spellings: слой->слои, слойна->слоина. ``слоик`` (слойка) and
# ``наслояване`` still refuse - only the enumerated endings mint a count.
_LAYERS_RE = re.compile(
    r"(?<!\w)(\d+|един|една|едно|два|две|дву|три|четири)"
    r"[\s\-–]*(?:бр\.?\s*)?"
    r"(?:пласта?|пластове|пластът|слои|слоя|слоеве|сло[йи]н\w*)\b")

# Attribute classes: semantic positions a number cannot express. "долен слой"
# (lower layer) against "горен слой" (upper layer) shares every lexical token
# and every spec class yet prices a different part of the job; "вътр. резба"
# against "външ. резба" is a different fitting. Each class canonicalises to a
# small value vocabulary so two surface spellings of one attribute meet.
_ATTRIBUTE_RES: tuple[tuple[str, re.Pattern[str], dict[str, str]], ...] = (
    (
        "position_vertical",
        re.compile(r"\b(долен|долна|долн\w*|горен|горна|горн\w*|среден|средна)\b"),
        {"дол": "lower", "гор": "upper", "сред": "middle"},
    ),
    (
        "thread_side",
        re.compile(r"\b(вътр\w*|външ\w*)\.?\s+резб\w*"),
        {"вътр": "inner", "външ": "outer"},
    ),
    (
        "size_class",
        re.compile(r"\b(едроразмер\w*|средноразмер\w*|дребноразмер\w*|едрогабарит\w*)\b"),
        {"едр": "xlarge", "сред": "medium", "дребн": "small"},
    ),
    (
        "angle_deg",
        re.compile(r"\b(\d{2,3})\s*°"),
        {},
    ),
    # Variant qualifiers a number cannot express but a price can turn on:
    # flush vs surface mounting changes the install rate, EI60 is a fire
    # class, шуко is a socket standard, a self-closing door is not the
    # leaf a plain однокрила врата prices. Each must compare as a spec -
    # match corroborates, disjoint values conflict, silence refines - and
    # never survive as unexplained residual vocabulary.
    (
        "fire_rating",
        re.compile(r"(?<!\w)(?:[eе][iіи]|rei|реи)\s*(\d{2,3})(?!\w)"),
        {},
    ),
    (
        "mount_type",
        re.compile(r"\b(вград\w*|вгражд\w*|скрит\w*|външн\w*\s+(?:монт\w*|инстал\w*))\b"),
        {"вград": "flush", "вгражд": "flush", "скрит": "concealed", "външн": "surface"},
    ),
    (
        "socket_kind",
        re.compile(r"\b(шуко|schuko|френск\w*)\b"),
        {"шук": "schuko", "schuko": "schuko", "френск": "french"},
    ),
    (
        "lamp_tech",
        re.compile(r"\b(led|светодиод\w*|флуоресцент\w*|халоген\w*)\b"),
        {"led": "led", "светодиод": "led", "флуор": "fluorescent", "халог": "halogen"},
    ),
    (
        "door_leaf",
        re.compile(r"\b(еднокрил\w*|двукрил\w*|трикрил\w*)\b"),
        {"еднокрил": "single_leaf", "двукрил": "double_leaf", "трикрил": "triple_leaf"},
    ),
    (
        "self_closing",
        re.compile(r"\b(самозатварящ\w*)\b"),
        {"самозатварящ": "self_closing"},
    ),
    (
        "moisture_rated",
        re.compile(r"\b(противовлаж\w*|влагозащи\w*|влагоусто[ий]чив\w*|влагосто[ий]к\w*)\b"),
        {"противовлаж": "moisture_proof", "влагозащи": "moisture_proof",
         "влагоустойчив": "moisture_proof", "влагоустоичив": "moisture_proof", "влагостойк": "moisture_proof", "влагостоик": "moisture_proof"},
    ),
    (
        "moisture_load",
        re.compile(r"\b(влагонатоварв\w*)\b"),
        {"влагонатоварв": "moisture_load"},
    ),
    (
        "alarm_rated",
        re.compile(r"\b(алармен\w*)\b"),
        {"алармен": "alarm"},
    ),
    # Word-form pole counts merge into the numeric ``poles`` class:
    # "двуполюсен" and "2p" are the same breaking capacity.
    (
        "poles",
        re.compile(r"\b(еднополюс\w*|двуполюс\w*|триполюс\w*|четириполюс\w*)\b"),
        {"еднополюс": "1", "двуполюс": "2", "триполюс": "3", "четириполюс": "4"},
    ),
    (
        "switch_kind",
        re.compile(r"\b(сери[ий]н\w*\s+ключ\w*|кръстат\w*\s+ключ\w*|двоен\s+ключ\w*)\b"),
        {"серийн": "series", "сериин": "series", "кръстат": "crossover", "двоен": "double"},
    ),
    # Multiplicity of the priced thing itself: единичен/двоен/троен keys
    # and sockets price per gang, so "двоен" is a spec, not vocabulary.
    (
        "gang_count",
        re.compile(r"\b(единичн\w*|двоен|троен|четворен)\b"),
        {"единичн": "1", "двоен": "2", "троен": "3", "четворен": "4"},
    ),
)


def _attribute_value(cls: str, raw: str, aliases: dict[str, str]) -> str | None:
    """Canonical value of an attribute capture, via stem-prefix aliases."""
    token = raw.lower().strip().rstrip(".")
    if not aliases:
        return token
    for prefix, value in aliases.items():
        if token.startswith(prefix):
            return value
    return None

_DIM_LEN_TO_M = {"mm": Decimal("0.001"), "cm": Decimal("0.01"), "m": Decimal("1"),
                 "мм": Decimal("0.001"), "см": Decimal("0.01"), "м": Decimal("1")}

# EN 206 cube-strength (Bulgarian В-grade) to cylinder/cube C-class twins.
_CONCRETE_B_TO_C = {
    "12.5": "c8/10", "15": "c12/15", "20": "c16/20", "25": "c20/25",
    "30": "c25/30", "35": "c30/37", "40": "c32/40", "45": "c35/45",
    "50": "c40/50", "55": "c45/55", "60": "c50/60",
}


def _spec_value(raw: str) -> str | None:
    """Canonicalise one captured spec value so ``75`` meets ``75.0``."""
    try:
        return format(Decimal(raw.replace(",", ".")).normalize(), "f")
    except InvalidOperation:
        return None


def extract_specs(text: str | None) -> dict[str, set[str]]:
    """Return declared spec classes -> value sets for ``text``.

    Memoized through a frozen intermediate: the same corpus text is
    re-extracted once per process, and every caller still gets a fresh
    mutable dict so no shared state leaks between scorings.
    """
    return {cls: set(vals) for cls, vals in _extract_specs_frozen(text)}


_HAS_DIGIT_RE = re.compile(r"\d")
_ANY_ATTR_RE = re.compile("|".join(f"(?:{p.pattern})" for _, p, _ in _ATTRIBUTE_RES))
_BOUND_PREFIX_RE = re.compile(r"(?<!\w)(до|под|от|над)\s+(\d+(?:[.,]\d+)?)?\s*$")
_BOUND_TO_RE = re.compile(r"\s*до\s+\d")
_WATT_PREFIX_RE = re.compile(r"(?<!\w)(до|под|над)\s*$")


# Diameter glyphs are the ф notation (2026-12-03). ``fold_accents`` turns Ø/ø
# into a Latin ``o`` - read only glued, so a spaced ``Ø 110`` was size-silent -
# and leaves ∅ (U+2205) untouched, so ``∅50`` was too: 678 awarded analyses
# never conflicted on bore. The same three glyphs were already folded at the
# call sites that store signatures (``hash_lane.spec_set``, ``parse_work``),
# so folding them here changes no stored signature; ⌀ (U+2300) is not among
# them and stays out until the re-sign lane runs for it.
_DIAMETER_GLYPHS = str.maketrans({"∅": "ф", "Ø": "ф", "ø": "ф"})


@lru_cache(maxsize=131072)
def _extract_specs_frozen(text: str | None) -> tuple[tuple[str, frozenset[str]], ...]:
    if not text:
        return ()
    text = text.translate(_DIAMETER_GLYPHS)
    norm = _DIM_RE.sub(_dim_token, fold_accents(_strip_example_spans(text)).lower())
    norm = _FUSED_MAT_RE.sub(r"\1 \2", norm)
    if not norm.strip():
        return ()
    return _extract_specs_norm_cached(norm)


@lru_cache(maxsize=131072)
def _extract_specs_norm_cached(norm: str) -> tuple[tuple[str, frozenset[str]], ...]:
    return tuple(
        (cls, frozenset(vals)) for cls, vals in _extract_specs_from_norm(norm).items()
    )


def _extract_specs_from_norm(norm: str) -> dict[str, set[str]]:
    """Return declared spec classes -> value sets for normalized ``norm``."""
    specs: dict[str, set[str]] = {}
    for m in _LAYERS_RE.finditer(norm):
        specs.setdefault("layers", set()).add(
            _LAYERS_NUM_WORDS.get(m.group(1), m.group(1)))
    if _HAS_DIGIT_RE.search(norm):
        claimed = [m.span()
                   for cls, pattern in _SPEC_RES if cls in ("concrete", "dim_pair")
                   for m in pattern.finditer(norm)]
        for cls, pattern in _SPEC_RES:
            for match in pattern.finditer(norm):
                if cls in ("dim_len", "dim_area", "dim_vol") and any(
                        start <= match.start() < end
                        for start, end in claimed):
                    continue
                groups = match.groups()
                value: str | None
                if cls == "concrete":
                    b_grade = groups[2] if groups[2] is not None else groups[3]
                    if b_grade is not None:
                        value = _CONCRETE_B_TO_C.get(b_grade.replace(",", "."), f"v{b_grade}")
                    else:
                        value = f"c{groups[0]}/{groups[1]}"
                elif cls == "dim_len":
                    try:
                        metres = Decimal(groups[0].replace(",", ".")) * _DIM_LEN_TO_M[groups[1]]
                    except InvalidOperation:
                        continue
                    value = format(metres.normalize(), "f")
                    prefix = norm[max(0, match.start() - 16):match.start()]
                    bound = _BOUND_PREFIX_RE.search(prefix)
                    if bound:
                        word, integer = bound.group(1), bound.group(2)
                        if integer is not None:
                            metres = (Decimal(integer.replace(",", "."))
                                      + metres / (Decimal(10) ** len(groups[0])))
                            value = format(metres.normalize(), "f")
                        if word in ("до", "под"):
                            value = f"<={value}"
                        elif word == "над":
                            value = f">={value}"
                        elif _BOUND_TO_RE.match(norm[match.end():]):
                            value = f">={value}"
                elif cls == "dim_pair":
                    a = _spec_value(groups[0])
                    b = _spec_value(groups[1])
                    c = _spec_value(groups[2]) if len(groups) > 2 and groups[2] is not None else None
                    if norm[match.end():].lstrip().startswith("°"):
                        if a:
                            specs.setdefault("diameter", set()).add(a)
                        value = None
                    elif a and b and c:
                        value = f"{a}x{b}x{c}"
                    else:
                        value = f"{a}x{b}" if a and b else None
                elif cls == "power":
                    base = _spec_value(groups[0])
                    value = f"{base}{groups[1]}" if base else None
                elif cls == "wattage":
                    hi = _spec_value(groups[1])
                    lo = _spec_value(groups[0]) if groups[0] is not None else None
                    if lo is not None and hi is not None:
                        specs.setdefault(cls, set()).update((f">={lo}", f"<={hi}"))
                        value = None
                    elif hi is not None:
                        prefix = norm[max(0, match.start() - 16):match.start()]
                        bound = _WATT_PREFIX_RE.search(prefix)
                        if bound and bound.group(1) in ("до", "под"):
                            value = f"<={hi}"
                        elif bound and bound.group(1) == "над":
                            value = f">={hi}"
                        else:
                            value = hi
                    else:
                        value = None
                elif cls == "volume_l":
                    value = _spec_value(groups[0] if groups[0] is not None else groups[1])
                else:
                    value = _spec_value(groups[0])
                if value is not None and _spec_numeric(value) != 0:
                    specs.setdefault(cls, set()).add(value)
    if _ANY_ATTR_RE.search(norm):
        for cls, pattern, aliases in _ATTRIBUTE_RES:
            for match in pattern.finditer(norm):
                value = _attribute_value(cls, match.group(1), aliases)
                if value is not None:
                    specs.setdefault(cls, set()).add(value)
    class_pairs = {v.lstrip("c").replace("/", "x")
                   for vals in specs.values() for v in vals
                   if "/" in v}
    if class_pairs & specs.get("dim_pair", set()):
        specs["dim_pair"] -= class_pairs
        if not specs["dim_pair"]:
            del specs["dim_pair"]
    return specs


# Spec classes that name the same physical dimension under different keys.
# Family notations file values as ``cable_<name>`` (a historical prefix, not
# a cable claim) while the generic extractor uses bare names, so one ``Ф32``
# token can sit under ``diameter`` AND ``cable_dn``. Comparing raw keys
# reports a naming artifact as a missing fact - the map folds every alias
# to one canonical class. ``power`` values carry their unit (``12kw``) so
# family bare numbers union harmlessly; ``inch_connection`` stays separate
# because an inch mark is not a millimetre bore.
_SPEC_CLASS_ALIASES = {
    "dn": "diameter",
    "od": "diameter",
    "diam_mm": "diameter",
    "rebar_d": "diameter",
    "class": "concrete",
    "pn": "pressure",
}


def canonical_spec_classes(
    specs: dict | tuple | None,
) -> dict[str, set[str]]:
    """Merge spec classes that name the same dimension into canonical keys.

    ``cable_`` prefixes strip to the bare class; the aliases above fold
    family spellings (``dn``, ``diam_mm``, ``rebar_d``) onto the generic
    class. Values union across folded keys - one fact under two names is
    still one fact. Accepts either the signature's tuple-of-pairs shape or
    a plain dict.
    """
    out: dict[str, set[str]] = {}
    for cls, values in dict(specs or {}).items():
        key = cls[6:] if cls.startswith("cable_") else cls
        key = _SPEC_CLASS_ALIASES.get(key, key)
        out.setdefault(key, set()).update(values)
    return out


def _spec_numeric(value: str) -> Decimal | None:
    try:
        return Decimal(value.lstrip("<>=").strip())
    except InvalidOperation:
        return None


def _spec_envelope(
    values: frozenset[str] | set[str],
) -> tuple[list[Decimal], Decimal | None, Decimal | None]:
    """Split declared spec values into plain points and the bound envelope:
    ``<=`` values tighten to the lowest ceiling, ``>=`` to the highest floor.
    Non-numeric values contribute no points - they only ever compare verbatim.
    """
    points, lower, upper = [], None, None
    for value in values:
        number = _spec_numeric(value)
        if number is None:
            continue
        if value.startswith("<="):
            upper = number if upper is None else min(upper, number)
        elif value.startswith(">="):
            lower = number if lower is None else max(lower, number)
        else:
            points.append(number)
    return points, lower, upper


def _spec_values_overlap(q_values, c_values) -> bool:
    """Bound-aware spec compatibility: a shared declared value, a point
    inside the other side's declared envelope, or overlapping envelopes.
    ``стена 12см`` (0.12) fits ``страници до 30см`` (<=0.3); ``стена 40см``
    does not. Bare sets with no bounds behave exactly like disjointness."""
    if not q_values or not c_values:
        return False
    if q_values & c_values:
        return True
    q_pts, q_lo, q_hi = _spec_envelope(q_values)
    c_pts, c_lo, c_hi = _spec_envelope(c_values)
    bounded_c = c_lo is not None or c_hi is not None
    bounded_q = q_lo is not None or q_hi is not None
    if bounded_c and any(
            (c_lo is None or p >= c_lo) and (c_hi is None or p <= c_hi)
            for p in q_pts):
        return True
    if bounded_q and any(
            (q_lo is None or p >= q_lo) and (q_hi is None or p <= q_hi)
            for p in c_pts):
        return True
    if bounded_q and bounded_c:
        return ((q_hi is None or c_lo is None or c_lo <= q_hi)
                and (q_lo is None or c_hi is None or q_lo <= c_hi))
    return False


def _spec_values_cover(covering, asked) -> bool:
    """Every asked spec value is answered: present verbatim, or a plain
    point inside the covering side's declared bound envelope. A bound ask
    (``до 30см``) is only covered by the same bound stated verbatim - a
    point spec inside it cannot prove the whole range."""
    if not asked:
        return False
    if asked <= covering:
        return True
    _, c_lo, c_hi = _spec_envelope(covering)
    if c_lo is None and c_hi is None:
        return False
    for value in asked:
        if value in covering:
            continue
        if value[:1] in "<>":
            return False
        number = _spec_numeric(value)
        if number is None:
            return False
        if not ((c_lo is None or number >= c_lo)
                and (c_hi is None or number <= c_hi)):
            return False
    return True


# ── Comparison reading (2026-12-03) ─────────────────────────────────────────
#
# ``extract_specs`` feeds the signature stored on every corpus row
# (``hash_lane.spec_set``) and the corpus price matcher. No lane re-mints a
# stored ``hash_lane``, so a reading change there leaves stored signatures
# stale (measured: 8,668 rows for the readings below). These readings
# therefore live here, where two texts are COMPARED (``spec_conflicts``, the
# norm and analysis scorers): an inch size is a size, a bore after
# до/под/над (or от .. до) is a bracket, ⌀ is ф, Di/ID is a bore.

_COMPARE_GLYPHS = str.maketrans({"⌀": "ф"})
_BORE_MARK = r"(?:ф|f|dn|дн|od|∅|ø)"
_BORE_BRACKET_RE = re.compile(
    r"(?<!\w)(до|под|над)\s*" + _BORE_MARK + r"\s*=?\s*(\d+(?:[.,]\d+)?)")
_BORE_RANGE_RE = re.compile(
    r"(?<!\w)от\s*" + _BORE_MARK + r"?\s*=?\s*(\d+(?:[.,]\d+)?)\s*(?:мм|mm)?\s*до\s*"
    + _BORE_MARK + r"?\s*=?\s*(\d+(?:[.,]\d+)?)")
_INNER_BORE_RE = re.compile(r"(?<!\w)(?:di|id)\s*=?\s*(\d{2,4}(?:[.,]\d+)?)(?![\w.,])")


@lru_cache(maxsize=131072)
def _comparable_specs_frozen(text: str | None) -> tuple[tuple[str, frozenset[str]], ...]:
    if not text:
        return ()
    from app.modules.cost_match.bulgarian import inch_sizes

    text = text.translate(_COMPARE_GLYPHS)
    specs = extract_specs(text)
    low = text.lower()
    for m in _INNER_BORE_RE.finditer(low):
        value = _spec_value(m.group(1))
        if value is not None and _spec_numeric(value) != 0:
            specs.setdefault("diameter", set()).add(value)
    inches, members = inch_sizes(text, mixed_numbers=True)
    if inches:
        specs["inch_connection"] = inches
    if members:
        # The numerals of '3/4"' are the mark's, not a 3 mm bore or a 3x4 pair.
        if specs.get("diameter"):
            specs["diameter"] -= members
        if specs.get("dim_pair"):
            specs["dim_pair"] = {p for p in specs["dim_pair"]
                                 if not {_spec_value(n) for n in p.split("x")} <= members}
    if inches and specs.get("diameter"):
        specs["diameter"] -= inches  # 'Ф2"' is two inches, never a 2 mm bore
    bore = specs.get("diameter")
    if bore:
        bracket: dict[str, str] = {}
        for m in _BORE_RANGE_RE.finditer(low):
            lo, hi = _spec_value(m.group(1)), _spec_value(m.group(2))
            if lo in bore and hi in bore:
                bracket[lo], bracket[hi] = f">={lo}", f"<={hi}"
        for m in _BORE_BRACKET_RE.finditer(low):
            value = _spec_value(m.group(2))
            if value in bore and value not in bracket:
                bracket[value] = (">=" if m.group(1) == "над" else "<=") + value
        for value, bound in bracket.items():
            bore.discard(value)
            bore.add(bound)
    return tuple((cls, frozenset(vals)) for cls, vals in specs.items() if vals)


def comparable_specs(text: str | None) -> dict[str, set[str]]:
    """Declared specs of ``text`` as two texts are compared - ``extract_specs``
    plus inch sizes, bore brackets, ⌀ and Di/ID (see above). Never stored."""
    return {cls: set(vals) for cls, vals in _comparable_specs_frozen(text)}


def _inch_as_bore(specs: dict[str, set[str]], other: dict[str, set[str]]) -> dict[str, set[str]]:
    """An inch size is a nominal bore (3/4" = DN20) - compared as one only
    against a side that states no inch size of its own, so '3/4"' meets
    '∅20' while '3/4"/25' and 'ф25/ 3/4"' still agree on both."""
    if not specs.get("inch_connection") or other.get("inch_connection"):
        return specs
    from app.modules.cost_match.bulgarian import _INCH_TO_DN

    mapped = {_INCH_TO_DN[v] for v in specs["inch_connection"] if v in _INCH_TO_DN}
    if not mapped:
        return specs
    out = dict(specs)
    out["diameter"] = set(specs.get("diameter", ())) | mapped
    return out


def _specs_clash(cls: str, q_vals: set[str], c_vals: set[str]) -> bool:
    if cls == "diameter":
        q_brackets = {v for v in q_vals if v[:1] in "<>"}
        c_brackets = {v for v in c_vals if v[:1] in "<>"}
        if q_brackets == q_vals and c_brackets == c_vals:
            # 'до ф100' and 'до ф150' overlap but are two price brackets:
            # one product only when they are the same bracket.
            return q_vals != c_vals
    return not _spec_values_overlap(q_vals, c_vals)


def spec_conflicts(query: str | None, candidate: str | None) -> list[str]:
    """Return the spec classes where both sides declare disjoint values.

    ``["diameter"]`` means the bill line and the candidate both state a
    diameter and none of the stated values agree. Empty list means either no
    spec is declared or every shared class has at least one common value.
    Bound values (``до 30см``) overlap every point inside their range. Read
    with ``comparable_specs``: an inch size meets its DN, a bore inside a
    'до ф25' bracket fits it, two different bore brackets conflict.
    """
    q_specs = comparable_specs(query)
    c_specs = comparable_specs(candidate)
    q_specs, c_specs = _inch_as_bore(q_specs, c_specs), _inch_as_bore(c_specs, q_specs)
    return sorted(
        cls
        for cls, q_vals in q_specs.items()
        if cls in c_specs and _specs_clash(cls, q_vals, c_specs[cls])
    )


# ── Multilingual synonym index ──────────────────────────────────────────────

# Concept -> surface forms in en/de/fr/es/it/pt/ru (and common variants).
# Surface forms are normalised at build time, so accents and case here are
# only for readability. Add a language by appending its word to the concept.
_CONCEPT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "concrete": ("concrete", "beton", "hormigon", "calcestruzzo", "betao", "betong", "бетон"),
    "reinforcement": (
        "reinforcement",
        "reinforced",
        "rebar",
        "bewehrung",
        "bewehrt",
        "armierung",
        "armatura",
        "armato",
        "armata",
        "armadura",
        "armado",
        "armada",
        "ferraillage",
        "armature",
        "arme",
        "армированный",
        "арматура",
        "армиране",
        "армирана",
        "армиран",
        "армирани",
        "армирано",
        "армировка",
        "армировъчни",
        "армировъчна",
        "армировъчен",
        "арматурна",
        "refuerzo",
    ),
    "formwork": (
        "formwork",
        "shuttering",
        "schalung",
        "coffrage",
        "encofrado",
        "cassaforma",
        "casseforme",
        "cofragem",
        "опалубка",
        "кофраж",
        "кофражен",
    ),
    "masonry": (
        "masonry",
        "brickwork",
        "brick",
        "mauerwerk",
        "ziegel",
        "maconnerie",
        "ladrillo",
        "mattone",
        "muratura",
        "alvenaria",
        "кирпич",
        "кладка",
        "зидария",
        "тухла",
        "тухли",
        "тухлен",
        "тухлена",
        "тухлени",
        "газобетон",
        "блокчета",
    ),
    "plaster": (
        "plaster",
        "plastering",
        "render",
        "putz",
        "enduit",
        "revoco",
        "enlucido",
        "intonaco",
        "reboco",
        "штукатурка",
        "мазилка",
        "мазилки",
        "хастар",
        "хастарна",
        "хастарен",
        "хастарни",
    ),
    # Power-troweled / floated screed finish: the corpus writes
    # "пердашена замазка", bill lines write "шлайфана настилка" -
    # same operation, different vocabulary.
    "troweled": (
        "пердашена",
        "пердаш",
        "изпердашване",
        "шлайфана",
        "шлаифана",
        "шлайфани",
        "шлаифани",
        "шлайфована",
        "шлаифована",
        "шлайфован",
        "шлаифован",
    ),
    "insulation": (
        "insulation",
        "dammung",
        "isolation",
        "aislamiento",
        "isolamento",
        "isolante",
        "coibentazione",
        "isolamento",
        "утеплитель",
        "изоляция",
        "изолация",
        "топлоизолация",
        "изолационна",
    ),
    "painting": (
        "paint",
        "painting",
        "anstrich",
        "malerarbeiten",
        "peinture",
        "pintura",
        "pittura",
        "verniciatura",
        "покраска",
        "окраска",
        "краска",
        "боядисване",
        "боя",
        "латекс",
    ),
    "screed": ("screed", "estrich", "chape", "solera", "massetto", "стяжка", "замазка"),
    "excavation": (
        "excavation",
        "earthwork",
        "aushub",
        "erdarbeiten",
        "terrassement",
        "excavacion",
        "scavo",
        "escavacao",
        "выемка",
        "земляные",
        "изкоп",
        "изкопни",
        "земни",
    ),
    "waterproofing": (
        "waterproofing",
        "abdichtung",
        "etancheite",
        "impermeabilizacion",
        "impermeabilizzazione",
        "impermeabilizacao",
        "гидроизоляция",
        "хидроизолация",
        "хидроизолационна",
    ),
    "tiling": (
        "tiling",
        "tile",
        "tiles",
        "fliesen",
        "carrelage",
        "alicatado",
        "baldosa",
        "piastrelle",
        "azulejo",
        "плитка",
        "фаянс",
        "теракот",
        "теракота",
        "гранитогрес",
        "гранит",
        "гранитни",
        "гранитна",
        "гранитен",
        "керамика",
        "керамични",
        "керамична",
        "плочки",
    ),
    "steel": ("steel", "stahl", "acier", "acero", "acciaio", "aco", "сталь", "стомана"),
    "timber": ("timber", "wood", "holz", "bois", "madera", "legno", "madeira", "дерево", "древесина", "дърво", "дървен", "дървени"),
    "door": ("door", "tur", "porte", "puerta", "porta", "дверь", "врата", "врати"),
    "elevator": ("elevator", "lift", "aufzug", "ascensor", "ascensore", "лифт", "асансьор", "асансьорна"),
    "window": ("window", "fenster", "fenetre", "ventana", "finestra", "janela", "окно", "прозорец", "прозорци", "дограма"),
    "roof": ("roof", "roofing", "dach", "toiture", "cubierta", "tejado", "tetto", "copertura", "кровля", "крыша", "покрив", "покривна"),
    "drywall": ("drywall", "plasterboard", "gipskarton", "trockenbau", "cartongesso", "гипсокартон", "гипскартон", "гипсфазер"),
    "pipe": ("pipe", "piping", "rohr", "tuyau", "tuberia", "tubo", "tubazione", "труба", "тръба", "тръби", "тръбопровод",
             # the adjective says the same thing: "тръбна топлоизолация" is insulation of pipes
             "тръбен", "тръбна", "тръбно", "тръбни"),
    "cable": ("cable", "wiring", "kabel", "cavo", "кабель", "проводка", "кабел", "кабели", "проводник"),
    "sand": ("sand", "sable", "arena", "sabbia", "areia", "песок", "пясък"),
    "aggregate": ("gravel", "aggregate", "kies", "gravier", "grava", "ghiaia", "гравий", "гравии", "щебень", "чакъл", "отсевки", "трошен"),
    "cement": (
        "cement",
        "zement",
        "ciment",
        "cemento",
        "цемент",
        "цимент",
        "циментна",
        "циментов",
        "циментова",
        "циментни",
    ),
    "wall": ("wall", "wand", "mur", "pared", "muro", "parete", "parede", "стена", "стени", "зид"),
    "slab": ("slab", "floor", "boden", "decke", "platte", "dalle", "losa", "solaio", "soletta", "плита", "перекрытие", "плоча", "плочи", "плочници"),
    "waterstop": ("waterstop", "fugenband", "гидрошпонка"),
    "membrane": ("membrane", "membran", "membrana", "мембрана"),
    "glazing": ("glazing", "glass", "glas", "verre", "vidrio", "vetro", "стекло", "стъкло", "остъкляване"),
    # ── Bulgarian country pack ────────────────────────────────────────────
    # Whole-word concepts Bulgarian bills use that the pan-European list
    # above never needed. Russian forms stay on their own concepts; these
    # are Bulgarian surface forms plus the shared EN/DE anchors so a bg
    # line also reaches a German or English base row.
    "demolition": (
        "demolition",
        "abbruch",
        "demolicion",
        "снос",
        "демонтаж",
        "демонтиране",
        "демонтажа",
        "разрушаване",
        "разрушавене",
        "разбиване",
        "разбивка",
        "съборяване",
        "събаряне",
        "куриране",
        "разваляне",
        "развалянето",
        "къртене",
        "къртенето",
        "разкъртване",
        "разчукване",
        "разчукването",
        "премахване",
        "премахването",
        "отстраняване",
        "отстраняването",
        "обичкарване",
        "разлепване",
        "фрезоване",
        "фрезоването",
        "очукване",
        "изрязване",
        "сваляне",
        "свалянето",
        "снемане",
        "разкрепване",
    ),
    "backfill": (
        "backfill",
        "fill",
        "verfullung",
        "relleno",
        "засыпка",
        "насип",
        "насипни",
        "засипване",
        "запълване",
    ),
    "haulage": (
        "haulage",
        "transport",
        "abtransport",
        "транспорт",
        "извозване",
        "депониране",
        "отпадъци",
        "отпадък",
        "изхвърляне",
        "сметоизвозване",
        "натоварване",
        "разтоварване",
    ),
    "foundation": (
        "foundation",
        "fundament",
        "fondation",
        "cimentacion",
        "фундамент",
        "основа",
        "основи",
    ),
    "beam": ("beam", "balken", "viga", "trave", "poutre", "балка", "греда", "греди"),
    "building": (
        "building",
        "gebaude",
        "edificio",
        "batiment",
        "здание",
        "сграда",
        "сгради",
        "сградна",
    ),
    "column": (
        "column",
        "stutze",
        "columna",
        "colonna",
        "poteau",
        "колона",
        "колони",
        "стълб",
        "колонни",
    ),
    "ceiling": ("ceiling", "decke", "techo", "plafond", "soffitto", "таван", "тавани", "таванна"),
    "flooring": (
        "flooring",
        "bodenbelag",
        "suelo",
        "revetement",
        "pavimento",
        "настилка",
        "настилки",
        "настилката",
        "настилките",
        "паваж",
        "павета",
        "платно",
        "платна",
    ),
    "primer": (
        "primer",
        "grundierung",
        "imprimacion",
        "грунд",
        "грундиране",
        "грундиращ",
    ),
    "mortar": ("mortar", "mortel", "mortero", "malta", "разтвор", "малтер"),
    "foil": ("foil", "folie", "film", "фолио", "найлон", "наилон"),
    "polyethylene": (
        "polyethylene",
        "polythene",
        "полиетилен",
        "полиетиленово",
        "полиетиленова",
        "полиетиленени",
    ),
    "adhesive": ("adhesive", "kleber", "colle", "лепило", "лепяща"),
    "curb": ("curb", "kerb", "bordstein", "бордюр", "бордюри"),
    # Road signage: "пътни знаци" and "табели" are the same object class in
    # road bills - знак marks it, табела is the fixed-phrase twin. Mention
    # evidence only; the family pattern still needs път+знак together so a
    # bare "информационна табела" never claims the road_sign object.
    "road_sign": (
        "знак",
        "знака",
        "знаци",
        "знаците",
        "табела",
        "табели",
        "табелка",
        "табелки",
        "табелката",
    ),
    # Road line-marking: "хоризонтална маркировка" / "пътна маркировка" is
    # its own priced work class, not generic painting.
    "marking": (
        "маркировка",
        "маркировката",
        "маркировки",
        "маркировките",
        "маркиране",
    ),
    "fence": ("fence", "zaun", "valla", "cloture", "ограда", "огради", "ограден"),
    "staircase": (
        "stairs",
        "staircase",
        "treppe",
        "escalera",
        "scala",
        "стълба",
        "стълби",
        "стълбище",
        "стълбче",
        "стълбчета",
        "стълбч",
        "стълбаа",
        "стълбиц",
        "стъпала",
        "стъпало",
        "стъпени",
        "стъпе",
    ),
    "asphalt": (
        "asphalt",
        "asfalt",
        "асфалт",
        "асфалтова",
        "асфалтови",
        "асфалтов",
        "асфалтово",
        "асфалтобетон",
        "асфалтобетонова",
        "асфалтобетонов",
        "асфалтобетонови",
        "асфалтобетонна",
    ),
    "joint": (
        "joint",
        "fuge",
        "junta",
        "фуга",
        "фуги",
        "фугата",
        "фугите",
        "фугиране",
        "фугиращ",
        "фугираща",
        "деформационна",
        "деформационен",
        "дилатационна",
        "дилатационен",
    ),
    "sealant": (
        "sealant",
        "silikon",
        "dichtmasse",
        "sellador",
        "силикон",
        "уплътнение",
        "уплътнител",
        "уплътнителна",
        "уплътнителен",
        "подпълващ",
        "връв",
        "шнур",
    ),
    "polystyrene": (
        "polystyrene",
        "styrofoam",
        "полистирол",
        "пенополистирол",
        "стиропор",
        "фибран",
        "екструдиран",
    ),
    "scaffold": (
        "scaffold",
        "scaffolding",
        "gerust",
        "andamio",
        "echafaudage",
        "скеле",
    ),
    "putty": ("putty", "spachtel", "masilla", "шпакловка", "кит"),
    "repair": (
        "repair",
        "renovation",
        "ремонт",
        "ремонтна",
        "обновяване",
        "reparatur",
        "instandsetzung",
        "renovierung",
        "sanierung",
        "reparacion",
        "renovacion",
        "подмяна",
        "изкърпване",
        "пренареждане",
        "корекция",
        "коригиране",
    ),
    "gypsum_fiber": ("gipsfaser", "феромакел", "фиброгипс"),
    "hpl": ("hpl", "компактплоча"),
    # Rückwand (bar/counter back panel) — phonetically misspelled in
    # bills constantly; fold every plausible Bulgarian spelling onto one
    # token so a typo'd line still hits the correctly-spelled corpus row.
    "ruckwand": (
        "рукванд",
        "рюкванд",
        "рокванд",
        "рикванд",
        "руквант",
        "рюквант",
        "роквант",
        "рукванди",
        "рюкванди",
        "рокванди",
        "рукванда",
        "руквенд",
    ),
    # Delivery/installation verbs Bulgarian bills abbreviate relentlessly
    # ("Дост.и монтаж врата..."). Surface forms stay whole words; the
    # abbreviated spellings ride on the same concept.
    "delivery": (
        "delivery",
        "lieferung",
        "livraison",
        "entrega",
        "доставка",
        "доставката",
        "доставяне",
        "досавка",
        "досавк",
        "дост",
        "дос",
        "снабдяване",
        "снабд",
        "dostavka",
    ),
    "installation": (
        "installation",
        "montage",
        "montaj",
        "монтаж",
        "монт",
        "мон",
        "монтиране",
        "полагане",
        "направа",
        "изработка",
        "изпълнение",
        "иззиждане",
        "зиждане",
        "зидане",
        "поставяне",
        "сглобяване",
        "изграждане",
        "лепене",
        "дюбелиране",
        "забиване",
        "обръщане",
        "нивелиране",
        "изравняване",
        "подравняване",
        "укрепване",
        "шлайфане",
        "шлаифане",
        "ваксане",
        "прокарване",
        "напасване",
        "огъване",
        "обработка",
        "редене",
        "нареждане",
    ),
    "cleaning": ("cleaning", "reinigung", "limpieza", "почистване", "почистването", "чистене"),
    "excavator": ("excavator", "bagger", "excavadora", "багер", "екскаватор"),
    "concrete_mixer": ("mixer", "mischer", "hormigonera", "бетонобъркачка"),
    "sauna": ("sauna", "сауна"),
    "profile": ("profile", "profil", "perfil", "профил", "профили"),
    "rail": ("rail", "schiene", "riel", "релса", "парапет", "ограждане"),
    # ── MEP / fit-out clusters seen on real Bulgarian bills ────────────────
    "fan": ("fan", "ventilator", "вентилатор", "вентилаторен", "вентилаторна"),
    "pump": ("pump", "pumpe", "pompa", "bomba", "помпа", "помпи", "помпена"),
    "reducer": (
        "reducer",
        "reduktion",
        "намалител",
        "преход",
        "редукция",
    ),
    "duct": (
        "duct",
        "kanal",
        "въздуховод",
        "въздуховоди",
        "канален",
        "спиро",
        "spiro",
        "лампен",
        "лампени",
    ),
    "recuperator": (
        "recuperator",
        "рекуператор",
        "рекуперативен",
        "рекуперативна",
    ),
    "nozzle": ("nozzle", "duse", "дюза", "дюзи", "шапка", "зонт"),
    "fridge": ("refrigerator", "fridge", "kuhlschrank", "хладилник", "хладилна"),
    "box": ("box", "kasten", "caja", "кутия", "кутии", "шкаф"),
    "cap": ("cap", "kappe", "deckel", "капак", "капаци"),
    "plastic": (
        "plastic",
        "kunststoff",
        "пластмаса",
        "пластмасов",
        "пластмасова",
        "пвц",
        "pvc",
        # Mixed-keyboard spellings after _deconfuse_word folds stray Latin
        # letters: "РVС" -> "рвс", "ПВС" is the same acronym misread.
        "рвс",
        "пвс",
    ),
    "cladding": (
        "cladding",
        "verkleidung",
        "облицовка",
        "облицоване",
        "обшивка",
        "обшиване",
    ),
    "elbow": ("elbow", "knie", "bogen", "коляно", "колена"),
    "grate": ("grate", "gitter", "roste", "решетка", "решетки", "рампа"),
    "bag": ("bag", "sack", "чувал", "чували"),
    "elastic": ("elastic", "elastisch", "еластична", "еластичен", "еластично"),
    "valve": ("valve", "ventil", "вентил", "клапа", "клапан", "кран"),
    "sensor": ("sensor", "датчик", "сензор"),
    "grounding": (
        "earthing",
        "grounding",
        "erdung",
        "заземителен",
        "заземяване",
        "заземление",
    ),
    "irrigation": ("irrigation", "bewasserung", "поливна", "апс"),
    "vinyl": ("vinyl", "винил", "винилова"),
    "filter": ("filter", "филтър", "филтри"),
    "metal_structure": ("металоконструкция", "металоконструкции"),
    "blinds": ("blinds", "jalusien", "жалузи", "щори"),
    "drainage": ("drainage", "drenazh", "дренаж", "дренажна", "дрениране"),
    "sewer": (
        "sewer",
        "sewage",
        "канализация",
        "канализацията",
        "канализацион",
        "канализаци",
        "канализац",
        "канализа",
        "канализ",
    ),
    "angle_bead": ("винкел", "винкли", "winkel", "ъгъл",
                   "ръбохранител", "ръбохранители", "ръбохранителя"),
    "aluminum": (
        "aluminum",
        "aluminium",
        "алуминиев",
        "алуминиева",
        "алуминиево",
        "алуминиеви",
        "алум",
    ),
    "spiral": ("spiral", "спирал", "спирала", "спирално", "спирален", "спирална", "спирални"),
    "rolled": ("rolled", "wound", "навит", "навид", "навита", "навида",
               "навито", "навидо", "навити", "навиди"),
    "plaster_coat": (
        "обмаз",
        "обмазка",
        "обмазване",
        "обмазна",
        "обмазен",
        "обмазно",
        "обмазни",
        "обмазъчна",
        "обмазъчен",
        "обмазъчно",
        "обмазъчни",
    ),
}

# Multilingual stopwords stripped before scoring so grammar glue words do not
# dilute the token overlap. Kept intentionally small and language-spanning.
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "and",
        "or",
        "for",
        "with",
        "in",
        "on",
        "to",
        "per",
        "der",
        "die",
        "das",
        "und",
        "mit",
        "aus",
        "fur",
        "von",
        "im",
        "le",
        "la",
        "les",
        "de",
        "du",
        "des",
        "et",
        "avec",
        "pour",
        "en",
        "el",
        "los",
        "las",
        "y",
        "con",
        "para",
        "il",
        "lo",
        "gli",
        "e",
        "di",
        "da",
        "o",
        "os",
        "as",
        "com",
        "и",
        "с",
        "из",
        "для",
        "на",
        # Bulgarian function words - carry no trade meaning yet otherwise
        # outscore real content words ("за", "по" matched every wall row
        # before the head noun even entered the candidate pool).
        "за",
        "по",
        "от",
        "в",
        "във",
        "върху",
        "над",
        "под",
        "до",
        "при",
        "чрез",
        "със",
        "без",
        "или",
        "като",
        "след",
        "преди",
        "около",
        "между",
        "включително",
        "вкл",
        "общо",
        "др",
        "други",
        "различни",
        # Reflexive particles glued to verb phrases ("въртящ се поток",
        # "сглобява се") - pure grammar, zero trade meaning; a corpus row
        # worded without them is still the same work.
        "се",
        "си",
        "съществуващ",
        "съществуващи",
        "съществуваща",
        "съществуващо",
        "нов",
        "нова",
        "нови",
        "вид",
        "част",
        "поз",
        "позиция",
        "смр",
    }
)

# Reverse index: normalised surface form -> concept token. Built once.
_SYNONYM_INDEX: dict[str, str] = {}
for _concept, _forms in _CONCEPT_SYNONYMS.items():
    _SYNONYM_INDEX[_concept] = _concept
    for _form in _forms:
        _SYNONYM_INDEX[normalize_text(_form)] = _concept
del _concept, _forms, _form  # keep module namespace clean

# Surface forms long enough to be safely recognised inside a compound word
# (>= 4 chars), used only for closed compounds like German "Stahlbetonwand"
# where several concepts are glued into one token with no separator.
_COMPOUND_FORMS: tuple[tuple[str, str], ...] = tuple(
    (form, concept) for form, concept in _SYNONYM_INDEX.items() if len(form) >= 4
)

# Only tokens at least this long are scanned for glued concepts, so ordinary
# short words never trip a spurious substring hit.
_COMPOUND_MIN_LEN = 8


@lru_cache(maxsize=65536)
def _decompose_compound(token: str) -> list[str]:
    """Return concept tokens glued inside a long compound, or ``[]``.

    German (and Cyrillic) closed compounds such as ``"stahlbetonwand"`` or
    ``"железобетонная"`` carry several concepts in one token. We scan the
    curated multi-character surface forms and return every concept that
    appears as a substring, so the compound still matches its parts.

    A substring hit is only evidence of a real compound when at least two
    DISTINCT outermost concepts glue together ("монтажни|шкаф"). A single
    concept plus grammatical tail is an inflected derivative, not a
    compound: ``монтаж|ен`` is the mounting-type adjective, not the verb,
    so it must not mint the ``installation`` process concept - and
    ``вентил`` inside ``вентилационен`` is a nested-span artifact, not a
    valve. For that single-prefix case the base surface form itself is
    minted (``монтаж``, ``вентил``, ``бетон``), which keeps every
    derivational gender/number spelling on one stem while holding
    adjective evidence separate from verb/concept mints.
    """
    if len(token) < _COMPOUND_MIN_LEN:
        return []
    hits: list[tuple[int, int, str, str]] = []
    for form, concept in _COMPOUND_FORMS:
        pos = token.find(form)
        while pos != -1:
            hits.append((pos, pos + len(form), form, concept))
            pos = token.find(form, pos + 1)
    # Nested spans are substring artifacts (монтаж inside демонтаж): only
    # the outermost matched forms carry real evidence.
    outer = [
        h for h in hits
        if not any(
            o[0] <= h[0] and o[1] >= h[1] and (o[0], o[1]) != (h[0], h[1])
            for o in hits
        )
    ]
    outer_concepts = {h[3] for h in outer}
    if len(outer_concepts) >= 2:
        found: dict[str, None] = {}
        for _, _, _, concept in outer:
            found.setdefault(concept, None)
        if "asphalt" in found and "асфалтобетон" in token:
            found.pop("concrete", None)
        return list(found)
    prefix = [h for h in outer if h[0] == 0]
    if len(outer_concepts) == 1 and prefix:
        return [prefix[0][2]]
    return []


@lru_cache(maxsize=131072)
def canonical_tokens(text: str | None) -> tuple[str, ...]:
    """Return meaning-bearing tokens for ``text`` in a language-neutral form.

    Each word is folded, lower-cased, mapped through the multilingual synonym
    index to a shared concept when known, and stopwords are dropped. Long
    closed compounds are split into their concept parts. The result is
    order-preserving and de-duplicated so scoring is stable.
    """
    seen: dict[str, None] = {}
    for token in normalize_text(text).split():
        if token in _STOPWORDS:
            continue
        canonical = _SYNONYM_INDEX.get(token)
        if canonical is not None:
            seen.setdefault(canonical, None)
            continue
        if token in _NEUTRAL_RESIDUAL_TOKENS:
            seen.setdefault(token, None)
            continue
        parts = _decompose_compound(token)
        if parts:
            for part in parts:
                seen.setdefault(part, None)
        else:
            # The index registers surface forms; an inflection ('преходи'
            # when only 'преход' is listed) escapes to its stem and never
            # reaches the concept. Re-asking the index on the stem hands
            # every inflection the concept its lemma owns.
            stem = _stem(token)
            canonical = _SYNONYM_INDEX.get(stem)
            seen.setdefault(canonical if canonical is not None else stem, None)
    return tuple(seen)


# ── Light stemming ──────────────────────────────────────────────────────────
# Bulgarian inflects heavily: зидария / зидарията / зидарии, колона / колони,
# плоча / плочи / плочници. The suffix ladder below strips the commonest
# nominal/adjectival endings once, so inflected surface forms meet on a stem.
# It only runs on tokens the synonym index did not claim, so curated concepts
# (стълба -> staircase, not "column") win over the crude stem. Longest suffix
# first keeps -ване/-ание noun stems intact before single-letter endings.
_STEM_SUFFIXES: tuple[str, ...] = tuple(
    sorted(
        (
            "ование", "уване", "яване", "аване", "ание", "ение", "ване",
            "ане", "ене", "яне", "ция", "ията", "ката", "ата", "ите",
            "ове", "еве", "ост", "ия", "та", "те", "ят", "ът", "ет",
            "на", "ни", "но", "ен", "а", "е", "о", "и", "й",
        ),
        key=len,
        reverse=True,
    )
)
_STEM_MIN = 4  # stems shorter than this merge unrelated words


@lru_cache(maxsize=131072)
def _stem(token: str) -> str:
    """Strip one inflectional ending; keep the token if nothing applies."""
    for suffix in _STEM_SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= _STEM_MIN:
            return token[: -len(suffix)]
    return token


# --- Unit normalisation (moved) -------------------------------------------
# The unit tables and helpers live in the vocabulary data layer now
# (``app.modules.cost_match.vocab.units_bg``); the names are re-bound here so
# existing callers/imports keep resolving while the old pipeline retires.
from app.modules.cost_match.vocab.units_bg import (  # noqa: F401
    _BULK_UNIT_RE,
    _CURRENCY_UNIT_PREFIX,
    _UNIT_CROSSSCRIPT,
    _UNIT_DIMENSION,
    _UNIT_MAGNITUDE,
    _fold_unit_key,
    _resolve_unit_key,
    _unit_key,
    _unit_norm,
    normalize_unit,
    unit_rate_factor,
    units_compatible,
)



# ── Brickwork area pricing ──────────────────────────────────────────────────
#
# Brick masonry is priced per square metre. A bill line that declares ``м³``
# for a brick-wall row carries no thickness the volume can be checked
# against, and the operator price book for this work is always per ``м²``.
# So for brick-family text - тухл*, зидар*/зидан*/зидам*, иззижд* (all forms
# of bricklaying), and the ``masonry`` concept ``тухла``/``зидария`` fold
# into - an area candidate is unit-compatible with a volume query. A volume
# candidate is eligible only when a thickness spec (``dim_len`` - д=25см,
# 12см, дебелина …) is declared on either side, the one case where cubic
# pricing is calculable. Bare ``wall``/``стена`` deliberately does NOT count:
# stone and reinforced-concrete walls legitimately price per м³.
_MASONRY_WORD_RE = re.compile(r"тухл|зидар|зидан|зидам|иззижд")


def _masonry_head(head: str) -> bool:
    """True when the identity head names brick-masonry work."""
    if not head:
        return False
    if "masonry" in canonical_tokens(head):
        return True
    return any(_MASONRY_WORD_RE.match(w) for w in head.split())


def _masonry_unit_compat(
    query_unit: str | None,
    candidate_unit: str | None,
    q_head: str,
    c_head: str,
) -> bool | None:
    """Never price a masonry volume with an area rate (or vice versa)."""
    q_dim = normalize_unit(query_unit)
    c_dim = normalize_unit(candidate_unit)
    if q_dim is None or c_dim is None:
        return None
    if q_dim == c_dim:
        if q_dim != "volume":
            return None
    elif {q_dim, c_dim} != {"area", "volume"}:
        return None
    if not (_masonry_head(q_head) or _masonry_head(c_head)):
        return None
    return q_dim == c_dim


# ── Data carriers ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Candidate:
    """A single cost-database entry to score against a query.

    ``payload`` carries opaque pass-through data (for example a Decimal
    unit rate and currency) that the matcher never mutates or coerces, so
    money stays Decimal-exact end to end.
    """

    ref: str
    text: str
    unit: str | None = None
    payload: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class MatchScore:
    """The confidence of one query-candidate comparison, fully explained."""

    confidence: float
    band: str  # "high" | "medium" | "low"
    factors: dict[str, float]
    reasons: list[str] = field(default_factory=list)
    # The canonical content tokens that actually bridged the two texts -
    # the evidence a reviewer validates, and the unit a ruling teaches from.
    shared_tokens: tuple[str, ...] = ()
    # Query content tokens no candidate word answered. Reported, never
    # penalised: "стълби" in a granite line explains nothing either way.
    unanswered_tokens: tuple[str, ...] = ()


@dataclass(frozen=True)
class MatchResult:
    """Outcome of matching a query against a set of candidates."""

    query: str
    candidate: Candidate | None
    score: MatchScore | None
    is_confident: bool
    tie: bool
    hint: str | None
    alternatives: list[tuple[Candidate, MatchScore]] = field(default_factory=list)
    # Pooled-price evidence: when the line asks for a composite
    # "доставка и монтаж" rate, every same-scope same-unit candidate is a
    # legitimate price observation and their median is the honest answer.
    # ``median_rate`` is expressed in the query's unit (converted rates),
    # ``pool_diverged`` marks a pool whose spread itself is suspicious.
    median_rate: Decimal | None = None
    median_candidate: Candidate | None = None
    pool_size: int = 0
    pool_min: Decimal | None = None
    pool_max: Decimal | None = None
    pool_diverged: bool = False
    # Every candidate scored, in rank order - the full evidence surface for
    # the reviewer, not just the top few.
    scored_all: list[tuple[Candidate, MatchScore]] = field(default_factory=list)
    # ``ref`` of every candidate that qualified for the median pool.
    pool_refs: frozenset[str] = frozenset()


_POOL_CONFIDENCE = 0.60
"""Minimum confidence for median-pool membership. The review floor (0.30)
admits any row sharing one content token - far too loose to be a price
observation for the line. A pool member must clear the same bar a person
would apply: real evidence, not a stray token."""

_NUMERIC_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)?")
"""A bare numeral is never a product anchor. ``1``/``2`` from ``1/2"`` match
the ``1``/``2`` in ``1 ¼ х 8`` / ``2 колектора`` - digits only carry identity
inside a spec form (``PN40``, ``ф75``), which contains letters and survives
this check."""


def _scope_signature(text: str | None) -> frozenset[str]:
    """The work-scope signature of a text: which action/process concepts it
    declares (``delivery``, ``installation``, ``demolition`` ...). Two rows
    price the same job only when their signatures agree - a доставка-only
    row and a доставка+монтаж row are different price kinds and must never
    share a median pool."""
    return frozenset(canonical_tokens(text)) & (_ACTION_CONCEPTS | _PROCESS_CONCEPTS)


def _composite_scope(signature: frozenset[str]) -> bool:
    """Whether the signature asks for a full composite rate - supply AND
    install together ("доставка и монтаж"). Median aggregation is defined
    only over composite pools; any other scope keeps the single best match."""
    return {"delivery", "installation"} <= set(signature)


@lru_cache(maxsize=262144)
def _tokens_equivalent(a: str, b: str) -> bool:
    """Two canonical tokens carry the same fact.

    Equal stems match outright; otherwise a prefix relation of at least
    five characters counts, so Bulgarian compounds and adjectival stems
    the suffix ladder cannot fully reduce still meet - ``гранит`` reaches
    ``гранитогрес``/``гранитн``-style leftovers, ``армир`` reaches
    ``армировъч``. Below five characters a prefix is too generic to trust.
    """
    if a == b:
        return True
    if len(a) < 5 or len(b) < 5 or a[:5] != b[:5]:
        return False
    lo, hi = (a, b) if len(a) <= len(b) else (b, a)
    if hi.startswith(lo):
        return True
    if a.isalpha() and b.isalpha():
        common = 5
        for ca, cb in zip(lo[5:], hi[5:]):
            if ca != cb:
                break
            common += 1
        if len(hi) - common <= 3 and len(lo) - common <= 2:
            return True
    return False


def _shared_tokens(q_cmp: set[str], c_cmp: set[str]) -> tuple[set[str], set[str]]:
    """The token pairs that actually match, morphological variants included.

    Returns ``(query-side matches, candidate-side matches)`` - both views,
    because one corpus token can answer several query words and the
    candidate's own coverage is the tiebreak view.
    """
    exact = q_cmp & c_cmp
    q_long = [qt for qt in q_cmp if qt not in exact and len(qt) >= 5]
    c_long = [ct for ct in c_cmp if len(ct) >= 5]
    if not q_long and len(exact) == len(c_cmp):
        return set(exact), set(exact)
    q_shared = set(exact)
    if q_long and c_long:
        for qt in q_long:
            p5 = qt[:5]
            if any(ct[:5] == p5 and _tokens_equivalent(qt, ct) for ct in c_long):
                q_shared.add(qt)
    c_rem = [ct for ct in c_long if ct not in exact]
    c_shared = set(exact)
    if c_rem:
        q_all_long = [qt for qt in q_cmp if len(qt) >= 5]
        if q_all_long:
            for ct in c_rem:
                p5 = ct[:5]
                if any(qt[:5] == p5 and _tokens_equivalent(qt, ct) for qt in q_all_long):
                    c_shared.add(ct)
    return q_shared, c_shared


def _band(confidence: float) -> str:
    """Map a raw confidence to a traffic-light band."""
    if confidence >= HIGH_CONFIDENCE:
        return "high"
    if confidence >= REVIEW_CONFIDENCE:
        return "medium"
    return "low"


# Operations a corpus row may add without changing the priced work: laying,
# priming, cleaning, connecting are ordinary delivery of the same job. A
# query that never states its verb can accept them; demolition, repair or
# haul added by the candidate mean a different scope.
_SAFE_CANDIDATE_OPS = frozenset({"install", "prime", "clean", "connect", "insulate"})

# Sources that carry an operator's declared price: a ruling, not a quote.
_OPERATOR_PRICE_SOURCES = frozenset({
    "operator_pricelist", "manual_entry", "user_upload",
    "client_directive", "custom", "estimate_confirmed",
})

# Locations the corpus may add that describe where, not what: an interior
# wall plaster is the same plaster. Facade or roof additions change the
# product (exterior-grade material, access equipment) and stay blocking.
_NEUTRAL_LOCATIONS = frozenset({"interior", "wall", "ceiling", "floor", "column"})

# Unexplained vocabulary that qualifies the destination or the finish, not
# the priced work. Everything price-relevant stays blocking: element names
# (foundation vs wall), unrecognised materials, technical modifiers.
_NEUTRAL_RESIDUAL_TOKENS = frozenset({
    "помещен", "санитар", "сутер", "сутерен", "зала", "коридор", "вход",
    "апартамент", "офис", "магазин", "склад", "експозицион", "кухн", "бан",
    "терас", "стопанск", "жилищн", "обществен", "пълн", "покрити", "финн",
    "двукратн", "еднократн", "нов", "към", "ев", "около", "между",
    "обикновен", "финализиращ", "санитарн", "сервизн",
    "кот", "кота", "клас", "детайл", "детаил", "съгласно", "проект", "виж", "вж", "част",
    "овк", "конструк", "конструкция", "обрат", "обратно", "ви", "тип",
    "асансьор", "лифт", "окоч", "окач", "новопроектиран", "новопроектира",
    "детаил", "подходящ", "ролк", "възможн", "кот",
    "вода", "водопроводн", "инстала", "ел",
    # Function words and filler the tokenizer keeps: prepositions,
    # conjunctions, inclusion verbs - they carry no priced content.
    "към", "да", "се", "със", "всичк", "включе", "включителн",
    "съгласн", "покрити", "пълн", "открит", "ев",
    # Stems of filler words whose full forms are already listed, plus
    # catalogue descriptor nouns that name no work identity.
    "обикнов", "дебел", "дебели", "модел", "избор", "размер", "обхват",
    "гранич", "граничн", "услов", "услови", "подбра", "подбран", "непрекъсн",
    "непрекъснат", "несортир", "несортиран", "зърнометр", "зърнометрич",
    # Product descriptors on the corpus side: "гладка основна мазилка при
    # ниско влагонатоварване" is the row describing its own product - the
    # load class is already a typed spec, and the adjectives add no ask.
    "гладк", "основ", "ниск", "висок",
    # Spec-sheet procedural filler: "приложени са всички необходими",
    # "следват указанията на производителя" describe compliance, never
    # the priced thing itself.
    "указан", "следват", "необходим", "приложени", "производител",
    "производителя", "брои", "многократ", "многократн", "употреб",
    "матриц", "еластомер", "полиуретанов", "структур", "структурн",
    "лице", "наклон", "микрофаск", "дистанционер", "показа", "мп",
    # Vendor names are provenance, not work identity: the operator's book
    # records which brick/switch was bought, and a bill silent on brand is
    # still priced by the row that names one.
    "винербергер", "рьофикс", "ceresit", "legrand", "niloe", "knauf",
    "baumit", "schneider", "abb", "tece", "geberit", "viessmann",
    "poroterm", "porotherm", "поротерм", "aquapanel", "аквапанел",
    "weber", "sika", "ytong", "итонг", "spiro", "спиро", "magna",
    "micromagna", "epomax", "cerinol", "antislip", "антистрип", "антислип",
    "eco", "aco", "lipumax", "polybond", "cellufill", "mapelastic",
    "vidiwoll", "vidiwall", "видивол", "rigips",
    "сжп", "подплотов", "подплотова", "окоплектова", "компектова",
    "окомплектова", "комплектова", "окоплектован", "компектован",
    # Family-level words: "метална конструкция" names a material family
    # the price does not turn on (BG metal work is practically steel) -
    # the object and remaining vocabulary carry the match.
    "метал",
    # Age, equipment and direction words a bill adds for the reader, not
    # the pricer: demolished roof tiles are all "стари", "с макара" names
    # the hoist not the work, "сваляне на земята" a direction, "им" a
    # pronoun. Counter-battens stay in ``inclusions`` where they compare
    # as work content - here they only stop counting as unexplained
    # residue. "фолио" echoes the vapour-barrier object it just named.
    "стар", "макар", "земя", "им", "контралетв", "foil",
    # Numerals and ordinals spelled out: "два", "втор" name a count the spec
    # layer already carries - they are never object identity. Doubled/halved
    # product forms (двоен, едногнезд) stay residual: they distinguish prices.
    "два", "две", "двет", "три", "трои", "четир", "пет", "шест", "седем",
    "осем", "девет", "десет", "брой", "броя", "брои", "един", "една", "едини",
    "единиц", "единич", "първ", "втор", "трет", "първоначал", "предход",
    "вторич", "еднократ", "двукрат",
    # Parameter nouns: width/height/length/flow/capacity name a spec the
    # typed layer compares, not the priced thing itself.
    "височи", "височ", "шири", "шир", "широчи", "дълж", "дължи", "дълбочи",
    "дълб", "дълбочин", "дебит", "напор", "наляг", "обем", "мощн",
    "мощност", "сечени", "сечением", "ниво", "нива", "нивот", "коеф",
    "коефициент", "съпротивл", "съпротивлениет", "консума", "консумира",
    "мин", "макс", "максимал", "минимал", "минус", "часов", "посок",
    "норм", "фрак", "площ", "режим", "регламент", "движ", "движениет",
    "пространств", "трапезар", "природ", "резолю", "консуматив",
    # Document and estimate boilerplate: footers, cross-references, vendor
    # qualifiers - no price content.
    "схем", "точк", "точков", "ддс", "стоин", "стоиност", "стоиностн",
    "непредвиде", "разход", "обща", "общи", "общот", "сметк", "количестве",
    "предвиде", "предвид", "приложе", "прилож", "производителя", "протокол",
    "специфика", "специализиран", "проектан", "проек", "депо",
    "приблизител", "препоръча", "предлож", "притежаващ", "проф", "приказк",
    # Trade adjectives, abbreviations and misspellings whose canonical form
    # is already neutral: "електрическа" marks a trade, never an object.
    "електр", "електрическ", "сантех", "водопр", "марка", "осв", "спец",
    "ед", "дв", "мм", "отрит", "откритос", "стандарт", "универсал",
    "комплекс", "ефектив", "ефективн", "техн", "технич", "техническ",
    "техничес", "крайстен", "краистен",
    # Road / layer placement framing & standard execution-method qualifiers.
    "банкет", "банк", "пласт", "слои", "слой", "състав", "фракц",
    "стабилизира", "стабилизиран", "пътн", "платн", "платно", "тротоар",
    "участък", "трасе", "механизира", "механизиран", "студе", "студен",
    "фрезо", "фрезован", "чрез", "начин",
})

# "5 бр.x1.35м" tokenizes to "бр x1 35m": the count separator x keeps the
# leading digit of the decimal it precedes. The lengths land in dim_len
# already, so the fragment carries no meaning of its own.
_COUNT_SEP_RE = re.compile(r"^[xх×]\d+$")


def _missing_class(item: str, q_work, c_work) -> str:
    """Classify one missing-evidence item: 'block' keeps the pair at review,
    'neutral' is a gap the unit price does not turn on, 'refine' marks a
    candidate material refinement whose pool ambiguity is checked later."""
    if item.startswith("work_spec_incomplete:"):
        # Silence is a refinement the pool arbitrates: a rival declaring
        # ANY value of the class proves the family carries it and the
        # silent row is a different product; an all-silent pool means the
        # corpus convention is not to spec this class. A row declaring a
        # strict subset of the ask stays blocking - it partially answered
        # and left the rest unverifiable.
        cls = item.split(":", 1)[1]
        q, c = (set(canonical_spec_classes(w.specs).get(cls, ()))
                for w in (q_work, c_work))
        # Bound-vs-point compatibility is real agreement: 'по под 5 см'
        # mints a '<=0.05' bound and a row declaring plain '0.05' answers
        # it - the verifier already knows bounds, so the missing-evidence
        # check must not re-litigate satisfied values as gaps.
        if _spec_values_overlap(q, c):
            return "refine"
        return "refine" if q < c or not c else "block"
    if item == "work_object_unknown":
        c_res_inc = set(c_work.residual_terms) | set(c_work.inclusions)
        q_res_inc = set(q_work.residual_terms) | set(q_work.inclusions)
        q_shared_res, _ = _shared_tokens(set(q_work.residual_terms), c_res_inc)
        c_shared_res, _ = _shared_tokens(set(c_work.residual_terms), q_res_inc)
        if not q_work.object and (
            (not c_work.object and bool(q_shared_res))
            or (
                q_work.residual_terms
                and len(q_shared_res) == len(set(q_work.residual_terms))
            )
        ):
            return "refine"
        if q_work.object and c_work.object and (bool(q_shared_res) or not q_work.residual_terms):
            return "refine"
        if q_work.object and not c_work.object and (
            c_work.residual_terms
            and len(c_shared_res) == len(set(c_work.residual_terms))
            and bool(set(q_work.materials) & set(c_work.materials))
        ):
            return "refine"
        return "block"
    if item == "work_exclusions_incomplete":
        return "block"
    if item == "work_object_unlabeled":
        return "neutral"
    if item == "work_material_incomplete":
        from app.modules.cost_match.work_catalog import material_covers
        q, c = set(q_work.materials), set(c_work.materials)
        # Candidate-extra material refines a silent ask - the pool arbitrates
        # whether "циментова" was luck. Compound constituents count as
        # covered: a вароциментова row does name a binder for a варова line
        # (lime_cement covers lime). A binder-silent row refines the same
        # way: a rival declaring a binder impeaches its silence, an
        # all-silent pool leaves the generic rate.
        if q < c or q <= material_covers(c) or not c:
            return "refine"
        return "block"
    if item == "work_location_incomplete":
        q, c = set(q_work.locations), set(c_work.locations)
        if not c:
            return "neutral"
        if q <= c:
            return "neutral" if (c - q) <= _NEUTRAL_LOCATIONS else "block"
        if c <= q:
            return "refine"
        return "refine"
    if item == "work_operation_unknown":
        from app.modules.cost_match.retrieval_bg import ANCILLARY_OPS
        from app.modules.cost_match.vocab.operations_bg import op_families
        # Same family vocabulary as compare_work and the fingerprint: a
        # careful-verb split (разваляне vs отстраняване) is not a missing
        # operation - the unmake family covers both.
        q = op_families(set(q_work.operations))
        c = op_families(set(c_work.operations))
        # Site operations bundled into the line (dig, refill, haul,
        # compact) are priced per object elsewhere - a quote silent about
        # the excavation around it still prices the pipe.
        if q <= c:
            extra = c - q
        elif c <= q:
            extra = q - c
        else:
            return "block"
        if not c and extra == {"install"}:
            # "Минерална вата + труд и материали" never says the verb, yet
            # it *is* the install price; a fully verb-silent quote against
            # an install-only bill is not a contradiction.
            return "neutral"
        if extra <= ANCILLARY_OPS:
            return "neutral"
        if q <= c and (extra - _SAFE_CANDIDATE_OPS) <= {"unmake"} \
                and q_work.object in {"formwork", "scaffold"}:
            # "разваляне на кофраж" is striking - every formwork price
            # carries removal; same for dismantling scaffold.
            return "neutral"
        if q <= c:
            return "neutral" if extra <= _SAFE_CANDIDATE_OPS else "block"
        if extra == {"unmake"} and q_work.object in {"formwork", "scaffold"}:
            # "монтаж и демонтаж" on scaffold/formwork is the canonical
            # cycle: a quote silent about the striking MAY still price it
            # bundled - the pool decides whether silence is convention.
            return "refine"
        # The query's extra operations are unpriced work - only the small
        # finishing verbs a unit rate implicitly carries may be excused;
        # a missing install or demolition is real money.
        return "neutral" if extra <= (_SAFE_CANDIDATE_OPS - {"install"}) else "block"
    if item == "work_scope_unknown":
        if not q_work.scope or not c_work.scope:
            return "refine"
        return "block"
    if item == "work_inclusions_incomplete":
        # Scope-inclusions are bundled work like operations: a row silent
        # about "вкл изолация" does not prove the rate covers it.
        return "neutral" if set(q_work.inclusions) <= set(c_work.inclusions) else "block"
    return "block"


def _refine_dim_value(item: str, w) -> frozenset:
    """Declared values of one missing-evidence dimension on a parsed work.

    Shared by the pool-divergence arbitration and the book-voter gate: an
    empty set means the work is silent on that dimension."""
    if item == "work_material_incomplete":
        return frozenset(w.materials)
    if item == "work_location_incomplete":
        return frozenset(w.locations)
    if item == "work_operation_unknown":
        return frozenset(w.operations)
    if item == "work_scope_unknown":
        return frozenset((w.scope,)) if w.scope else frozenset()
    if item == "work_inclusions_incomplete":
        return frozenset(w.inclusions)
    if item.startswith("work_spec_incomplete:"):
        return frozenset(canonical_spec_classes(w.specs).get(item.split(":", 1)[1], ()))
    return frozenset()


def score_match(
    query: str,
    candidate_text: str,
    *,
    query_unit: str | None = None,
    candidate_unit: str | None = None,
    prior: float = 1.0,
) -> MatchScore:
    """Score how well ``candidate_text`` answers ``query`` in ``[0, 1]``.

    The returned :class:`MatchScore` exposes every factor and a list of
    reason codes so the number is auditable. See the module docstring for
    the exact formula.
    """
    # Both sides read to the boilerplate tail only: "вкл…"/"крайна цена"/
    # "съгласно …" clauses declare price scope, not product identity. A head
    # twin is a twin match; tail words never score, never pool.
    from app.modules.cost_match.bulgarian import compare_work, deabbreviate, is_bulgarian, is_structural

    if is_bulgarian(query) or is_bulgarian(candidate_text):
        query = deabbreviate(query)
        candidate_text = deabbreviate(candidate_text)
    q_head = _head_text(query)
    c_head = _head_text(candidate_text)
    q_tokens = canonical_tokens(q_head)
    c_tokens = canonical_tokens(c_head)
    factors: dict[str, float] = {
        "query_coverage": 0.0,
        "term_overlap": 0.0,
        "unit_factor": 1.0,
        "action_factor": 1.0,
        "exact": 0.0,
    }
    reasons: list[str] = []
    if is_structural(query) or is_structural(candidate_text):
        factors["structural_row"] = 1.0
        return MatchScore(0.0, "low", factors, ["structural_row"])
    from app.modules.cost_match.work_context import is_work_fragment

    if is_work_fragment(query) or is_work_fragment(candidate_text):
        factors['work_context_missing'] = 1.0
        return MatchScore(0.0, 'low', factors, ['work_context_missing'])
    work_conflicts: list[str] = []
    work_missing: list[str] = []
    if is_bulgarian(query) and q_head != c_head:
        work_conflicts, work_missing = compare_work(query, candidate_text)

    # Unit relationship first: it can only reduce a score, never inflate it.
    # Brickwork bends the dimension rule: a м³ brick line with no thickness
    # still answers to the operator's per-м² price, and only a declared
    # thickness keeps per-м³ candidates eligible.
    compat = units_compatible(query_unit, candidate_unit)
    masonry = _masonry_unit_compat(query_unit, candidate_unit, q_head, c_head)
    if masonry is not None:
        compat = masonry
        if masonry:
            if normalize_unit(candidate_unit) == "area":
                factors["masonry_area"] = 1.0
                reasons.append("masonry_m2_equiv")
            else:
                reasons.append(
                    "masonry_m3_verbatim" if q_head == c_head
                    else "masonry_m3_thickness"
                )
        else:
            reasons.append("masonry_m3_no_thickness")
    elif compat is False and is_bulgarian(query):
        from app.modules.cost_match.bulgarian import parse_work as _pw_u

        qw_u = _pw_u(query)
        if qw_u.object in {"pipe", "cable", "duct"} and normalize_unit(candidate_unit) == "length":
            compat = True
        elif qw_u.object in {"vapor_barrier", "vapour_barrier", "waterproofing", "insulation"} and normalize_unit(candidate_unit) == "area":
            compat = True
    if compat is True:
        reasons.append("unit_match")
    elif compat is False:
        # Doctrine: a differently-dimensioned rate is not price evidence at
        # all - veto/quarantine, never demote. Zeroing the factor collapses
        # the score so the row can neither win, vote, nor sit in the
        # picker; only the explicit bridges above (masonry with declared
        # thickness, pipe->length, barrier->area) stay reachable.
        factors["unit_factor"] = 0.0
        factors["unit_veto"] = 1.0
        reasons.append("unit_mismatch")
        reasons.append("unit_veto")
    elif query_unit or candidate_unit:
        reasons.append("unit_unknown")

    if not q_tokens or not c_tokens:
        reasons.append("weak_overlap")
        return MatchScore(confidence=0.0, band="low", factors=factors, reasons=reasons)

    # Normalised exact equality short-circuits to a perfect content score.
    # Compared on heads: "X, вкл…" and "X. крайна цена" are the same row.
    if q_head == c_head:
        factors["exact"] = 1.0
        factors["query_coverage"] = 1.0
        factors["term_overlap"] = 1.0
        # The ordering tiebreak reads these factors: a verbatim row must
        # outrank partial matches that reached the same capped confidence,
        # not sit below them with unset (zero) sort keys.
        factors["candidate_coverage"] = 1.0
        shared = set(q_tokens) & set(c_tokens)
        factors["matched_tokens"] = float(len(shared))
        confidence = round(1.0 * factors["unit_factor"] * factors["action_factor"], 4)
        reasons.insert(0, "exact_match")
        return MatchScore(
            confidence=confidence,
            band=_band(confidence),
            factors=factors,
            reasons=reasons,
            shared_tokens=tuple(sorted(shared)),
            unanswered_tokens=(),
        )

    q_set = set(q_tokens)
    c_set = set(c_tokens)

    # Action family: "Демонтаж на теракот" and "направа на облицовка фаянс"
    # share the tiles but describe opposite jobs. When both sides declare a
    # family and the families disagree, the candidate is a different kind of
    # work - it must not read as confident whatever the nouns say.
    q_actions = q_set & _ACTION_CONCEPTS
    c_actions = c_set & _ACTION_CONCEPTS

    # Coverage and overlap run on content tokens only: process concepts and
    # generic mass nouns are stripped so "Доставка и монтаж на X" cannot ride
    # its prefix into a match with "Доставка и монтаж на Y". Degenerate
    # sides (all process words) fall back to the full set so a query like
    # "демонтаж" alone still finds the generic demolition rows. A declared
    # action the other side does not share is counted as unexplained query
    # content - it widens the denominator instead of bridging the numerator.
    q_content = q_set - _PROCESS_CONCEPTS - _GENERIC_TERMS
    c_content = c_set - _PROCESS_CONCEPTS - _GENERIC_TERMS
    if is_bulgarian(query) and not work_conflicts:
        from app.modules.cost_match.bulgarian import parse_work as _pw_sc
        from app.modules.cost_match.work_catalog import definitions, notation

        q_pw, c_pw = _pw_sc(query), _pw_sc(candidate_text)
        q_def = q_pw.object if q_pw.object in definitions() else None
        c_def = c_pw.object if c_pw.object in definitions() else None
        if q_def and q_def == c_def:
            q_values, q_remainder = notation(query, q_def)
            c_values, c_remainder = notation(candidate_text, c_def)
            if q_values and c_values:
                q_content = (set(canonical_tokens(_head_text(q_remainder))) - _PROCESS_CONCEPTS - _GENERIC_TERMS)
                c_content = (set(canonical_tokens(_head_text(c_remainder))) - _PROCESS_CONCEPTS - _GENERIC_TERMS)
                q_content.update(f'work:{name}:{value}' for name, values in q_values for value in values)
                c_content.update(f'work:{name}:{value}' for name, values in c_values for value in values)
                factors['canonical_definition'] = 1.0
    q_cmp = q_content or q_set
    c_cmp = c_content or c_set
    q_shared, c_shared = _shared_tokens(q_cmp, c_cmp)
    inter = len(q_shared)
    q_denom = len(q_cmp) + len(q_actions - c_actions)
    c_denom = len(c_cmp) + len(c_actions - q_actions)
    coverage = inter / q_denom
    # Dice coefficient: symmetrical size penalty both ways - a one-word
    # candidate ("Розетки") can no longer claim full overlap against a long
    # line, and a verbose catalogue row pays for its extra spec words.
    overlap = 2 * inter / (q_denom + c_denom)
    factors["query_coverage"] = round(coverage, 4)
    factors["term_overlap"] = round(overlap, 4)
    factors["matched_tokens"] = float(inter)
    # How much of the *candidate* the line explains - the tiebreak view.
    # When two rows share the same evidence, the one the line covers
    # completely is the simpler, better answer.
    factors["candidate_coverage"] = round(len(c_shared) / max(1, len(c_cmp)), 4)
    if q_actions and c_actions:
        if q_actions & c_actions:
            reasons.append("action_match")
        else:
            factors["action_factor"] = _ACTION_MISMATCH_PENALTY
            reasons.append("action_conflict")

    # Declared-spec conflict: Ф75 in the bill against Ф110 in the catalogue
    # row is a different product regardless of how similar the prose is.
    # The same extracted specs carry the positive signal: when both sides
    # declare a class with a common value, the agreement is evidence worth
    # marking on the result (no score change - corroboration, not proof).
    q_specs = extract_specs(q_head)
    c_specs = extract_specs(c_head)
    if is_bulgarian(query) and not work_conflicts:
        for _k, _v in canonical_spec_classes(q_pw.specs).items():
            if _k != "level":
                q_specs.setdefault(_k, set()).update(_v)
        for _k, _v in canonical_spec_classes(c_pw.specs).items():
            if _k != "level":
                c_specs.setdefault(_k, set()).update(_v)
    conflicts = [
        cls
        for cls, q_vals in q_specs.items()
        if cls in c_specs and not _spec_values_overlap(q_vals, c_specs[cls])
    ]
    # Cross-check dim_pair (e.g. '110x90x110' on a tee/reducer) against diameter (e.g. '20' or '200')
    _pipe_fitting_objs = {"tee", "reducer", "elbow", "coupling", "pipe", "valve", "flange_adapter"}
    if (
        not conflicts
        and is_bulgarian(query)
        and not work_conflicts
        and ((q_pw and q_pw.object in _pipe_fitting_objs) or (c_pw and c_pw.object in _pipe_fitting_objs))
    ):
        q_dp_nums = {p for v in q_specs.get("dim_pair", ()) for p in str(v).split("x") if p.isdigit()}
        c_dp_nums = {p for v in c_specs.get("dim_pair", ()) for p in str(v).split("x") if p.isdigit()}
        q_diams = set(q_specs.get("diameter", ()))
        c_diams = set(c_specs.get("diameter", ()))
        if q_dp_nums and c_diams and not c_dp_nums and not _spec_values_overlap(q_dp_nums, c_diams):
            conflicts.append("diameter")
        elif c_dp_nums and q_diams and not q_dp_nums and not _spec_values_overlap(c_dp_nums, q_diams):
            conflicts.append("diameter")
    spec_conflict = bool(conflicts)
    spec_agree = not spec_conflict and any(
        cls in c_specs and _spec_values_overlap(q_vals, c_specs[cls])
        for cls, q_vals in q_specs.items()
    )

    # Evidence-driven confidence: what the two sides actually share carries
    # the score. Words the line says that no corpus row shares (стълби is
    # where the granite goes, not what it is) explain nothing either way -
    # they dilute nothing. One shared noun alone stays suspicious: "пач
    # панел" priced as надлеглови панели is a bridge, not evidence, unless
    # an action family or a declared spec corroborates it.
    shared_action = bool(q_actions & c_actions)
    if q_content:
        if inter == 0:
            base = 0.0
        else:
            evidence = sum(bool(re.search(r"[^\W\d_]", token)) and len(token) > 1 for token in q_shared)
            base = (_MATCH_BASE + _MATCH_PER_TOKEN * min(evidence, 2)
                    + _MATCH_EXTRA_TOKEN * max(0, evidence - 2)) if evidence else 0.0
            if shared_action:
                base += _ACTION_BONUS
            if spec_agree:
                base += _SPEC_BONUS
            base = min(1.0, base)
    else:
        # Degenerate line (all process words): keep the old coverage view -
        # there is no content evidence to weigh.
        base = _COVERAGE_WEIGHT * coverage + _OVERLAP_WEIGHT * overlap
    confidence = round(base * factors["unit_factor"] * factors["action_factor"], 4)

    if spec_conflict:
        factors["spec_conflict"] = 1.0
        confidence = round(confidence * _SPEC_CONFLICT_PENALTY, 4)
        reasons.append("spec_conflict")
    elif spec_agree:
        factors["spec_match"] = 1.0
        reasons.append("spec_match")

    # Candidate-side divergence: extra tokens in a catalogue row are normal
    # verbosity ("... (труд и теракол)"), but when the extras include a
    # work-type modifier the line never stated - renovation instead of new
    # work, demolition instead of installation - the row describes a
    # different job. That is a spec mismatch, the exact thing the review
    # queue exists for, so it must not read as a confident match.
    if q_set < c_set and (c_set - q_set) & _WORK_MODIFIERS:
        factors["candidate_work_modifier"] = 1.0
        confidence = round(min(confidence, HIGH_CONFIDENCE - 0.01), 4)
        reasons.append("candidate_extra_spec")

    # Content floor: a suggestion needs shared content tokens, and a
    # single-noun bridge with nothing else corroborating it stays buried.
    # A match that ran on process words alone - the washing machine offered
    # for staff training - is no evidence at all. One borrowed noun ("пач
    # панел" priced as надлеглови панели) is not either. But a single
    # content noun backed by the action family or a declared spec (полагане
    # + гранитогрес for "Полагане на гранит-стълби") is real evidence -
    # missing words explain nothing, they never subtract.
    from app.modules.cost_match.work_catalog import _SPEC_TOKEN_RE

    non_spec_q = [t for t in q_cmp if not _SPEC_TOKEN_RE.fullmatch(t) and t not in _NEUTRAL_RESIDUAL_TOKENS]
    if q_content:
        if not q_shared:
            confidence = 0.0
            reasons.append("no_content_overlap")
        elif inter == 1 and len(non_spec_q) > 1 and not shared_action and not spec_agree:
            confidence = round(min(confidence, REVIEW_CONFIDENCE - 0.01), 4)
            reasons.append("thin_content_coverage")

    if prior != 1.0:
        # A learned lesson moves the score, never creates evidence: a
        # zero-overlap pair stays zero whatever the prior says.
        confidence = round(min(1.0, confidence * prior), 4)
        factors["pattern_prior"] = prior
        reasons.append("pattern_confirmed" if prior > 1.0 else "pattern_rejected")

    if factors.get("candidate_work_modifier"):
        confidence = round(min(confidence, HIGH_CONFIDENCE - 0.01), 4)

    # Domain gate: what the row *is* beats any borrowed token. A bill line
    # classified as personnel training and a catalogue row classified as an
    # HVAC chiller live in different trades - they can share generic mass
    # nouns ("работа", "система") without ever being the same price. When
    # both sides classify confidently into disjoint domains the pairing is
    # void, whatever the lexical score reached. Unclassified sides (None)
    # never block: silence is not identity. The gate runs AFTER the learned
    # prior so a past ruling cannot resurrect a cross-domain pairing either -
    # a confirmed bridge pairs rows of one trade, and a ruling recorded
    # against an older, domain-blind scorer must not smuggle one across.
    from app.modules.cost_match.domains import domain_of, domains_conflict

    q_domain = domain_of(q_head)
    c_domain = domain_of(c_head)
    if domains_conflict(q_domain, c_domain):
        factors["domain_conflict"] = 1.0
        confidence = 0.0
        reasons.append(f"domain_conflict:{q_domain}:{c_domain}")

    if re.search(r"(?<!\w)(?:за\s*)?[1-9]\d+\s*(?:бр\.?|броя)\b", c_head, re.I) and not re.search(
        r"(?<!\w)(?:за\s*)?[1-9]\d+\s*(?:бр\.?|броя)\b", q_head, re.I
    ):
        work_conflicts.append("batch_quantity_conflict")

    if work_conflicts == ["work_operation_bundle_conflict"] and is_bulgarian(query):
        from app.modules.cost_match.hash_lane import (
            classify_action as _hl_act_wc,
            specs_conflict as _hl_sc_wc,
            spec_set as _hl_sp_wc,
            word_roots as _hl_rt_wc,
        )

        _hq_wc, _hc_wc = _hl_rt_wc(query), _hl_rt_wc(candidate_text)
        if (
            _hq_wc
            and _hc_wc
            and set(_hq_wc) == set(_hc_wc)
            and _hl_act_wc(query) == _hl_act_wc(candidate_text)
            and not _hl_sc_wc(_hl_sp_wc(query), _hl_sp_wc(candidate_text))
        ):
            work_conflicts = []

    if work_conflicts:
        factors["work_conflict"] = 1.0
        reasons.extend(work_conflicts)
        confidence = 0.0
    elif is_bulgarian(query):
        from app.modules.cost_match.work_catalog import canonical_work

        q_work, c_work = canonical_work(query), canonical_work(candidate_text)
        # Missing evidence splits two ways. Price-relevant gaps - declared
        # dimensions, exclusions, a labour-only scope, an unexplained
        # material substitution - keep the pair at review. Gaps the price
        # does not turn on - a query silent about scope, a location the
        # corpus row adds without being asked, vocabulary the canonical
        # signature already accounts for - are reported, not punished.
        blocking = [item for item in work_missing
                    if _missing_class(item, q_work, c_work) == "block"]
        if any(_missing_class(item, q_work, c_work) == "refine" for item in work_missing):
            factors["refined"] = 1.0
        # Residual vocabulary splits the same way missing evidence does.
        # Words the bill asks for and the row never carries are
        # unverifiable (block); words the row adds on top of a fully
        # answered ask are product detail the pool arbitrates (refine) -
        # the same rule _missing_class applies to specs, materials and
        # locations. A term the row declares inside its включително scope
        # is answered, not missing; and x<digit> fragments are the count-
        # separator of "5 бр.x1.35м" whose real lengths already parsed.
        c_res_pool = set(c_work.residual_terms) | set(c_work.inclusions)
        q_res_pool = set(q_work.residual_terms) | set(q_work.inclusions)
        q_unexplained = {
            qt for qt in q_work.residual_terms
            if not any(_tokens_equivalent(qt, ct) for ct in c_res_pool)
        }
        c_unexplained = {
            ct for ct in c_work.residual_terms
            if not any(_tokens_equivalent(ct, qt) for qt in q_res_pool)
        }
        q_unexplained -= _NEUTRAL_RESIDUAL_TOKENS
        c_unexplained -= _NEUTRAL_RESIDUAL_TOKENS
        q_unexplained = {
            t for t in q_unexplained
            if _deconfuse_word(t) not in _NEUTRAL_RESIDUAL_TOKENS and not _COUNT_SEP_RE.match(t)
        }
        c_unexplained = {
            t for t in c_unexplained
            if _deconfuse_word(t) not in _NEUTRAL_RESIDUAL_TOKENS and not _COUNT_SEP_RE.match(t)
        }
        q_hard_specs = set(q_specs) - {"position_vertical", "level"}
        same_work_semantically = bool(
            not blocking
            and not spec_conflict
            and factors["unit_factor"] >= 1.0
            and (
                (q_work.object and q_work.object == c_work.object and (spec_agree or not q_hard_specs))
                or (not q_work.object and (spec_agree or not q_hard_specs) and ((inter >= 2 and coverage >= 0.5) or (inter >= 1 and len(non_spec_q) <= 1)))
            )
        )
        if blocking or q_unexplained:
            # Root-hash set-agreement lane (sandbox C:\lab\oneidiottwoidiots):
            # When parent-resolved root sets agree (L == R or L <= R with head
            # root agreement, same action class, compatible unit, and zero spec
            # conflict), the shared parent root set proves work equivalence.
            from app.modules.cost_match.hash_lane import (
                classify_action as _hl_act,
                head_word_roots as _hl_head,
                spec_set as _hl_specs,
                specs_conflict as _hl_spec_conflict,
                word_roots as _hl_roots,
            )

            hl_q = _hl_roots(query)
            hl_c = _hl_roots(candidate_text)
            hl_qh = _hl_head(query)
            hl_ch = _hl_head(candidate_text)
            hl_qs = _hl_specs(query)
            hl_cs = _hl_specs(candidate_text)
            hl_set_agree = bool(
                hl_q
                and hl_c
                and not spec_conflict
                and not _hl_spec_conflict(hl_qs, hl_cs)
                and factors["unit_factor"] >= 1.0
                and _hl_act(query) == _hl_act(candidate_text)
                and bool(set(hl_qh) & set(hl_ch))
                and set(hl_q) <= set(hl_c)
                and "work_inclusions_incomplete" not in blocking
                and "work_exclusions_incomplete" not in blocking
            )
            if hl_set_agree and not factors.get("candidate_work_modifier"):
                factors["work_compatible"] = 1.0
                factors["hash_set_match"] = 1.0
                shared_hl = sorted({hl_q[h] for h in (set(hl_q) & set(hl_c))})
                reasons.append("hash_set_equal" if set(hl_q) == set(hl_c) else "hash_subset_match")
                reasons.extend(f"root:{r}" for r in shared_hl)
                confidence = 0.99 if set(hl_q) == set(hl_c) else max(confidence, 0.92)
            else:
                factors["work_incomplete"] = 1.0
                reasons.extend(work_missing)
                reasons.extend(f"unexplained:{t}" for t in sorted(q_unexplained | c_unexplained))
                reasons.append("incomplete_work_identity")
                cap = REVIEW_CONFIDENCE + (HIGH_CONFIDENCE - 0.01 - REVIEW_CONFIDENCE) * coverage
                if factors.get("spec_match") or factors.get("canonical_definition"):
                    cap = max(cap, HIGH_CONFIDENCE - 0.01)
                confidence = round(min(confidence, cap), 4)
        else:
            if c_unexplained:
                factors["refined"] = 1.0
            factors["work_neutral" if work_missing or c_unexplained else "work_compatible"] = 1.0
            reasons.extend(work_missing)
            reasons.extend(f"unexplained_extra:{t}" for t in sorted(c_unexplained))
            if same_work_semantically:
                confidence = max(confidence, HIGH_CONFIDENCE)
            confidence = min(confidence, 0.99)
        if factors["unit_factor"] < 1.0:
            confidence = min(confidence, HIGH_CONFIDENCE - 0.01)

    if coverage >= 0.99:
        reasons.insert(0, "strong_overlap")
    elif inter > 0:
        reasons.insert(0, "partial_overlap")
    else:
        reasons.insert(0, "weak_overlap")

    return MatchScore(
        confidence=confidence,
        band=_band(confidence),
        factors=factors,
        reasons=reasons,
        shared_tokens=tuple(sorted(q_shared)),
        unanswered_tokens=tuple(sorted(q_cmp - q_shared)),
    )


def _unit_order(query_unit: str | None, candidate_unit: str | None) -> int:
    """Unit-proximity rank for tie-breaking: lower is nearer the line's unit.

    0 - same priced unit ("м" vs "м."); 1 - honestly convertible ("км" ->
    "м", "100 т" -> "кг"); 2 - either side unknown (no signal either way,
    stays above a true conflict); 3 - both recognisable and no honest
    conversion exists (м² line, бр. row).
    """
    if not query_unit or not candidate_unit:
        return 2
    qn = _unit_norm(query_unit)
    cn = _unit_norm(candidate_unit)
    if qn is None or cn is None:
        return 2
    if qn[0] == cn[0]:
        return 0
    return 1 if unit_rate_factor(candidate_unit, query_unit) is not None else 3


def explain(score: MatchScore, locale: str = DEFAULT_LOCALE) -> str:
    """Render a match's reason codes as a localized, human-readable sentence.

    Reason codes may carry a ``:``-separated payload (``domain_conflict:
    services:hvac``): the base code selects the sentence template and the
    payload fills it, so the explanation says *which* two trades the gate
    separated, not just that it did. Domain names are translated through
    ``match.domain.*`` keys.
    """
    parts: list[str] = []
    for code in score.reasons:
        base, _, payload = code.partition(":")
        if base == "domain_conflict" and payload:
            q_domain, _, c_domain = payload.partition(":")
            parts.append(
                translate(
                    "match.reason.domain_conflict",
                    locale=locale,
                    query_domain=translate(f"match.domain.{q_domain}", locale=locale),
                    candidate_domain=translate(f"match.domain.{c_domain}", locale=locale),
                )
            )
            continue
        parts.append(translate(f"match.reason.{base}", locale=locale))
    return " ".join(parts)


def no_match_hint(reason: str, locale: str = DEFAULT_LOCALE) -> str:
    """Return a short, plain-language hint for a non-result.

    ``reason`` is one of ``"empty_query"``, ``"no_candidates"`` or
    ``"no_good_match"``.
    """
    return translate(f"match.hint.{reason}", locale=locale)


def _claim_fingerprint(cand: Candidate) -> tuple[str, str, str, str]:
    """Claim identity for dedupe-adjacency: text + unit + rate + currency.

    Two candidates describing the same thing at the same price in the same
    unit are one claim restated under different codes - the drawer shows
    them side by side so an operator can spot and delete dupes. The folded
    ``display_text`` is used when present so context-expanded fragments
    still fingerprint on the row's own wording.
    """
    payload = cand.payload or {}
    text = str(payload.get("display_text") or cand.text or "")
    return (
        " ".join(text.split()).lower(),
        cand.unit or "",
        str(payload.get("unit_rate") or ""),
        str(payload.get("currency") or "").strip().upper(),
    )


def _cluster_identical(
    ordered: list[tuple[int, tuple[Candidate, MatchScore]]],
) -> list[tuple[int, tuple[Candidate, MatchScore]]]:
    """Pull byte-identical claims adjacent; a group keeps its best rank."""
    groups: dict[tuple, list[tuple[int, tuple[Candidate, MatchScore]]]] = {}
    order: list[tuple] = []
    for pair in ordered:
        key = _claim_fingerprint(pair[1][0])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(pair)
    return [pair for key in order for pair in groups[key]]


def best_match(
    query: str | None,
    candidates: Iterable[Candidate] | Sequence[Candidate],
    *,
    query_unit: str | None = None,
    locale: str = DEFAULT_LOCALE,
    top_n: int = 3,
) -> MatchResult:
    """Find the best cost-database candidate for ``query``, with guards.

    Handles the awkward cases explicitly so callers never have to: an empty
    or whitespace-only query and an empty candidate set both return a result
    with ``candidate=None`` and a plain-language ``hint``. Ties on the top
    score are resolved by input order and flagged via ``tie=True``. When the
    best score is below :data:`REVIEW_CONFIDENCE` the candidate is still
    offered as ``candidate`` for context but ``is_confident`` is ``False`` and
    a hint suggests what to try next.
    """
    normalized_query = (query or "").strip()
    if not normalized_query or not canonical_tokens(normalized_query):
        return MatchResult(
            query=normalized_query,
            candidate=None,
            score=None,
            is_confident=False,
            tie=False,
            hint=no_match_hint("empty_query", locale=locale),
        )

    scored: list[tuple[Candidate, MatchScore]] = []
    score_by_text_key: dict[tuple[str, str | None, float], MatchScore] = {}
    pending: list[tuple[Candidate, MatchScore | None]] = []
    todo_pos: list[int] = []
    todo_key: list[tuple[str, str | None, float]] = []
    for cand in candidates:
        # A reviewer already ruled a word-bridge on this quotation wrong:
        # the refusal excludes the quotation outright, it does not score low.
        if (cand.payload or {}).get('human_semantic_rejection'):
            continue
        prior = 1.0
        if cand.payload:
            try:
                prior = float(cand.payload.get("pattern_prior") or 1.0)
            except (TypeError, ValueError):
                prior = 1.0
        t_key = (cand.text or "", cand.unit, prior)
        cached_sc = score_by_text_key.get(t_key)
        if cached_sc is not None:
            score: MatchScore | None = dataclasses.replace(
                cached_sc,
                factors=dict(cached_sc.factors),
                reasons=list(cached_sc.reasons),
            )
            pending.append((cand, score))
        else:
            todo_pos.append(len(pending))
            todo_key.append(t_key)
            pending.append((cand, None))
    if todo_key:
        scores = [
            score_match(
                normalized_query,
                k[0],
                query_unit=query_unit,
                candidate_unit=k[1],
                prior=k[2],
            )
            for k in todo_key
        ]
        for pos, k, sc in zip(todo_pos, todo_key, scores):
            score_by_text_key[k] = sc
            pending[pos] = (pending[pos][0], sc)
    for cand, score in pending:
        if score is not None:
            scored.append((cand, score))

    if not scored:
        return MatchResult(
            query=normalized_query,
            candidate=None,
            score=None,
            is_confident=False,
            tie=False,
            hint=no_match_hint("no_candidates", locale=locale),
        )

    # Composite-scope contract: a "доставка и монтаж" line prices the
    # delivered item AND the work on it, so a row that prices only one
    # half is a different price kind - "монтаж на тръби" never carries
    # the pipe's price, a bare goods card never carries the install.
    # The same signature equality the median pool already requires now
    # gates the winner and alternates; excluded rows stay in scored_all
    # flagged scope_incomplete, evidence rather than a suggestion.
    q_head_pre = _head_text(normalized_query)
    q_sig_pre = _scope_signature(q_head_pre)
    if _composite_scope(q_sig_pre):
        has_confident_full_scope = any(
            sc.confidence >= REVIEW_CONFIDENCE
            and _scope_signature(_head_text(cand.text)) == q_sig_pre
            for cand, sc in scored
        )
        if has_confident_full_scope:
            for cand, sc in scored:
                c_sig_pre = _scope_signature(_head_text(cand.text))
                if c_sig_pre != q_sig_pre and (
                    bool(c_sig_pre)
                    or str((cand.payload or {}).get("source") or "") != "won_or_filed_tender"
                ):
                    sc.factors["scope_incomplete"] = 1.0
                    sc.reasons.append("scope_incomplete")
        n_eligible = sum(
            1
            for _, sc in scored
            if not sc.factors.get("scope_incomplete") and sc.confidence >= REVIEW_CONFIDENCE
        )
        if n_eligible == 0:
            for _, sc in scored:
                sc.factors.pop("scope_incomplete", None)
                if "scope_incomplete" in sc.reasons:
                    sc.reasons.remove("scope_incomplete")
            n_eligible = len(scored)

    # Stable sort: a verbatim twin is evidence, not a score to estimate -
    # it leads the ordering unconditionally. After exact rows, highest
    # confidence wins; the learned prior breaks the tie BEFORE coverage
    # does - confidence is capped at 1.0, so two boosted rows and an
    # untouched one all read 1.0, and only the prior knows which of them
    # a person has actually adopted for this class of line. Unruled rows
    # then fall back to coverage, shared-token count, and input order.
    ordered = sorted(
        enumerate(scored),
        key=lambda pair: (
            # Scope-incomplete rows can never answer a composite line -
            # they rank under every eligible row regardless of evidence.
            -int(not pair[1][1].factors.get("scope_incomplete", 0.0)),
            -pair[1][1].factors.get("exact", 0.0),
            -pair[1][1].confidence,
            # A unit-convertible candidate must rank ahead of an equal-score
            # row whose unit cannot convert to the position's unit.
            -int(unit_rate_factor(pair[1][0].unit, query_unit) is not None)
            if query_unit
            else 0,
            # An operator ruling is declared price authority: at equal
            # confidence it outranks reference evidence. A reference row
            # still wins whenever its evidence is strictly stronger.
            -int(str((pair[1][0].payload or {}).get("source") or "")
                 in _OPERATOR_PRICE_SOURCES),
            -pair[1][1].factors.get("pattern_prior", 1.0),
            # Brickwork is bought per м²: between otherwise equal rows the
            # area-priced one is the honest evidence for a brick line.
            -pair[1][1].factors.get("masonry_area", 0.0),
            # Equal lexical evidence picks the row that carries the line's
            # own measurement convention: the per-метър answer prices a
            # per-метър line before the per-КИЛОМЕТЪР one, so an identical
            # description priced in a 1000x-larger unit can no longer win
            # the write-back on input-order luck (the km-rate blowup).
            _unit_order(query_unit, pair[1][0].unit),
            # Declared-spec / canonical-work agreement is verified identity:
            # two rows parked at the same capped confidence are NOT equal
            # evidence - the one that answered the line's declared spec
            # class outranks a silent sibling (input order must never
            # pick the winner between them).
            -pair[1][1].factors.get("spec_match", 0.0),
            -pair[1][1].factors.get("canonical_definition", 0.0),
            -pair[1][1].factors.get("candidate_coverage", 0.0),
            -pair[1][1].factors.get("matched_tokens", 0.0),
            pair[0],
        ),
    )
    # Byte-identical claims (same text/unit/rate/currency under several
    # codes) ride adjacently so the reviewer sees a restated price as one
    # cluster and can delete dupes - each cluster holds its best rank.
    ordered = _cluster_identical(ordered)
    top_index, (best_cand, best_score) = ordered[0]
    # A tie only exists where a person would see one: two contenders at a
    # confidence the matcher presents as a suggestion. Below the review
    # floor every candidate is a non-answer, and an equal 0.0/0.29 split is
    # noise - on quantized scores nearly every line would "tie".
    tie = (
        len(ordered) > 1
        and not ordered[1][1][1].factors.get("scope_incomplete")
        and ordered[1][1][1].confidence == best_score.confidence
        and best_score.confidence >= REVIEW_CONFIDENCE
    )

    # Alternates are suggestions too - a scope-incomplete row is evidence
    # in scored_all, never a pick offered to the reviewer.
    alternatives = [
        (cand, score)
        for _, (cand, score) in ordered
        if not score.factors.get("scope_incomplete")
    ][:top_n]
    is_confident = best_score.confidence >= HIGH_CONFIDENCE
    hint = None
    if best_score.confidence < REVIEW_CONFIDENCE:
        hint = no_match_hint("no_good_match", locale=locale)

    # Median pool: only when the line declares a composite "доставка и
    # монтаж" scope. Every qualifying candidate is the same product at the
    # same scope - same scope signature, compatible unit, no declared-spec
    # conflict, scored above the review floor - so the median of their
    # rates (converted into the query unit) is the robust fair price and
    # single-source outliers cannot pull the answer.
    median_rate = None
    median_candidate = None
    pool_size = 0
    pool_min = pool_max = None
    pool_diverged = False
    pool_refs: frozenset[str] = frozenset()
    q_head = _head_text(normalized_query)
    q_sig = _scope_signature(q_head)
    # A verbatim twin IS the price - the pool exists for composite lines
    # with no single authoritative row, so it must never crowd out exact
    # evidence and pin a foreign median onto a word-for-word match.
    if _composite_scope(q_sig) and not best_score.factors.get("exact"):
        q_cmp = set(canonical_tokens(q_head)) - _PROCESS_CONCEPTS - _GENERIC_TERMS
        # A median across mixed denominations is not a price: pool members
        # must share the winner's currency. BGN corpus rows arrive already
        # re-stated in EUR at the statutory peg, so this guard only excludes
        # genuinely foreign denominations.
        pool_currency = str(
            (best_cand.payload or {}).get("currency") or ""
        ).strip().upper()
        pool: list[tuple[Candidate, Decimal]] = []
        for cand, sc in scored:
            if sc.confidence < _POOL_CONFIDENCE:
                continue
            if sc.factors.get("spec_conflict"):
                continue
            if sc.factors.get("work_conflict") or sc.factors.get("work_incomplete"):
                continue
            if pool_currency and str(
                (cand.payload or {}).get("currency") or ""
            ).strip().upper() != pool_currency:
                continue
            if _scope_signature(_head_text(cand.text)) != q_sig:
                continue
            if units_compatible(query_unit, cand.unit) is not True and (
                _masonry_unit_compat(
                    query_unit, cand.unit, q_head, _head_text(cand.text)
                )
                is not True
            ):
                continue
            # Pool membership is an identity claim, not a weak lead: the
            # candidate must share at least one content token that is not a
            # bare numeral - "доставка и монтаж на X бр." alone admits every
            # supply-and-install row in the corpus.
            c_cmp = set(canonical_tokens(_head_text(cand.text))) - _PROCESS_CONCEPTS - _GENERIC_TERMS
            if not q_cmp or not c_cmp:
                continue
            q_shared, _ = _shared_tokens(q_cmp, c_cmp)
            shared_content = [t for t in q_shared if not _NUMERIC_TOKEN_RE.fullmatch(t)]
            # A pool row is a price observation for THE SAME product: a line
            # that names two or more content concepts needs at least two of
            # them confirmed by the candidate. Otherwise the pool blends
            # variants that merely share one noun ("летящи" fitness doors
            # with "самозатварящи се" doors at double the rate) and the
            # median stops being anyone's price.
            min_shared = 1 if len(q_cmp) <= 1 else 2
            if len(shared_content) < min_shared:
                continue
            factor = unit_rate_factor(cand.unit, query_unit)
            if factor is None and _masonry_unit_compat(
                query_unit, cand.unit, q_head, _head_text(cand.text)
            ) is True:
                # An м² rate is pooled as-is for a м³ brick line - there is
                # no geometric factor without a thickness, so the member's
                # own per-м² figure is the evidence.
                factor = Decimal(1)
            rate = suggestion_rate(cand)
            if factor is None or rate is None or rate <= 0:
                continue
            pool.append((cand, rate * factor))
        # "Same product" means the same declared specs: members diverging
        # on any spec class are different products wearing one description
        # (a 2.5 cm board and a 2x10 cm board), and a median across them is
        # a figure nobody ever quoted. Signature equality is the honest
        # version of the residual-noise check this used to piggyback on.
        from app.modules.cost_match.work_catalog import canonical_work as _pool_sig
        if len({frozenset((k, tuple(v)) for k, v in _pool_sig(cand.text).specs.items())
                for cand, _rate in pool}) > 1:
            pool = []
        pool_refs = frozenset(cand.ref for cand, _ in pool)
        if pool:
            rates = sorted(rate for _, rate in pool)[:10]
            pool_size = len(rates)
            pool_min, pool_max = rates[0], rates[-1]
            core_rates = rates[1:-1] if len(rates) >= 5 else rates
            median_rate = sum(core_rates) / Decimal(len(core_rates))
            median_candidate = min(
                pool, key=lambda pair: abs(pair[1] - median_rate)
            )[0]

    from app.modules.cost_match.bulgarian import compare_work, is_bulgarian

    if is_bulgarian(normalized_query):
        from app.modules.cost_match.work_catalog import canonical_work, work_metadata

        median_rate = median_candidate = None
        work = work_metadata(best_cand.text)
        spec_silence_impeached = False
        # Refinement needs the pool to be unambiguous: the bill line says
        # "замазка", the winner says "циментова замазка". If a rival
        # material - or a rival value of any refined dimension - sits in
        # the same pool, the pick was luck.
        if best_score.factors.get("refined"):
            q_w = canonical_work(normalized_query)
            best_w = canonical_work(best_cand.text)
            _, missing = compare_work(normalized_query, best_cand.text)
            refined_dims = [item for item in missing
                            if _missing_class(item, q_w, best_w) == "refine"]

            best_operator = str((best_cand.payload or {}).get("source") or "") \
                in _OPERATOR_PRICE_SOURCES
            diverged = False
            for cand, sc in scored:
                if cand is best_cand:
                    continue
                if (str((cand.payload or {}).get("source") or "")
                        in _OPERATOR_PRICE_SOURCES) != best_operator:
                    continue
                cw = canonical_work(cand.text)
                if cw.object != q_w.object:
                    continue
                for item in refined_dims:
                    best_v, q_v = _refine_dim_value(item, best_w), _refine_dim_value(item, q_w)
                    other = _refine_dim_value(item, cw)
                    if best_v - q_v:
                        if (
                            sc.confidence < HIGH_CONFIDENCE
                            or sc.factors.get("spec_conflict")
                            or sc.factors.get("work_conflict")
                        ):
                            continue
                        # Candidate-extra refinement ("циментова" замазка):
                        # a rival declaring a DIFFERENT value means luck.
                        if other and other != best_v:
                            diverged = True
                    elif q_v - best_v:
                        # Query-extra silence ("ф160" the winner never
                        # mentions): a rival declaring ANY value of the
                        # dimension shows the family carries it - the
                        # silence is a different product, not convention.
                        if other - best_v:
                            diverged = True
                            if item.startswith("work_spec_incomplete:"):
                                spec_silence_impeached = True
                    if diverged:
                        break
                if diverged:
                    break
            if diverged:
                demoted = dataclasses.replace(
                    best_score,
                    confidence=min(best_score.confidence,
                                   HIGH_CONFIDENCE - 0.01))
                demoted.factors["pool_divergence"] = 1.0
                demoted.reasons.append("pool_divergence")
                best_score = demoted
                is_confident = False
        equivalent_prices: list[tuple[Candidate, Decimal]] = []
        if work['work']['definition_id'] or work['work']['residual_terms']:
            for cand, sc in scored:
                if (
                    sc.factors.get('work_conflict')
                    or sc.factors.get('work_incomplete')
                    or sc.factors.get('spec_conflict')
                    or sc.confidence < HIGH_CONFIDENCE
                ):
                    continue
                rate = suggestion_rate(cand)
                factor = unit_rate_factor(cand.unit, query_unit)
                currency = str((cand.payload or {}).get('currency') or '').upper()
                if rate is None or not rate.is_finite() or rate <= 0 or factor is None:
                    continue
                if currency not in {'EUR', 'BGN'}:
                    continue
                cand_meta = (cand.payload or {}).get('canonical_work')
                if not isinstance(cand_meta, dict) or 'fingerprint' not in cand_meta or 'work' not in cand_meta:
                    cand_meta = work_metadata(cand.text)
                hl_pooled = bool(sc.factors.get('hash_set_match')) or bool(sc.factors.get('exact'))
                if not hl_pooled:
                    if cand_meta['fingerprint'] != work['fingerprint']:
                        continue
                    if not work['work']['definition_id'] and (
                        frozenset(cand_meta['work']['residual_terms'])
                        != frozenset(work['work']['residual_terms'])
                    ):
                        continue
                if currency == 'BGN':
                    rate = rate / Decimal('1.95583')
                equivalent_prices.append((cand, rate * factor))
        # Echo-only dedupe: same restated text AND same rate = one observation
        # restated; same work at a DIFFERENT rate is a rival market bid and
        # MUST survive into the median / dice pool.
        dedup_equiv: list[tuple[Candidate, Decimal]] = []
        seen_text_rate: set[tuple[str, float]] = set()
        for c_eq, r_eq in equivalent_prices:
            trk = (normalize_text(c_eq.text), round(float(r_eq), 2))
            if trk in seen_text_rate:
                continue
            seen_text_rate.add(trk)
            dedup_equiv.append((c_eq, r_eq))
        total_equiv_obs = len(dedup_equiv)
        equivalent_prices = dedup_equiv
        contest = equivalent_prices
        if len(contest) > 1 or total_equiv_obs > 1:
            rates = [rate for _, rate in contest]
            sorted_rates = sorted(rates)[:10]
            pool_size, pool_min, pool_max = len(sorted_rates), sorted_rates[0], sorted_rates[-1]
            pool_refs = frozenset(cand.ref for cand, _ in contest)
            # A rival bid inside the same-notation cohort is disagreement,
            # not noise: one coherent pair does not rescue a 3x spread -
            # "30/35 coherent, 95 ignored" still hides a price conflict
            # from the reviewer. The divergence demotion fires on the
            # spread itself, verbatim twins included.
            if pool_min > 0 and (pool_max / pool_min) > Decimal("3"):
                pool_diverged = True
                median_rate = None
                median_candidate = None
                demoted = dataclasses.replace(
                    best_score,
                    confidence=min(best_score.confidence, HIGH_CONFIDENCE - 0.01),
                    reasons=list(best_score.reasons) + ["corpus_price_disagreement"],
                )
                demoted.factors["canonical_price_disagreement"] = 1.0
                best_score = demoted
                is_confident = False
            else:
                import hashlib as _hl_dice_m
                codes_k = f"{normalized_query}|" + "|".join(
                    sorted(str((c.payload or {}).get("code") or c.ref) for c, _ in contest)
                )
                core_rates = sorted_rates[1:-1] if len(sorted_rates) >= 5 else sorted_rates
                n_cr = len(core_rates)
                if n_cr % 2 == 1:
                    median_rate = core_rates[n_cr // 2]
                else:
                    idx_d = int(_hl_dice_m.sha256(codes_k.encode("utf-8")).hexdigest(), 16) % 2
                    median_rate = core_rates[(n_cr // 2) - 1 + idx_d]
                median_candidate = min(
                    contest, key=lambda pair: abs(pair[1] - median_rate)
                )[0]
                if "pool_divergence" in best_score.reasons and not spec_silence_impeached:
                    best_score.factors.pop("pool_divergence", None)
                    best_score = dataclasses.replace(
                        best_score,
                        confidence=max(best_score.confidence, 0.99),
                        reasons=[r for r in best_score.reasons if r != "pool_divergence"],
                    )
                if best_score.confidence >= HIGH_CONFIDENCE and not spec_silence_impeached:
                    is_confident = True

    return MatchResult(
        query=normalized_query,
        candidate=best_cand,
        score=best_score,
        is_confident=is_confident,
        tie=tie,
        hint=hint,
        alternatives=alternatives,
        median_rate=median_rate,
        median_candidate=median_candidate,
        pool_size=pool_size,
        pool_min=pool_min,
        pool_max=pool_max,
        pool_diverged=pool_diverged,
        scored_all=[(cand, sc) for _, (cand, sc) in ordered],
        pool_refs=pool_refs,
    )


def suggestion_rate(candidate: Candidate) -> Decimal | None:
    """Extract the candidate's unit rate as an exact Decimal, if present.

    Reads ``payload["unit_rate"]`` without float coercion so currency values
    stay Decimal-exact. Strings are parsed through Decimal; anything missing
    or unparseable yields ``None`` rather than a lossy fallback.
    """
    if not candidate.payload:
        return None
    raw = candidate.payload.get("unit_rate")
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, str):
        try:
            return Decimal(raw)
        except (ValueError, ArithmeticError):
            return None
    return None


__all__ = [
    "HIGH_CONFIDENCE",
    "REVIEW_CONFIDENCE",
    "Candidate",
    "MatchResult",
    "MatchScore",
    "best_match",
    "canonical_tokens",
    "explain",
    "fold_accents",
    "no_match_hint",
    "normalize_text",
    "normalize_unit",
    "score_match",
    "suggestion_rate",
    "units_compatible",
]
