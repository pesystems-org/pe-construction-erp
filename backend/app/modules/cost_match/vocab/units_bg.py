"""Unit vocabulary - dimension and magnitude tables plus the folds.

Physical-dimension data for every unit spelling the corpus carries
(Latin/Cyrillic twins fold to one key). Moved out of ``matcher.py`` into the
vocabulary data layer: a unit's dimension is enumerated knowledge, not match
logic. ``matcher.py`` re-exports these names until the old pipeline retires.
"""

from __future__ import annotations

import re
import sys
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

from app.modules.cost_match.textnorm import fold_accents

# The script fold lives in the repo-level sanitizer the corpus lanes use;
# same shim as boq/text_lint.py so unit strings get identical cleaning.
_REPO_SCRIPTS = Path(__file__).resolve().parents[6] / "scripts"
if _REPO_SCRIPTS.is_dir() and str(_REPO_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_REPO_SCRIPTS))
try:
    from fix_latin_cyrillic import clean_latin_cyrillic
except Exception:  # pragma: no cover - sanitizer file absent
    clean_latin_cyrillic = None  # type: ignore[assignment]

# ── Unit normalisation (metric + imperial) ──────────────────────────────────

# Normalised unit surface form -> physical dimension. Anything not listed is
# treated as unknown, which is neutral for scoring (never a false penalty).
_UNIT_DIMENSION: dict[str, str] = {
    # length
    "mm": "length",
    "cm": "length",
    "dm": "length",
    "m": "length",
    "km": "length",
    "lm": "length",
    "lfm": "length",
    "rm": "length",
    "in": "length",
    "inch": "length",
    "ft": "length",
    "foot": "length",
    "feet": "length",
    "yd": "length",
    "yard": "length",
    "mi": "length",
    "mile": "length",
    "мм": "length",
    "см": "length",
    "м": "length",
    "км": "length",
    "дм": "length",
    "мл": "length",
    "пм": "length",
    "линм": "length",
    "погм": "length",
    # л.м / лм - линеен метър. Without this key the folded "лм" misses the
    # table and the first-word fallback reads "л" as литър (volume), which
    # then "converts" лм->м3 at x1000 - a linear-metre recipe priced as a
    # cubic-metre one.
    "лм": "length",
    "мд": "length",
    # Bulgarian bills write the linear metre as м1 / м.1 - the
    # superscript-1 convention mirroring м²/м³, never "metre number one".
    "м1": "length",
    "m1": "length",
    # area
    "m2": "area",
    "sqm": "area",
    "qm": "area",
    "quadratmeter": "area",
    "ha": "area",
    "are": "area",
    "sf": "area",
    "sqft": "area",
    "ft2": "area",
    "yd2": "area",
    "sqyd": "area",
    "м2": "area",
    "квм": "area",
    "дм2": "area",
    "ха": "area",
    "дка": "area",
    # volume
    "m3": "volume",
    "cbm": "volume",
    "kubikmeter": "volume",
    "cum": "volume",
    "cf": "volume",
    "cuft": "volume",
    "ft3": "volume",
    "yd3": "volume",
    "cuyd": "volume",
    "м3": "volume",
    "мз": "volume",
    "кубм": "volume",
    "дм3": "volume",
    "l": "volume",
    "л": "volume",
    "liter": "volume",
    "litre": "volume",
    "gal": "volume",
    "gallon": "volume",
    # mass
    "kg": "mass",
    "g": "mass",
    "mg": "mass",
    "t": "mass",
    "to": "mass",
    "ton": "mass",
    "tonne": "mass",
    "lb": "mass",
    "lbs": "mass",
    "pound": "mass",
    "oz": "mass",
    "cwt": "mass",
    "т": "mass",
    "тн": "mass",
    "тон": "mass",
    "тона": "mass",
    "тонове": "mass",
    "кг": "mass",
    # count
    "pcs": "count",
    "pc": "count",
    "pce": "count",
    "piece": "count",
    "stk": "count",
    "stuck": "count",
    "st": "count",
    "ea": "count",
    "each": "count",
    "nr": "count",
    "no": "count",
    "un": "count",
    "u": "count",
    "pz": "count",
    "stuk": "count",
    "шт": "count",
    "бр": "count",
    "брой": "count",
    "компл": "count",
    "комплект": "count",
    "комплектен": "count",
    "полукомплект": "count",
    "броя": "count",
    "кт": "count",
    "ккт": "count",
    "кта": "count",
    "кти": "count",
    "чифт": "count",
    "излаз": "count",
    "тотал": "count",
    "пара": "count",
    # Bulgarian per-occurrence units from the catalogues: a row priced per
    # възел/станция/шкаф prices one occurrence, which is exactly what a
    # bill line measured in бр counts. Only count-dimension bill units can
    # ever take these rates - they never reach a per-м² line.
    "единица": "count",
    "ед": "count",
    "едмярка": "count",
    "възел": "count",
    "система": "count",
    "инсталация": "count",
    "устройство": "count",
    "стойка": "count",
    "опора": "count",
    "станция": "count",
    "камера": "count",
    "шкаф": "count",
    "асансьор": "count",
    "секция": "count",
    "кабина": "count",
    "блок": "count",
    "кутия": "count",
    "точка": "count",
    "място": "count",
    "елемент": "count",
    "комплекс": "count",
    "свързване": "count",
    "връзка": "count",
    "преход": "count",
    "проверка": "count",
    "измерване": "count",
    "снимка": "count",
    "рез": "count",
    "резка": "count",
    "лента": "count",
    "пръстен": "count",
    "канал": "count",
    "кабел": "count",
    "група": "count",
    "помещение": "count",
    "стая": "count",
    "етаж": "count",
    "стълб": "count",
    "част": "count",
    "ролка": "count",
    "калъф": "count",
    "бобина": "count",
    "пале": "count",
    "дупка": "count",
    "отвор": "count",
    "прът": "count",
    "ред": "count",
    "линия": "count",
    "завой": "count",
    "шахта": "count",
    "дърво": "count",
    "разклонение": "count",
    "кръстовище": "count",
    "настройка": "count",
    "имот": "count",
    "размах": "count",
    "наклон": "count",
    "мрежа": "count",
    "статив": "count",
    "конструкция": "count",
    "тракт": "count",
    "спирка": "count",
    "антена": "count",
    "носител": "count",
    "край": "count",
    "шаси": "count",
    "метър": "length",
    "метра": "length",
    "кубометър": "volume",
    # plural forms of the per-occurrence nouns - "100 дупки", "10 връзки"
    "възела": "count",
    "възли": "count",
    "системи": "count",
    "инсталации": "count",
    "устройства": "count",
    "стойки": "count",
    "опори": "count",
    "станции": "count",
    "камери": "count",
    "шкафове": "count",
    "асансьори": "count",
    "секции": "count",
    "кабини": "count",
    "блокове": "count",
    "кутии": "count",
    "точки": "count",
    "места": "count",
    "елементи": "count",
    "комплекси": "count",
    "свързвания": "count",
    "връзки": "count",
    "преходи": "count",
    "проверки": "count",
    "измервания": "count",
    "снимки": "count",
    "резове": "count",
    "резки": "count",
    "ленти": "count",
    "пръстени": "count",
    "канали": "count",
    "кабели": "count",
    "групи": "count",
    "помещения": "count",
    "стаи": "count",
    "етажи": "count",
    "стълбове": "count",
    "части": "count",
    "ролки": "count",
    "калъфи": "count",
    "бобини": "count",
    "палета": "count",
    "дупки": "count",
    "отвори": "count",
    "пръта": "count",
    "пръти": "count",
    "редове": "count",
    "линии": "count",
    "завои": "count",
    "шахти": "count",
    "дървета": "count",
    "разклонения": "count",
    "кръстовища": "count",
    "настройки": "count",
    "имоти": "count",
    "размахове": "count",
    "наклони": "count",
    "мрежи": "count",
    "стативи": "count",
    "конструкции": "count",
    "трактове": "count",
    "спирки": "count",
    "антени": "count",
    "носители": "count",
    "краища": "count",
    "края": "count",
    "чифтове": "count",
    "пари": "count",
    "двойка": "count",
    "двойки": "count",
    # time / labour - two dimensions on purpose: a човеко-час line prices
    # labour rates ONLY and a machine-hour row (автокран, машиносмяна) must
    # never carry it. "чч" is the folded key shared by ч.ч./ч.ч/ч/ч/чч.
    # Bare hour spellings sit on the labour side on corpus evidence: every
    # existing HOUR/hour row is a worker rate (РАБОТНИК / труд); machinery
    # rows always self-declare машиночас/машиносмяна.
    "h": "labor_time",
    "hr": "labor_time",
    "hour": "labor_time",
    "hours": "labor_time",
    "std": "labor_time",
    "stunde": "labor_time",
    "ч": "labor_time",
    "час": "labor_time",
    "часа": "labor_time",
    "часове": "labor_time",
    "чч": "labor_time",
    "човч": "labor_time",
    "челч": "labor_time",
    "човекочас": "labor_time",
    "човекочаса": "labor_time",
    "човекочасове": "labor_time",
    "човекоден": "labor_time",
    "човекодена": "labor_time",
    "рд": "labor_time",
    "работенден": "labor_time",
    "работнидни": "labor_time",
    "труд": "labor_time",
    "manhour": "labor_time",
    "manhours": "labor_time",
    "manday": "labor_time",
    # machine time: shift-length is deliberately NOT pinned (like "day"): a
    # смяна is a time-dimension unit, but no honest hour-rate conversion is
    # written without a stated shift length.
    "машиночас": "time",
    "машиночаса": "time",
    "смяна": "time",
    "машиносмяна": "time",
    "машиносмяната": "time",
    "мсм": "time",
    "day": "time",
    "tag": "time",
    "jour": "time",
    "ден": "time",
    "дни": "time",
    "денонощие": "time",
    "време": "time",
    # lump sum
    "ls": "sum",
    "lumpsum": "sum",
    "lsum": "sum",
    "psch": "sum",
    "pauschal": "sum",
    "forfait": "sum",
    "global": "sum",
    "строеж": "sum",
    "обект": "sum",
    # Bulgarian spellings of the lump-sum unit - a price for the whole
    # package, not per item: must sit in the "sum" cell or it neutralizes
    # and pools with per-item rates.
    "глобсума": "sum",
    "глсума": "sum",
    "глобална": "sum",
    "глобалнасума": "sum",
    "глобално": "sum",
    "паушал": "sum",
    "паушална": "sum",
    "паушално": "sum",
}


_BULK_UNIT_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*([^\d\s].*)$")

# Magnitude of one priced unit inside its dimension, expressed in the
# dimension's base unit (m, m2, m3, kg, piece, hour). Entries not listed here
# are still dimension-comparable through ``_UNIT_DIMENSION`` but carry no
# honest rate conversion - "day" of labour is not pinned to 8 hours, and a
# lump sum has no per-unit size at all.
_UNIT_MAGNITUDE: dict[str, Decimal] = {
    # length, base metre
    "mm": Decimal("0.001"), "мм": Decimal("0.001"),
    "cm": Decimal("0.01"), "см": Decimal("0.01"),
    "dm": Decimal("0.1"),
    "m": Decimal(1), "lm": Decimal(1), "lfm": Decimal(1), "rm": Decimal(1),
    "м": Decimal(1), "мл": Decimal(1), "пм": Decimal(1), "линм": Decimal(1),
    "погм": Decimal(1), "лм": Decimal(1), "мд": Decimal(1), "дм": Decimal("0.1"), "м1": Decimal(1),
    "m1": Decimal(1),
    "метър": Decimal(1), "метра": Decimal(1),
    "km": Decimal("1000"), "км": Decimal("1000"),
    "in": Decimal("0.0254"), "inch": Decimal("0.0254"),
    "ft": Decimal("0.3048"), "foot": Decimal("0.3048"), "feet": Decimal("0.3048"),
    "yd": Decimal("0.9144"), "yard": Decimal("0.9144"),
    "mi": Decimal("1609.344"), "mile": Decimal("1609.344"),
    # area, base m2
    "m2": Decimal(1), "sqm": Decimal(1), "qm": Decimal(1),
    "quadratmeter": Decimal(1), "м2": Decimal(1), "квм": Decimal(1),
    "are": Decimal("100"), "дка": Decimal("1000"), "дм2": Decimal("0.01"),
    "ha": Decimal("10000"), "ха": Decimal("10000"),
    "sf": Decimal("0.09290304"), "sqft": Decimal("0.09290304"),
    "ft2": Decimal("0.09290304"), "yd2": Decimal("0.83612736"), "sqyd": Decimal("0.83612736"),
    # volume, base m3
    "m3": Decimal(1), "cbm": Decimal(1), "kubikmeter": Decimal(1), "cum": Decimal(1),
    "м3": Decimal(1), "мз": Decimal(1), "кубм": Decimal(1), "дм3": Decimal("0.001"),
    "кубометър": Decimal(1),
    "l": Decimal("0.001"), "л": Decimal("0.001"), "liter": Decimal("0.001"), "litre": Decimal("0.001"),
    "gal": Decimal("0.003785411784"), "gallon": Decimal("0.003785411784"),
    "cf": Decimal("0.028316846592"), "cuft": Decimal("0.028316846592"), "ft3": Decimal("0.028316846592"),
    "yd3": Decimal("0.764554857984"), "cuyd": Decimal("0.764554857984"),
    # mass, base kg
    "mg": Decimal("0.000001"),
    "g": Decimal("0.001"),
    "kg": Decimal(1), "кг": Decimal(1),
    "t": Decimal("1000"), "to": Decimal("1000"), "ton": Decimal("1000"),
    "tonne": Decimal("1000"), "т": Decimal("1000"), "тн": Decimal("1000"),
    "тон": Decimal("1000"), "тона": Decimal("1000"), "тонове": Decimal("1000"),
    "lb": Decimal("0.45359237"), "lbs": Decimal("0.45359237"), "pound": Decimal("0.45359237"),
    "oz": Decimal("0.028349523125"),
    "cwt": Decimal("45.359237"),
    # count, base piece
    "pcs": Decimal(1), "pc": Decimal(1), "pce": Decimal(1), "piece": Decimal(1),
    "stk": Decimal(1), "stuck": Decimal(1), "st": Decimal(1), "ea": Decimal(1),
    "each": Decimal(1), "nr": Decimal(1), "no": Decimal(1), "un": Decimal(1),
    "u": Decimal(1), "pz": Decimal(1), "stuk": Decimal(1),
    "шт": Decimal(1), "бр": Decimal(1), "брой": Decimal(1), "компл": Decimal(1),
    "комплект": Decimal(1), "броя": Decimal(1),
    # Every Bulgarian per-occurrence noun maps 1:1 onto the piece - the
    # priced unit IS one възел/станция/чифт, same as one бр.
    "комплектен": Decimal(1), "полукомплект": Decimal(1), "кт": Decimal(1),
    "ккт": Decimal(1), "кта": Decimal(1), "кти": Decimal(1),
    "чифт": Decimal(1), "излаз": Decimal(1), "пара": Decimal(1),
    "единица": Decimal(1), "възел": Decimal(1), "система": Decimal(1),
    "инсталация": Decimal(1), "устройство": Decimal(1), "стойка": Decimal(1),
    "опора": Decimal(1), "станция": Decimal(1), "камера": Decimal(1),
    "шкаф": Decimal(1), "асансьор": Decimal(1), "секция": Decimal(1),
    "кабина": Decimal(1), "блок": Decimal(1), "кутия": Decimal(1),
    "точка": Decimal(1), "място": Decimal(1), "елемент": Decimal(1),
    "комплекс": Decimal(1), "свързване": Decimal(1), "връзка": Decimal(1),
    "преход": Decimal(1), "проверка": Decimal(1), "измерване": Decimal(1),
    "снимка": Decimal(1), "рез": Decimal(1), "резка": Decimal(1),
    "лента": Decimal(1), "пръстен": Decimal(1), "канал": Decimal(1),
    "кабел": Decimal(1), "група": Decimal(1), "помещение": Decimal(1),
    "стая": Decimal(1), "етаж": Decimal(1), "стълб": Decimal(1),
    "част": Decimal(1), "ролка": Decimal(1), "калъф": Decimal(1),
    "бобина": Decimal(1), "пале": Decimal(1), "дупка": Decimal(1),
    "отвор": Decimal(1), "прът": Decimal(1), "ред": Decimal(1),
    "линия": Decimal(1), "завой": Decimal(1), "шахта": Decimal(1),
    "дърво": Decimal(1), "разклонение": Decimal(1), "кръстовище": Decimal(1),
    # labour time, base man-hour; работен ден is the labour-law 8h day.
    # Bare hour spellings convert 1:1 with man-hours (corpus evidence: every
    # HOUR/hour row is a worker rate); machine shift units stay unpinned.
    "h": Decimal(1), "hr": Decimal(1), "hour": Decimal(1), "hours": Decimal(1),
    "std": Decimal(1), "stunde": Decimal(1),
    "ч": Decimal(1), "час": Decimal(1), "часа": Decimal(1), "часове": Decimal(1),
    "машиночас": Decimal(1), "машиночаса": Decimal(1),
    "чч": Decimal(1), "човч": Decimal(1), "челч": Decimal(1),
    "човекочас": Decimal(1), "човекочаса": Decimal(1), "човекочасове": Decimal(1),
    "труд": Decimal(1), "manhour": Decimal(1), "manhours": Decimal(1),
    "рд": Decimal(8), "работенден": Decimal(8), "работнидни": Decimal(8),
    "човекоден": Decimal(8), "човекодена": Decimal(8), "manday": Decimal(8),
    # lump sum, base whole - one bill line, one corpus rate
    "ls": Decimal(1), "lumpsum": Decimal(1), "lsum": Decimal(1),
    "psch": Decimal(1), "pauschal": Decimal(1), "forfait": Decimal(1),
    "global": Decimal(1), "строеж": Decimal(1), "обект": Decimal(1),
}


# Every count-dimension unit is per-occurrence: one възел prices exactly
# like one бр, so magnitude defaults to 1 for any count key not explicitly
# pinned above.
for _u, _d in list(_UNIT_DIMENSION.items()):
    if _d == "count" and _u not in _UNIT_MAGNITUDE:
        _UNIT_MAGNITUDE[_u] = Decimal(1)


# Latin unit keys that name the same measure as their Cyrillic twin. Applied
# at BOTH sides of the lookup - table keys (``_fold_unit_key``) and parsed
# input (``_unit_norm``) - so ``m``/``м``, ``m2``/``м2`` and friends are one
# unit everywhere, on keys and on word components alike.
_UNIT_CROSSSCRIPT = {
    "m": "м", "mm": "мм", "cm": "см", "km": "км", "m2": "м2",
    "m3": "м3", "kg": "кг", "t": "т", "h": "ч", "l": "л",
}


# Currency tokens a bill column glues onto the unit - "евро/м2", "лв./м³",
# "EUR/м" all price per-метър; the currency is the numerator, not the unit.
_CURRENCY_UNIT_PREFIX = re.compile(
    r"^(?:евро|евр|eur|euro|лв|лева|bgn|bam|usd|\$|€)+")


def _fold_unit_key(text: str) -> str:
    """The canonical lookup form of a unit word.

    Table keys and input both pass through this so ``fold_accents`` quirks
    (``й`` decomposes to ``и`` under NFKD) can never split the two sides:
    ``"Брой"`` folds to ``"брои"`` and so does the ``"брой"`` table key.

    Cross-script twins also unify here: a bill writing a Latin ``m`` and a
    catalogue writing the Cyrillic ``м`` are the same metre, and before this
    fold the key comparison called them different units - the per-километър
    rate then *won* a tie against the per-метър one on input order. Only
    units whose Cyrillic glyph denotes the identical measure map; genuinely
    Latin-only units (``in`` inch, ``ft``, ``pcs``) are untouched.
    """
    folded = fold_accents(text).lower().replace("²", "2").replace("³", "3")
    key = re.sub(r"[\s.\-/'′\"`‘’´]", "", folded)
    key = _CURRENCY_UNIT_PREFIX.sub("", key)
    return _UNIT_CROSSSCRIPT.get(key, key)


# Both tables are declared in readable spelling above; the lookup dicts are
# keyed on the folded form so keys and input meet on identical footing.
_UNIT_DIMENSION = {_fold_unit_key(k): v for k, v in _UNIT_DIMENSION.items()}
_UNIT_MAGNITUDE = {_fold_unit_key(k): v for k, v in _UNIT_MAGNITUDE.items()}


@lru_cache(maxsize=8192)
def _unit_norm(unit: str | None) -> tuple[str, Decimal, tuple[str, ...]] | None:
    """``(key, bulk_multiplier, words)`` of a unit token, or None when empty.

    ``key`` is the whole-token fold used for direct table lookup; ``words``
    keeps the unglued tokens so qualified units like ``"км тръби"`` can
    resolve their leading physical unit when the whole string misses.
    """
    if not unit:
        return None
    folded = fold_accents(unit).lower().replace("²", "2").replace("³", "3").strip()
    if not folded:
        return None
    multiplier = Decimal(1)
    bulk = _BULK_UNIT_RE.match(folded)
    if bulk:
        try:
            multiplier = Decimal(bulk.group(1).replace(",", "."))
        except InvalidOperation:
            multiplier = Decimal(1)
        folded = bulk.group(2).strip()
    key = re.sub(r"[\s.\-/'′\"`‘’´]", "", folded)
    key = _CURRENCY_UNIT_PREFIX.sub("", key)
    key = _UNIT_CROSSSCRIPT.get(key, key)
    words = tuple(_UNIT_CROSSSCRIPT.get(w, w) for w in re.findall(r"\w+", folded))
    if len(words) > 1 and _CURRENCY_UNIT_PREFIX.match(words[0]):
        words = words[1:]
    return key, multiplier, words


# Trailing words that mark a rate-per-distance unit - ``"м3/км"`` prices a
# cubic metre per kilometre travelled. That is a different rate dimension
# than ``"м3"``: no fixed conversion exists (the distance lives in the
# tender text, not the unit), so it must not pool with plain-volume rates.
_PER_DISTANCE_TAIL = {"км", "километър", "километра"}


def _per_distance_dim(key: str, words: tuple[str, ...]) -> str | None:
    """``"<dim>_per_km"`` when the tail word marks a per-distance rate.

    Only fires when the resolution came from the leading-word fallback -
    a whole-token hit (``"канал.км"`` is not one anyway) stays untouched.
    """
    if key in _UNIT_DIMENSION or len(words) < 2:
        return None
    if words[0] in _UNIT_DIMENSION and words[-1] in _PER_DISTANCE_TAIL:
        dim = _UNIT_DIMENSION[words[0]]
        return f"{dim}_per_km"
    return None


def _resolve_unit_key(key: str, words: tuple[str, ...]) -> str | None:
    """The table key a parsed unit resolves to, or None when unknown.

    Whole-token first; when that misses, the first word gets a chance -
    catalogue units qualified by context (``"км тръби"``, ``"м сечение"``,
    ``"m3 строителен обе"``) lead with the physical unit. Only the first
    word is trusted: suffix qualifiers like ``"канал.км"`` would invert the
    reading, so they stay unknown.
    """
    if key in _UNIT_DIMENSION:
        return key
    if len(words) > 1:
        if words[0] in _UNIT_DIMENSION:
            return words[0]
        # Trailing qualifier form - "10 свързващи точки" prices per point.
        # Restricted to count nouns so "комплект 10 м" can never be read
        # as a per-metre price for a per-set row.
        if words[-1] in _UNIT_DIMENSION and _UNIT_DIMENSION[words[-1]] == "count":
            return words[-1]
    return None


def _unit_key(unit: str | None) -> tuple[str, Decimal] | None:
    """``(dimension, magnitude)`` of a unit, bulk prefix folded in, or None.

    ``"100 м3"`` resolves to ``("volume", 100)`` - one priced unit is a
    hundred cubic metres - and ``"10 броя"`` to ``("count", 10)``.
    """
    parsed = _unit_norm(unit)
    if parsed is None:
        return None
    key, multiplier, words = parsed
    per_dist = _per_distance_dim(key, words)
    resolved = _resolve_unit_key(key, words)
    if per_dist is not None and resolved is not None:
        if resolved != key:
            # leading-word fallback hit with a km tail: a rate per unit
            # per distance - its own dimension, unconvertible to the plain one.
            return per_dist, multiplier
    if resolved is None:
        return None
    magnitude = _UNIT_MAGNITUDE.get(resolved)
    if magnitude is None:
        return None
    return _UNIT_DIMENSION[resolved], magnitude * multiplier


# ── Display canon ──────────────────────────────────────────────────────────
#
# ``canonical_unit`` is the storage/display layer sitting on top of the
# matching fold: the matcher's tables resolve a unit to dimension +
# magnitude, and the canon picks ONE spelling per resolved key — always the
# corpus-dominant Bulgarian form (бр. 35k > бр 16k; м2 18k > м²/m2/кв.м;
# к-т, ч.ч., мсм by the same vote). What it deliberately does NOT do:
#
#   * scale is preserved verbatim - "100 м3" canonicalizes to "100 м3",
#     never "м3": flattening the bulk prefix would silently reprice 100x.
#   * per-occurrence nouns (свързване, възел, чифт, дупки...) stay verbatim -
#     they carry semantics a bare бр. would destroy. Same for foreign units
#     (in/ft/lb) the corpus doesn't speak.
#   * qualified units keep their qualifier - "тон/км" (a rate, not a unit)
#     and "компл. на м²" return unchanged rather than lose the tail.

# Resolved folded key -> canonical display spelling. Corpus-dominant forms.
_UNIT_CANON: dict[str, str] = {
    # length (metre family — all magnitude-1 spellings fold to м)
    "мм": "мм", "см": "см", "км": "км", "дм": "дм",
    "м": "м", "мл": "м", "пм": "м", "линм": "м", "погм": "м", "лм": "м",
    "мд": "м", "м1": "м", "метър": "м", "метра": "м",
    # area / volume / mass
    "м2": "м2", "квм": "м2", "sqm": "м2", "qm": "м2",
    "дм2": "дм2", "ха": "ха", "дка": "дка",
    "м3": "м3", "кубм": "м3", "мз": "м3", "cbm": "м3", "cum": "м3",
    "кубометър": "м3", "дм3": "дм3", "л": "л", "liter": "л", "litre": "л",
    "кг": "кг", "т": "т", "тн": "т", "тон": "т", "тона": "т", "тонове": "т",
    "g": "г", "mg": "мг",
    # generic count -> бр.
    "бр": "бр.", "брои": "бр.", "броя": "бр.", "шт": "бр.",
    "pcs": "бр.", "pc": "бр.", "pce": "бр.", "piece": "бр.",
    "stk": "бр.", "stuck": "бр.", "st": "бр.", "ea": "бр.", "each": "бр.",
    "nr": "бр.", "no": "бр.", "un": "бр.", "u": "бр.", "pz": "бр.",
    "stuk": "бр.", "ед": "бр.", "единица": "бр.", "едмярка": "бр.",
    # set family -> к-т (полукомплект stays verbatim: "half-set" is semantic)
    "компл": "к-т", "комплект": "к-т", "комплектен": "к-т",
    "кт": "к-т", "ккт": "к-т", "кта": "к-т", "кти": "к-т",
    # labour time -> ч.ч. (hours) / ч.д. (man-days)
    "чч": "ч.ч.", "ч": "ч.ч.", "час": "ч.ч.", "часа": "ч.ч.", "часове": "ч.ч.",
    "човч": "ч.ч.", "челч": "ч.ч.", "човекочас": "ч.ч.", "човекочаса": "ч.ч.",
    "човекочасове": "ч.ч.", "h": "ч.ч.", "hr": "ч.ч.", "hour": "ч.ч.",
    "hours": "ч.ч.", "std": "ч.ч.", "stunde": "ч.ч.", "труд": "ч.ч.",
    "manhour": "ч.ч.", "manhours": "ч.ч.",
    "човекоден": "ч.д.", "човекодена": "ч.д.", "рд": "ч.д.",
    "работенден": "ч.д.", "работнидни": "ч.д.", "manday": "ч.д.",
    # machine / calendar time
    "машиночас": "машиночас", "машиночаса": "машиночас",
    "мсм": "мсм", "машиносмяна": "мсм", "машиносмяната": "мсм",
    "ден": "ден", "дни": "ден", "day": "ден", "tag": "ден", "jour": "ден",
    # lump sum
    "глоб": "глоб. сума", "глобсума": "глоб. сума", "ls": "глоб. сума",
    "lumpsum": "глоб. сума", "lsum": "глоб. сума", "psch": "глоб. сума",
    "pauschal": "глоб. сума", "forfait": "глоб. сума", "global": "глоб. сума",
}

# Folded keys the dimension table doesn't know but the canon can still
# settle honestly. Lump-sum lives here rather than in _UNIT_DIMENSION on
# purpose: it has no rate math, so the matcher must keep treating it as
# neutral - but display-wise it is a recognized unit, not an unknown.
_CANON_OVERRIDES: dict[str, str] = {
    "%": "%", "в%": "%",
    "машч": "машиночас", "машчас": "машиночас",
    "комп": "к-т",
    "ткм": "ткм",
    "глоб": "глоб. сума", "глобсума": "глоб. сума", "глсума": "глоб. сума",
}


def canonical_unit(unit: str | None) -> str | None:
    """Canonical display spelling of a unit, or None when not a unit.

    Returns the verbatim (script-cleaned) input for legitimate units with no
    canon rule - per-occurrence nouns, foreign units, qualified/rate forms -
    so callers can tell "fine as written" from "not a unit" by comparing the
    result against the input, and from ``None`` (unknown_unit flag).

    The unit string gets the same script fold descriptions get first:
    ``бp.`` (Latin p) cleans to ``бр.`` before parsing, so a keyboard slip
    in a unit column doesn't bypass the canon lookup.
    """
    if not unit or not unit.strip():
        return None
    cleaned = clean_latin_cyrillic(unit.strip()) if clean_latin_cyrillic else unit.strip()
    cleaned = cleaned.rstrip(",;:")  # stray trailing punct ("км,") is a typo
    parsed = _unit_norm(cleaned)
    if parsed is None:
        return None
    key, multiplier, words = parsed
    resolved = _resolve_unit_key(key, words)
    if resolved is None:
        if multiplier != 1 and any(not w.isdigit() for w in words):
            # Scaled per-occurrence noun ("100 реда", "100 заваръчни съедин"):
            # the tail isn't a registered unit but scale+noun IS a valid unit
            # pattern - verbatim. All-digit tails ("150-175") stay flagged.
            return cleaned
        return _CANON_OVERRIDES.get(key)
    # Qualified / rate units ("тон/км", "евро/мсм", "компл. на м²"): when the
    # whole token did NOT resolve and a word did, a dimension word in the
    # tail means a priced-rate expression - rewriting the head would change
    # semantics. Whole-token hits like "кв. м" (its own key) are exempt:
    # there "кв"+"м" IS the unit, not a qualifier.
    if key not in _UNIT_DIMENSION:
        if len(words) > 1 and any(w in _UNIT_DIMENSION for w in words[1:]):
            return cleaned
    if _CURRENCY_UNIT_PREFIX.match(fold_accents(cleaned).lower()):
        return cleaned
    canon = _UNIT_CANON.get(resolved)
    if canon is None:
        return cleaned
    if multiplier == 1:
        return canon
    scale = (
        str(int(multiplier))
        if multiplier == multiplier.to_integral_value()
        else str(multiplier.normalize())
    )
    return f"{scale} {canon}"


def unit_rate_factor(from_unit: str | None, to_unit: str | None) -> Decimal | None:
    """Multiply a per-``from_unit`` price by this to get a per-``to_unit`` price.

    ``rate_factor("100 т", "кг")`` is ``1/100_000`` - one priced unit is a
    hundred tonnes, a hundred thousand kilos - so a tonne-scale catalogue
    rate lands honestly on a per-kg bill line. Identical units factor to 1
    even when the unit has no pinned magnitude ("day" vs "day"); ``None`` is
    returned when the units spell differently and no honest conversion
    exists - unknown unit, or different dimensions. The caller treats
    ``None`` as "no honest conversion", never as "factor one".
    """
    if not from_unit or not to_unit:
        return None
    src_norm = _unit_norm(from_unit)
    dst_norm = _unit_norm(to_unit)
    if src_norm is not None and src_norm == dst_norm:
        return Decimal(1)
    src = _unit_key(from_unit)
    dst = _unit_key(to_unit)
    if src is None or dst is None or src[0] != dst[0]:
        return None
    return dst[1] / src[1]


def normalize_unit(unit: str | None) -> str | None:
    """Return the physical dimension of a unit, or ``None`` if unknown.

    Superscripts and separators are folded so ``"m²"``, ``"m2"``, ``"sq m"``
    and ``"SQM"`` all resolve to ``"area"``, and imperial units land on the
    same dimension as their metric counterparts. A leading quantity
    multiplier is dropped first: ``"100 м3"`` is a volume price, the
    hundred only scales the rate (see :func:`unit_rate_factor`).
    """
    if not unit:
        return None
    parsed = _unit_norm(unit)
    if parsed is None:
        return None
    key, _multiplier, words = parsed
    per_dist = _per_distance_dim(key, words)
    resolved = _resolve_unit_key(key, words)
    if per_dist is not None and resolved is not None and resolved != key:
        return per_dist
    return _UNIT_DIMENSION.get(resolved) if resolved else None


def units_compatible(a: str | None, b: str | None) -> bool | None:
    """Compare two units by dimension.

    Returns ``True`` if both map to the same dimension, ``False`` if they map
    to different dimensions, and ``None`` when either unit is unknown so the
    caller can treat it as no-signal rather than a mismatch.
    """
    dim_a = normalize_unit(a)
    dim_b = normalize_unit(b)
    if dim_a is None or dim_b is None:
        return None
    return dim_a == dim_b

