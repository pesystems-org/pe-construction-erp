# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""CWICR cost-item matcher (T12).

Given a free-form BOQ position description, return the top-K most relevant
:class:`CostItem` rows from the active cost database, with a 0..1 confidence
score per result. Used by the BOQ editor's "Apply CWICR rate" affordance.

Modes
-----
* ``lexical`` (default, always available)
    rapidfuzz-based fuzzy match against ``description`` + localized
    descriptions, plus small additive bonuses for unit-of-measure match
    and language hint hit.
* ``semantic``
    Optional path. Tries to import :mod:`qdrant_client` and
    :mod:`sentence_transformers` lazily. If either dependency is missing
    (the ``[semantic]`` extra is not installed) we log once at WARNING
    and fall back to lexical without raising. The matcher must always
    return *something* - the BOQ editor depends on it.
* ``hybrid``
    Both lexical and semantic scores are computed, blended as
    ``0.6 * lexical + 0.4 * semantic`` (the lexical channel is more
    reliable in pure-lexical fallback scenarios).

Pure-lexical mode is the documented contract - every test in this
module's unit suite exercises it without any optional deps installed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from functools import lru_cache
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.costs.models import CostItem, cost_item_trgm, cost_item_trgm_freq

logger = logging.getLogger(__name__)


# ── Constants ──────────────────────────────────────────────────────────────


_DEFAULT_TOP_K = 10
_MAX_TOP_K = 50
_CANDIDATE_CAP = 400
"""Hard cap on rows pulled from DB before fuzzy ranking. Keeps the
P95 latency bounded on a 55 000-row CWICR table."""

_LEXICAL_WEIGHT_HYBRID = 0.6
_SEMANTIC_WEIGHT_HYBRID = 0.4

_UNIT_BONUS = 0.10
"""Score boost when the candidate's ``unit`` exactly matches the request
unit. Capped well below 1.0 so it can only nudge ordering - not flip a
clearly-irrelevant row to the top."""

# Canonization gate (AGENTS.md §3a): a corpus candidate may feed the price
# median only when its match score clears this floor - "сигурност над 80%".
_CANON_SCORE_FLOOR = 0.80
# Spec-true agreement substitutes for lexical slack: a candidate whose
# declared spec classes all match the line (verdict 'match', zero
# conflicts) has already proven semantic agreement, so it canonizes at
# a lower lexical floor. Wrong-spec rows are never admitted - 'match'
# requires at least one agreeing class and none conflicted.
_CANON_SPEC_FLOOR = 0.60
# Multi-stem track: two agreeing object stems are stronger evidence of
# same-work than one shared stem at a high lexical score - 'клема за
# усукан проводник' vs 'укрепваща планка (клема) за проводник' shares
# клема+проводник at 0.797 where the single-stem 0.80 floor misses.
# Terse lines (<=2 object stems) need full coverage instead.
_CANON_STEM_FLOOR = 0.72
# Freshness window: canonized candidates older than this defer to the
# recent-window median (doctrine §3a.4 - daily EOP harvest keeps it fed).
_FRESH_WINDOW = timedelta(days=90)

_LANG_BONUS = 0.05
"""Score boost when the candidate has a localized description in the
requested language. Smaller than the unit bonus because language hits
are common in multilingual CWICR data and shouldn't dominate."""

# ── Spec agreement ──────────────────────────────────────────────────────────
# token_set_ratio treats "5 см" vs "10 см" as a near-free token difference,
# so a wrong-size sibling used to outrank the spec-correct row. The factor
# below rewards a candidate that declares the SAME spec value and demotes
# one that declares a DIFFERENT value for the same spec class; a candidate
# silent on the class stays neutral (generic rows are kept, just ranked
# below the spec-correct sibling). Applied as a multiplier on the blended
# score so it holds in lexical, semantic and hybrid mode alike.

_SPEC_LEN_RE = re.compile(
    # Bare м/m must not be followed by a letter - '10 месеца'/'5 мин' are
    # months/minutes, not meters; '10 м.п.' and '25 см' still read as length.
    r"(?<![\d/х×x])\d+(?:[.,]\d+)?\s*(мм|см|mm|cm|м|m)(?![\d²³23/х×xа-яa-z])"
)
_SPEC_DIM3_RE = re.compile(
    r"\d+(?:[.,]\d+)?\s*[/х×x]\s*\d+(?:[.,]\d+)?\s*[/х×x]\s*\d+(?:[.,]\d+)?"
)
_SPEC_SECT_RE = re.compile(
    r"\d+\s*[х×x]\s*\d+(?:[.,]\d+)?\s*(?:мм2|мм²|mm2|mm²|кв\.?\s*мм)"
)
_SPEC_PAMP_RE = re.compile(r"\d+\s*[х×x]\s*\d+(?:[.,]\d+)?\s*[aа]\b")
_SPEC_DIM2_RE = re.compile(
    r"(?<![\w/])\d+(?:[.,]\d+)?\s*[/х×x]\s*\d+(?:[.,]\d+)?(?![\w/×xх°\"″])"
)
_SPEC_SLASH_INCH_RE = re.compile(
    r"(?<![\w/])(\d+)\s*/\s*(\d+(?:[.\s]\d+)?(?:\s*/\s*\d+)?\s*(?:\"|″|инч\w*))"
)
# '∅' (U+2205 empty-set) is the third common diameter glyph - CAD exports
# and spec sheets paste it constantly; it must read as ф/ø or the spec
# class silently never fires. Bare 'd=25cm' / 'd=12cm' is thickness in cm
# (handled by _SPEC_LEN_RE), never a pipe diameter in mm.
_SPEC_DIA_RE = re.compile(
    r"(?:[øф∅]|\bd)\s*=?\s*\d+(?:[.,]\d+)?(?!\d|[.,]\d|\s*(?:см|cm|м\b|m\b))\s*(?:мм|mm)?"
)
_SPEC_VOLT_RE = re.compile(r"(?<![\d/х×x])\d+(?:[.,]\d+)?\s*(кв|kv|в|v)\b")
_SPEC_AMP_RE = re.compile(r"(?<![\d/х×x])\d+(?:[.,]\d+)?\s*[aа]\b")
_SPEC_WATT_RE = re.compile(r"(?<![\d/х×x])\d+(?:[.,]\d+)?\s*(w|вт)\b")
_SPEC_LUMEN_RE = re.compile(r"(?<![\d/х×x])\d+(?:[.,]\d+)?\s*(lm|лм)\b")
_SPEC_KELVIN_RE = re.compile(r"(?<![\d/х×x])\d{4}\s*[kк]\b")
_SPEC_CCLASS_RE = re.compile(r"\bc\s*\d+\s*/\s*\d+\b")
_SPEC_BCLASS_RE = re.compile(r"\b(?:bst|b|б)\s*\d{3}\b")
# 'височина 2 м 5 см' must not mint a phantom M5 mortar class - refuse a
# bare-м that trails a digit (unit position).
_SPEC_MCLASS_RE = re.compile(r"(?<!\d )\b[mм]\s*\d{1,3}\b")
# Count specs: "13бр глидера", "24 модула", "3-ен ключ", "2xRJ45". These hang
# a price on an item count inside one fixture - the same family as
# thickness/diameter: the cheapest sibling count must not pass as the asked
# count's price.
_SPEC_CNT_RE = re.compile(
    r"\b(\d+)\s*(?:бр\.?\s*)?(глидер\w*|секци\w*|модул\w*|ключ\w*|контакт\w*|розетк\w*|полюс\w*|жил\w*)")
# Spelled-out counts on fixtures: "единичен ключ" = 1, "ключ троен" = 3 -
# the adjective sits either side of the noun in real bills.
# Fixture-count words may sit a few tokens from the fixture noun, with
# quotes/dashes between: 'контакт монофазен "Шуко" 16А - единичен' still
# means единичен контакт.
_SPEC_CNT_WORD_RE = re.compile(
    r"\b(единич\w*|еденич\w*|дво[йе]н\w*|тро[йе]н\w*|четвор\w*)\W*(?:\S+\s+){0,4}?"
    r"(ключ\w*|контакт\w*|розетк\w*|полюс\w*)"
    r"|\b(ключ\w*|контакт\w*|розетк\w*|полюс\w*)\W*(?:\S+\s+){0,4}?"
    r"(единич\w*|еденич\w*|дво[йе]н\w*|тро[йе]н\w*|четвор\w*)")
# 'еденичен' is the everyday misspelling of 'единичен' in real bills.
_SPEC_CNT_WORD = {"единич": "1", "еденич": "1", "дво": "2", "тро": "3", "четвор": "4"}
# Loose fallback: a count word glued to a quoted/ dashed token
# ('"Шуко"-двоен') escapes the strict patterns. When a fixture noun is
# present anywhere in the text, a bare count word almost surely binds
# to it - the fixture list is narrow (контакт/ключ/розетка/полюс).
_SPEC_FIXTURE_NOUN_RE = re.compile(r"\b(?:ключ\w*|контакт\w*|розетк\w*|полюс\w*)")
_SPEC_CNT_ANY_RE = re.compile(
    r"\b(?:единич\w*|еденич\w*|дво[йе]н\w*|тро[йе]н\w*|четвор\w*)")
# Ingress-protection rating: IP21 vs IP44 is a price-bearing spec on
# electrical fixtures, exactly like diameter on a pipe.
_SPEC_IP_RE = re.compile(r"\bip\s*(\d{2})(?!\d)")
# Pipe diameters quoted in inches ("Тръба 2"", "1/2"", "1 1/2""): the
# nominal-DN equivalents let "тръба ф25" agree with "тръба 1"" and -
# critically - conflict with "тръба 2"" instead of scoring it spec-blind.
_SPEC_INCH_RE = re.compile(
    r"(?<![\d/×xх])\d+(?:[.\s]\d+)?(?:\s*/\s*\d+)?\s*(?:\"|″|инч\w*)"
)
_INCH_DN = {
    0.5: "15", 0.75: "20", 1.0: "25", 1.25: "32", 1.5: "40", 2.0: "50",
    2.5: "65", 3.0: "80", 3.5: "90", 4.0: "100", 5.0: "125", 6.0: "150",
}


def _inch_to_dn(text: str) -> str | None:
    """'1 1/2\"'/'1.1/2\"'/'3/4\"'/'2\"' -> nominal DN string, or None."""
    core = re.match(r"\d+(?:[.\s]\d+)?(?:\s*/\s*\d+)?", text.strip())
    if not core:
        return None
    core = re.sub(r"\s", " ", core.group(0)).strip()
    if "/" in core:
        num, den = core.split("/", 1)
        num = num.strip()
        den_f = float(den.strip())
        if not den_f:
            return None
        if " " in num or "." in num:
            # "1 1/2" and BG "1.1/2" both mean one-and-a-half.
            sep = " " if " " in num else "."
            whole, frac = num.split(sep, 1)
            v = float(whole) + float(frac) / den_f
        else:
            v = float(num) / den_f
    else:
        v = float(core.replace(" ", ""))
    return _INCH_DN.get(round(v, 2))


def _num(text: str) -> float:
    return float(text.replace(",", "."))


def _spec_token(text: str) -> str:
    """Fold a matched spec span to one canonical key: whitespace dropped,
    Cyrillic/multiplication separators unified, decimal comma folded, and
    'мм2'->'mm2' so '5х10 мм2' and '5x10 mm2' compare equal."""
    s = re.sub(r"\s+", "", text)
    s = s.replace("х", "x").replace("×", "x").replace("/", "x").replace(",", ".")
    s = s.replace("мм2", "mm2").replace("мм²", "mm2").replace("mm²", "mm2")
    s = s.replace("кв.мм", "mm2").replace("квмм", "mm2")
    return s


@lru_cache(maxsize=131072)
def _spec_map(text: str) -> dict[str, set[str]]:
    """Pull declared spec values out of a description, keyed by spec class.

    A "spec" is a number bound to a physical dimension or rating a price
    hangs on: thickness/length (``10 см``, ``1500mm``), diameter (``Ф110``,
    ``ø29``), cable section (``5x10 mm²``), breaker rating (``3x40A``),
    voltage (``380V``), wattage/lumen/kelvin (``42W``, ``4000lm``, ``4000K``),
    material class (``C30/37``, ``B500``, ``M10``) and profile dims
    (``63/63/6``). Lengths normalise to mm, sections keep the ``NxM`` pair.
    """
    out: dict[str, set[str]] = {}

    def put(cls: str, value: str) -> None:
        out.setdefault(cls, set()).add(value)

    # Mixed-script words fold first ('Kонтакт' → 'контакт') so spec
    # regexes keyed on BG nouns still fire; pure-Latin tokens untouched.
    t = _fold_mixed(str(text or "").lower())
    # Structured spans are masked before the plain length scan so a spec is
    # counted under ONE class only: "Ф20мм" is a diameter, not also a 20mm
    # length; "5x10mm2" is a section, not also a length.
    masked = t
    for m in _SPEC_SECT_RE.finditer(t):
        put("sect", _spec_token(m.group(0)))
        # The NxM core also lands in dim2 so a bare "5x10" query agrees
        # with a "5x10mm2" row (and conflicts with "5x16" either way).
        core = re.search(r"\d+(?:[.,]\d+)?\s*[х×x]\s*\d+(?:[.,]\d+)?", m.group(0))
        if core:
            put("dim2", _spec_token(core.group(0)))
        masked = masked.replace(m.group(0), " " * len(m.group(0)))
    for m in _SPEC_PAMP_RE.finditer(t):
        put("pamp", _spec_token(m.group(0)))
        core = re.search(r"\d+\s*[х×x]\s*\d+", m.group(0))
        if core:
            put("dim2", _spec_token(core.group(0)))
        masked = masked.replace(m.group(0), " " * len(m.group(0)))
    for m in _SPEC_DIM3_RE.finditer(t):
        put("dim3", _spec_token(m.group(0)))
        masked = masked.replace(m.group(0), " " * len(m.group(0)))
    for m in _SPEC_CCLASS_RE.finditer(t):
        put("cclass", re.sub(r"[^0-9/]", "", m.group(0)))
        masked = masked.replace(m.group(0), " " * len(m.group(0)))
    for m in _SPEC_SLASH_INCH_RE.finditer(masked):
        dn = _inch_to_dn(m.group(2))
        if dn:
            put("dim2", f"{m.group(1)}x{dn}")
            put("dia", dn)
        masked = masked.replace(m.group(0), " " * len(m.group(0)))
    for m in _SPEC_DIA_RE.finditer(masked):
        num = re.search(r"\d+(?:[.,]\d+)?", m.group(0))
        if num:
            put("dia", num.group(0).replace(",", "."))
        masked = masked.replace(m.group(0), " " * len(m.group(0)))
    for m in _SPEC_DIM2_RE.finditer(masked):
        tok = _spec_token(m.group(0))
        put("dim2", tok)
        if "/" in m.group(0) and "dia" not in out:
            for part in tok.split("x"):
                if part.isdigit():
                    put("dia", part)
        masked = masked.replace(m.group(0), " " * len(m.group(0)))
    for m in _SPEC_LEN_RE.finditer(masked):
        value = _num(re.match(r"\d+(?:[.,]\d+)?", m.group(0)).group(0))
        unit = m.group(1)
        mm = value * {"мм": 1, "mm": 1, "см": 10, "cm": 10, "м": 1000, "m": 1000}[unit]
        put("len", str(round(mm, 3)))
    for m in _SPEC_VOLT_RE.finditer(t):
        num = _num(re.match(r"\d+(?:[.,]\d+)?", m.group(0)).group(0))
        if m.group(1) in ("кв", "kv"):
            num *= 1000
        put("volt", str(round(num, 3)))
    for m in _SPEC_AMP_RE.finditer(t):
        put("amp", re.match(r"\d+(?:[.,]\d+)?", m.group(0)).group(0).replace(",", "."))
    for m in _SPEC_WATT_RE.finditer(t):
        put("watt", re.match(r"\d+(?:[.,]\d+)?", m.group(0)).group(0).replace(",", "."))
    for m in _SPEC_LUMEN_RE.finditer(t):
        put("lumen", re.match(r"\d+(?:[.,]\d+)?", m.group(0)).group(0))
    for m in _SPEC_KELVIN_RE.finditer(t):
        put("kelvin", re.match(r"\d+", m.group(0)).group(0))
    for m in _SPEC_BCLASS_RE.finditer(t):
        put("bclass", re.search(r"\d{3}", m.group(0)).group(0))
    for m in _SPEC_MCLASS_RE.finditer(t):
        put("mclass", re.search(r"\d{1,3}", m.group(0)).group(0))
    for m in _SPEC_CNT_RE.finditer(t):
        put("cnt", m.group(1))
    for m in _SPEC_CNT_WORD_RE.finditer(t):
        word = m.group(1) or m.group(4)
        for stem, digit in _SPEC_CNT_WORD.items():
            if word.startswith(stem):
                put("cnt", digit)
                break
    if "cnt" not in out and _SPEC_FIXTURE_NOUN_RE.search(t):
        for m in _SPEC_CNT_ANY_RE.finditer(t):
            for stem, digit in _SPEC_CNT_WORD.items():
                if m.group(0).startswith(stem):
                    put("cnt", digit)
                    break
    for m in _SPEC_INCH_RE.finditer(t):
        dn = _inch_to_dn(m.group(0))
        if dn:
            put("dia", dn)
    for m in _SPEC_IP_RE.finditer(t):
        put("ip", m.group(1))
    return out


_SPEC_MATCH_BONUS = 0.07
_SPEC_CONFLICT_PENALTY = 0.20
_SPEC_FACTOR_MIN = 0.55
_SPEC_FACTOR_MAX = 1.20


def _spec_nums_within_30pct(wanted: set[str], have: set[str]) -> bool:
    for w in wanted:
        for h in have:
            try:
                fw, fh = float(w), float(h)
                if fw > 0 and fh > 0 and abs(fw - fh) <= 0.30 * max(fw, fh):
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _spec_factor(
    query_specs: dict[str, set[str]],
    cand_specs: dict[str, set[str]],
) -> tuple[float, str]:
    """Score multiplier + verdict from spec agreement.

    Per spec class the query declares: a shared value (or a numeric size/spec
    within ±30%, e.g. ф25 vs ф30) adds a bonus; a disjoint value set outside
    ±30% demotes (``EPS 5см`` serving an ``EPS 10см`` line).
    Classes absent on either side contribute nothing - silence is not a
    conflict. Returns ``(factor, verdict)`` with verdict one of
    ``"match"``, ``"conflict"``, ``""``.
    """
    if not query_specs:
        return 1.0, ""
    matched = 0
    conflicted = 0
    for cls, wanted in query_specs.items():
        have = cand_specs.get(cls)
        if not have:
            continue
        if (wanted & have) or _spec_nums_within_30pct(wanted, have):
            matched += 1
        else:
            conflicted += 1
    factor = 1.0 + _SPEC_MATCH_BONUS * matched - _SPEC_CONFLICT_PENALTY * conflicted
    factor = max(_SPEC_FACTOR_MIN, min(_SPEC_FACTOR_MAX, factor))
    verdict = "conflict" if conflicted else ("match" if matched else "")
    return factor, verdict


def _negated_stems(text: str) -> frozenset[str]:
    """Roots of 'не'-prefixed descriptors ('неплътна' -> 'плътн')."""
    return frozenset(
        t[2:] for t in _desc_tokens(text) if t.startswith("не") and len(t) > 4
    )


_SOIL_EARTH_RE = re.compile(r"\bземн\w*\s+почв|\bз\.?\s*п\.?\b", re.IGNORECASE)
_SOIL_ROCK_RE = re.compile(r"\bскалн\w*\s+почв", re.IGNORECASE)
_MAT_PLASTIC_RE = re.compile(r"\b(?:pvc|пвц|певп|hdpe|pp-r|ppr|полипропилен\w*|полиетилен\w*)\b", re.IGNORECASE)
_MAT_ALUM_RE = re.compile(r"\b(?:al|ал\.?|алумин\w*)\b", re.IGNORECASE)
_MAT_SINGLE_RE = re.compile(r"\b(?:единичн\w*|еднокрил\w*)\b", re.IGNORECASE)
_MAT_DOUBLE_RE = re.compile(r"\b(?:двойн\w*|двукрил\w*)\b", re.IGNORECASE)
_BASE_SAND_RE = re.compile(r"\bпясъчн\w*\s+(?:основ\w*|легл\w*|възглавниц\w*|подложк\w*)", re.IGNORECASE)
_BASE_CONC_RE = re.compile(r"\bбетон\w*\s+(?:основ\w*|легл\w*|подложк\w*)", re.IGNORECASE)

# Material-family vocabulary: the material bound to a priced object is part
# of its identity - 'гранитни павета' and 'бетонни павета' are different goods
# at different prices, so a declared-material mismatch on a shared object is
# a conflict, not a softer score. Ordered: first match wins ('стоманобетон…'
# lands on бетон before 'стоман…' can claim метал).
_MAT_FAMILY_RES = (
    ("бетон", re.compile(r"^(?:бетон\w*|железобетон\w*|стоманобетон\w*)$")),
    ("асфалт", re.compile(r"^асфалт\w*$")),
    ("гранит", re.compile(r"^гранит\w*$")),
    ("мрамор", re.compile(r"^(?:мрамор\w*|травертин\w*)$")),
    ("керамика", re.compile(r"^(?:керамич\w*|порцелан\w*|теракот\w*|фаянс\w*|клинкер\w*|грес\w*|гранитогрес\w*)$")),
    ("дърво", re.compile(r"^(?:дървен\w*|дървес\w*|масивн\w*|ламелн\w*)$")),
    ("метал", re.compile(r"^(?:метал\w*|стоман\w*|алумини\w*|ал\.?|медн\w*|мед|поцинкован\w*|чугун\w*|кован\w*)$")),
    ("стъкло", re.compile(r"^стъкл\w*$")),
    ("гума", re.compile(r"^(?:гумен\w*|епдм|epdm)$")),
    ("мозайка", re.compile(r"^мозай\w*$")),
    ("ламинат", re.compile(r"^(?:ламин\w*|паркет\w*)$")),
    ("камък", re.compile(r"^каменн\w*$")),
    ("цимент", re.compile(r"^цимент\w*$")),
    ("пластмаса", re.compile(r"^(?:пластмас\w*|полимерн\w*)$")),
)
# Colour classes: 'сиви' vs 'цветни/червени/графит' pavers are priced
# differently, so disjoint declared colours on the same item conflict.
# Narrow inflection sets keep 'синтетичен'/'чернозем'/'зеленчук' out.
_COLOR_RES = (
    ("сив", re.compile(r"^сив\w*$")),
    ("цветен", re.compile(r"^цветн\w*$")),
    ("червен", re.compile(r"^червен\w*$")),
    ("жълт", re.compile(r"^жълт[аои]?$")),
    ("бял", re.compile(r"^бял[аои]?$|^белите$|^бели$")),
    ("черен", re.compile(r"^черн[аои]$|^черен\w*$")),
    ("зелен", re.compile(r"^зелен[аои]?$")),
    ("син", re.compile(r"^син(?:я|и|ьо|о)?$")),
    ("кафяв", re.compile(r"^кафяв\w*$")),
    ("беже", re.compile(r"^бежов\w*$")),
    ("графит", re.compile(r"^графит\w*$")),
    ("антрацит", re.compile(r"^антрацит\w*$")),
    ("оранжев", re.compile(r"^оранж\w*$")),
    ("розов", re.compile(r"^розов\w*$")),
    ("златен", re.compile(r"^злат\w*$")),
)
# Second-hand / salvaged stock: 'налични/съществуващи/втора употреба' prices
# are reuse prices - structurally cheaper than new-supply work. One-way
# check: a candidate declaring reused stock conflicts with a query that
# doesn't (demolition lines carry 'съществуващ' on both sides → silent).
_REUSED_STOCK_RE = re.compile(
    r"\b(?:наличн\w*|съществуващ\w*|втора\s+употреба|вторака?|"
    r"повторн\w*\s+използ\w*|със\s+запазване|стар[аои]\w*)\b",
    re.IGNORECASE,
)


def _mat_family(word: str) -> str | None:
    return next((f for f, rx in _MAT_FAMILY_RES if rx.match(word)), None)


def _color_of(word: str) -> str | None:
    return next((f for f, rx in _COLOR_RES if rx.match(word)), None)


def _mat_obj_pairs(head: str) -> dict[str, str]:
    """object-stem -> material family for each material declared on a noun.

    'гранитни павета' binds granite to 'павет'; a trailing/noun-form
    material ('настилка от гранит', 'павета гранитни') binds to the
    previous content noun instead. Only a material declared on the SAME
    object on both sides can conflict - 'върху бетонова основа' binds
    бетон to 'основ', which a бетонни-павета line never declares, so no
    false fire. Silence on either side is not a conflict.
    """
    words = re.findall(r"\w+", head)
    out: dict[str, str] = {}

    def _content(j: int) -> bool:
        w = words[j]
        return (
            w not in _BG_NONHEAD
            and not w.isdigit()
            and _mat_family(w) is None
            and _color_of(w) is None
        )

    for i, w in enumerate(words):
        fam = _mat_family(w)
        if fam is None:
            continue
        target = next((words[j] for j in range(i + 1, len(words)) if _content(j)), None)
        if target is None:
            target = next((words[j] for j in range(i - 1, -1, -1) if _content(j)), None)
        if target is not None:
            out.setdefault(_head_stem(target), fam)
    return out


def _colors_of(head: str) -> frozenset[str]:
    return frozenset(
        f for w in re.findall(r"\w+", head)
        for f in (_color_of(w),) if f is not None
    )


_BROI_COUNT_RE = re.compile(r"(?<!\w)(?:за\s*)?[1-9]\d+\s*(?:бр\.?|броя)\b", re.I)


def _neg_feats(t: str) -> tuple:
    """Per-side conflict features of one description — soil class, head
    text, material family, count class, base class, mat-object pairs,
    colors, reused-stock, броя flag, negated stems, tokens. Everything
    _negation_conflict needs from ONE side, memoized so a query's own
    features are computed once per line and a corpus row's once per
    corpus lifetime (not once per line it is compared against)."""
    head = _head_text((t or "").lower())
    return (
        bool(_SOIL_EARTH_RE.search(t)), bool(_SOIL_ROCK_RE.search(t)),
        head,
        bool(_MAT_PLASTIC_RE.search(head)), bool(_MAT_ALUM_RE.search(head)),
        bool(_MAT_SINGLE_RE.search(t)), bool(_MAT_DOUBLE_RE.search(t)),
        bool(_BASE_SAND_RE.search(t)), bool(_BASE_CONC_RE.search(t)),
        _mat_obj_pairs(head), _colors_of(head),
        bool(_REUSED_STOCK_RE.search(head)),
        bool(_BROI_COUNT_RE.search(t)),
        _negated_stems(t), _desc_tokens(t),
    )


_NEG_FEATS_MAX = 131072
_NEG_FEATS_MEMO: dict = {}


def _neg_feats_memo(t: str, memo: dict | None = None) -> tuple:
    memo = _NEG_FEATS_MEMO if memo is None else memo
    f = memo.get(t)
    if f is None:
        f = _neg_feats(t)
        if len(memo) >= _NEG_FEATS_MAX:
            memo.clear()
        memo[t] = f
    return f


def _negation_conflict_feats(fa: tuple, fb: tuple) -> bool:
    (a_earth, a_rock, ah, a_pvc, a_al, a_sg, a_db, a_sb, a_cb,
     a_mats, a_cols, a_reused, a_broi, na, sa) = fa
    (b_earth, b_rock, bh, b_pvc, b_al, b_sg, b_db, b_sb, b_cb,
     b_mats, b_cols, b_reused, b_broi, nb, sb) = fb
    if (a_earth != a_rock) and (b_earth != b_rock) and (a_rock != b_rock):
        return True
    if (a_pvc != a_al) and (b_pvc != b_al) and (a_al != b_al):
        return True
    if (a_sg != a_db) and (b_sg != b_db) and (a_db != b_db):
        return True
    if (a_sb != a_cb) and (b_sb != b_cb) and (a_cb != b_cb):
        return True
    if any(a_mats[o] != b_mats[o] for o in set(a_mats) & set(b_mats)):
        return True
    if a_cols and b_cols and not (a_cols & b_cols):
        return True
    if b_reused and not a_reused:
        return True
    if a_broi != b_broi:
        return True
    if not (na or nb):
        return False
    return bool((na & (sb - nb)) or (nb & (sa - na)))


def _negation_conflict(a: str, b: str) -> bool:
    """One side declares X where the other negates it ('неX') — or the
    reverse, or one side specifies earth soil ('земни почви') where the
    other specifies rock soil ('скални почви'), or PVC vs Aluminium, or
    single vs double, or sand base vs concrete base."""
    return _negation_conflict_feats(_neg_feats(a), _neg_feats(b))


# ── Public API types ───────────────────────────────────────────────────────


class MatchResult(BaseModel):
    """One ranked match for a BOQ-position → CWICR query.

    The frontend renders these as rows in the CwicrMatchPanel; clicking
    "Apply" pushes ``unit_rate`` + ``cost_item_id`` onto the active BOQ
    position (and stores ``code`` in metadata for traceability).
    """

    model_config = ConfigDict(from_attributes=False)

    cost_item_id: str = Field(..., description="UUID of the matched CostItem")
    code: str = Field(..., description="CWICR rate code")
    description: str = Field(..., description="Human-readable description")
    unit: str = Field(..., description="Unit of measurement (m, m2, m3, ...)")
    unit_rate: float = Field(..., description="Numeric unit rate (0 if unparseable)")
    currency: str = Field(default="EUR", description="ISO 4217 currency code")
    score: float = Field(..., ge=0.0, le=1.0, description="Relevance score 0..1 (higher = better)")
    source: str = Field(
        default="lexical",
        description="Which matching channel produced this result: lexical | semantic | hybrid",
    )
    spec_verdict: str = Field(
        default="",
        description=(
            "Spec-token agreement with the query: 'match' (declared same "
            "spec value), 'conflict' (declared a different value), or '' "
            "(the query named no spec the row carries)"
        ),
    )
    canonized: bool = Field(
        default=False,
        description=(
            "True when the candidate survives the canonization gate: "
            "score >= _CANON_SCORE_FLOOR, spec_verdict != conflict, unit "
            "convertible onto the line unit, rate > 0. Only canonized "
            "candidates may feed the price median - raw recall never does."
        ),
    )
    rate_line_unit: float | None = Field(
        default=None,
        description="unit_rate converted onto the line's unit (None when units don't convert)",
    )
    price_as_of: str | None = Field(
        default=None,
        description="ISO timestamp of the price evidence (price_as_of or row created_at)",
    )
    origin_ref: str | None = Field(
        default=None,
        description="Provenance ref (tender doc / source file)",
    )
    id_twin: bool = Field(
        default=False,
        description="Root-hash set-identity twin of the line (or folded byte-equality) — identity twins vote first when any exist; otherwise gate-verified canonized rows vote",
    )


def _roots_related(q_roots: set, r_roots: set) -> bool:
    return bool(q_roots and r_roots) and q_roots == r_roots


def _is_identity_twin(q_desc: str, q_sig: dict | None, row_desc: str, row_hl: dict | None) -> bool:
    """Identity twin of the line: byte/fold equality, else root-hash set
    equality without a typed-spec conflict (>30%)."""
    def _fold_of(t: str) -> str:
        return re.sub(r"\s+", " ", _fold_mixed((t or "").strip().lower()))
    from app.modules.cost_match.bulgarian import deabbreviate as _deabb_it
    if _fold_of(_deabb_it(row_desc or "")) == _fold_of(_deabb_it(q_desc or "")):
        return True
    if not q_sig or not row_hl:
        return False
    q_roots, r_roots = set(q_sig.get("root_hashes") or ()), set(row_hl.get("root_hashes") or ())
    if not _roots_related(q_roots, r_roots):
        return False
    from app.modules.cost_match.hash_lane import specs_conflict as _spc
    if _spc(frozenset(q_sig.get("specs") or ()), frozenset(row_hl.get("specs") or ())):
        return False
    return True


def _origin_of(item: Any) -> str | None:
    md = getattr(item, "metadata_", None) or {}
    if not isinstance(md, dict):
        return None
    return md.get("origin_ref") or ((md.get("source_record") or {}) or {}).get("doc")


@dataclass
class _Candidate:
    """Internal candidate row before scoring (avoids re-reading SQLAlchemy attrs)."""

    item: CostItem
    lexical: float = 0.0
    semantic: float = 0.0
    override_rate: float | None = None


class _SemanticDepsMissing(RuntimeError):
    """Raised internally when qdrant / sentence-transformers cannot be imported."""


# Sentinel - log the missing-deps warning at most once per process.
_warned_missing_semantic_deps = False


# ── Public matcher entry point ─────────────────────────────────────────────


async def match_cwicr_items(
    session: AsyncSession,
    query: str,
    *,
    unit: str | None = None,
    lang: str | None = None,
    top_k: int = _DEFAULT_TOP_K,
    semantic: bool = False,
    mode: str = "lexical",
    region: str | None = None,
    source: str | None = None,
    semantic_timeout_s: float | None = None,
) -> list[MatchResult]:
    """Return up to ``top_k`` :class:`MatchResult` rows ranked by relevance.

    Parameters
    ----------
    session
        Live :class:`AsyncSession` used to load candidates.
    query
        Free-form description text. Empty / whitespace-only → empty list
        (no point scoring nothing - saves a DB hit).
    unit
        Optional unit hint (``m3``, ``kg``, ...). Exact matches get a
        small additive bonus.
    lang
        Optional ISO-639-1 hint (``en``, ``de``, ``ru``, ...). Items whose
        ``descriptions`` dict has the matching key get a small bonus.
    top_k
        Maximum rows to return. Clamped to ``[1, 50]``.
    semantic
        Compatibility flag - if True and ``mode='lexical'`` we promote
        to ``hybrid`` (the legacy router uses ``semantic=True``).
    mode
        ``lexical`` (default), ``semantic``, or ``hybrid``.
    region
        Optional region filter (e.g. ``DE_BERLIN``). Forwarded to the SQL.
    source
        Filter by ``CostItem.source``. ``None`` (default) searches the
        whole active catalogue; pass a source tag (e.g. ``"cwicr"``)
        to restrict to one origin.
    semantic_timeout_s
        Optional hard budget for the semantic rerank only. On timeout the
        match keeps the finished lexical channel (``semantic_ok=False``
        degrade) instead of losing the whole result - interactive callers
        (copilot grounding) bound the expensive optional channel while
        lexical evidence always survives. ``None`` (default) = unchanged,
        the rerank may take as long as it needs.
    """
    # Strip invisible format chars at the entry: word-joiner padding in
    # tender files otherwise splits \w+ tokens mid-word in every stage
    # (recall tokens, head-text cut, stem fingerprints) and verbatim
    # corpus rows become unreachable.
    q = (query or "").translate(_FORMAT_CHARS).strip()
    if not q:
        return []
    from app.modules.cost_match.bulgarian import deabbreviate as _deabb_entry

    q = _deabb_entry(q)

    top_k = max(1, min(int(top_k or _DEFAULT_TOP_K), _MAX_TOP_K))

    # Promote mode if the legacy ``semantic=True`` flag was passed.
    effective_mode = mode
    if semantic and effective_mode == "lexical":
        effective_mode = "hybrid"

    # ── Load candidates (lexical OR-ILIKE prefilter) ─────────────────────
    candidates = await _load_candidates(session, q, region=region, source=source, cap=_CANDIDATE_CAP)
    if not candidates:
        return []

    # ── Score candidates ────────────────────────────────────────────────
    scored = _score_lexical(candidates, query=q, unit=unit, lang=lang)

    use_semantic = effective_mode in {"semantic", "hybrid"}
    semantic_ok = False
    if use_semantic:
        if semantic_timeout_s and semantic_timeout_s > 0:
            try:
                semantic_ok = await asyncio.wait_for(
                    _score_semantic(scored, query=q),
                    timeout=semantic_timeout_s,
                )
            except TimeoutError:
                # A cold-cache encode of the full candidate window burns
                # tens of CPU seconds - far beyond an interactive budget.
                # The lexical channel has already finished, so degrade to
                # it rather than returning nothing. The cancelled encode
                # keeps running in its worker thread and still lands its
                # vectors in the persistent rerank cache, so the same
                # texts are cheap next time.
                logger.info(
                    "CWICR matcher: semantic rerank exceeded %.1fs budget - lexical channel only",
                    semantic_timeout_s,
                )
                semantic_ok = False
        else:
            semantic_ok = await _score_semantic(scored, query=q)

    if effective_mode == "semantic" and not semantic_ok:
        # Caller asked for semantic-only but deps unavailable → degrade
        # to lexical instead of returning an empty list. The result is
        # still useful, just less semantically aware.
        effective_mode = "lexical"

    # Spec agreement is computed once per candidate over every description
    # variant (localized copies carry the same declared values).
    query_specs = _spec_map(q)
    # The query's negation/conflict features are constant for the whole
    # line — compute them once; each candidate's own features are
    # memoized by description so a corpus row re-found on later lines is
    # not re-derived.
    q_neg_feats = _neg_feats(q)

    # Combine into final score per candidate.
    final: list[tuple[float, str, _Candidate, str]] = []
    for cand in scored:
        if effective_mode == "lexical" or not semantic_ok:
            score = cand.lexical
            channel = "lexical"
        elif effective_mode == "semantic":
            score = cand.semantic
            channel = "semantic"
        else:  # hybrid
            score = _LEXICAL_WEIGHT_HYBRID * cand.lexical + _SEMANTIC_WEIGHT_HYBRID * cand.semantic
            channel = "hybrid"
        if score <= 0.0:
            continue
        spec_factor, spec_verdict = _spec_factor(query_specs, _candidate_spec_map(cand.item))
        if spec_verdict != "conflict" and _negation_conflict_feats(
            q_neg_feats, _neg_feats_memo(cand.item.description or "")
        ):
            spec_factor = max(_SPEC_FACTOR_MIN, spec_factor * 0.5)
            spec_verdict = "conflict"
        score = min(1.0, score * spec_factor)
        if score <= 0.0:
            continue
        final.append((score, channel, cand, spec_verdict))

    from app.modules.cost_match.matcher import unit_rate_factor as _urf

    q_clean_sort = re.sub(r"\s+", " ", _fold_mixed(q.strip().lower()))

    def _prefix_match_len(d_str: str) -> int:
        n = min(len(q_clean_sort), len(d_str))
        i = 0
        while i < n and q_clean_sort[i] == d_str[i]:
            i += 1
        return i

    def _final_sort_key(t: tuple[float, str, _Candidate, str]) -> tuple:
        sc, _, cand_obj, verdict = t
        df = re.sub(r"\s+", " ", _fold_mixed((cand_obj.item.description or "").strip().lower()))
        is_exact = 1 if df == q_clean_sort else 0
        is_prefix = 1 if (len(q_clean_sort) >= 4 and df.startswith(q_clean_sort)) else 0
        is_substr = 1 if (len(q_clean_sort) >= 5 and q_clean_sort in df) else 0
        plen = _prefix_match_len(df)
        v_rank = 2 if verdict == "match" else (1 if verdict != "conflict" else 0)
        u_ok = 1 if (not unit or _urf(cand_obj.item.unit, unit) is not None or (cand_obj.item.unit or "").strip().rstrip(".").lower() == unit.strip().rstrip(".").lower()) else 0
        return (
            -u_ok if sc >= 0.72 else 0,
            -round(sc, 4),
            -is_exact,
            -is_prefix,
            -is_substr,
            -v_rank,
            -plen,
            cand_obj.item.code,
        )

    final.sort(key=_final_sort_key)

    # Evidence dedupe: the same price may be restated as (a) a verbatim +
    # normalized sibling pair (``<code>n`` minted by the daily feed, same
    # tender position) or (b) an echo row re-anchored on another position
    # with identical wording and rate. Both count ONCE - otherwise the
    # top-10 is half clones and the median weights one tender twice.
    seen_keys: set[tuple] = set()
    deduped: list[tuple[float, str, _Candidate, str]] = []
    for entry in final:
        item = entry[2].item
        keys = _evidence_keys(item)
        if any(k in seen_keys for k in keys):
            continue
        seen_keys.update(keys)
        deduped.append(entry)
    final = deduped

    # Price-echo dedupe: the same price restated with different function
    # words or a qualifier ('проба на инсталация' / 'проба на климатична
    # инсталация' @242.00) is ONE observation, not five - left in, the
    # top-10 fills with clones and the median weights one source N times.
    # Same rate+unit is the fingerprint; near-identical content tokens
    # seal it. A different rate or unit is genuinely different evidence
    # and always survives.
    kept: list[tuple[float, str, _Candidate, str]] = []
    kept_sigs: list[tuple[float, str, frozenset]] = []
    for entry in final:
        item = entry[2].item
        rate = round(float(_candidate_rate(item)), 2)
        unit_n = re.sub(r"[\s.]", "", (item.unit or "").lower())
        unit_n = unit_n.replace("²", "2").replace("³", "3")
        toks = _desc_tokens(item.description)
        echo = False
        for krate, kunit, ktoks in kept_sigs:
            if rate != krate or unit_n != kunit:
                continue
            inter = len(toks & ktoks)
            if inter and (
                toks <= ktoks
                or ktoks <= toks
                or inter / len(toks | ktoks) >= _ECHO_JACCARD
            ):
                echo = True
                break
        if echo:
            continue
        kept.append(entry)
        kept_sigs.append((rate, unit_n, toks))
    final = kept

    if session is not None:
        from app.modules.cost_match.matcher import (
            _fold_unit_key as _fuk_cm,
            normalize_text as _nt_cm,
            normalize_unit as _nu_cm,
        )

        desc_unit_groups: dict[tuple[str, str, float | None], list[tuple[float, str, _Candidate, str]]] = {}
        desc_unit_order: list[tuple[str, str, float | None]] = []
        for entry in final:
            it_g = entry[2].item
            try:
                rate_key = round(float(_candidate_rate(it_g)), 2)
            except (TypeError, ValueError):
                rate_key = None
            du_key = (
                _nt_cm(it_g.description or "") or re.sub(r"[\s.,;:-]+", " ", _fold_mixed((it_g.description or "").strip().lower())),
                _nu_cm(it_g.unit) or _fuk_cm(it_g.unit or "") or re.sub(r"[\s.]", "", (it_g.unit or "").lower()).replace("²", "2").replace("³", "3"),
                rate_key,
            )
            if du_key not in desc_unit_groups:
                desc_unit_groups[du_key] = []
                desc_unit_order.append(du_key)
            desc_unit_groups[du_key].append(entry)
        final = [desc_unit_groups[du_key][0] for du_key in desc_unit_order]

    line_objects = _object_stems(q)
    q_work_main = _line_work(_head_text(q.lower()))
    q_sig = None
    try:
        from app.modules.cost_match.hash_lane import hash_lane_signature as _hl_sig_q
        q_sig = _hl_sig_q(q)
    except Exception:
        q_sig = None

    results = []
    for score, channel, cand, verdict in final[:top_k]:
        rate_val = cand.override_rate if cand.override_rate is not None else _candidate_rate(cand.item)
        factor = _urf(cand.item.unit, unit) if unit else Decimal(1)
        if factor is None and unit and (cand.item.unit or "").strip().rstrip(".").lower() == unit.strip().rstrip(".").lower():
            factor = Decimal(1)
        rate_lu = float(factor) * rate_val if factor is not None and rate_val else None
        row_stems = _desc_tokens(cand.item.description)
        distinct_line_objs: list[str] = []
        for lo in sorted(line_objects, key=len):
            if not any(_stem_close(lo, prev) for prev in distinct_line_objs):
                distinct_line_objs.append(lo)
        shared_distinct = {
            lo for lo in distinct_line_objs
            if lo in row_stems or any(_stem_close(lo, rs) for rs in row_stems)
        }
        sig_ok = _sig_agree(q_work_main, cand.item)
        object_agrees = not distinct_line_objs or bool(shared_distinct) or sig_ok
        strong_stems = (
            len(shared_distinct) >= 2
            or (bool(shared_distinct) and len(distinct_line_objs) == 1)
            or (sig_ok and len(shared_distinct) >= len(distinct_line_objs))
        )
        canonized = (
            (
                score >= _CANON_SCORE_FLOOR
                or (score >= _CANON_SPEC_FLOOR and verdict == "match")
                or (score >= _CANON_STEM_FLOOR and strong_stems)
            )
            and verdict != "conflict"
            and factor is not None
            and bool(rate_lu)
            and object_agrees
        )
        twin = (
            verdict != "conflict"
            and factor is not None
            and bool(rate_lu)
            and _is_identity_twin(q, q_sig, cand.item.description or "", (getattr(cand.item, "metadata_", None) or {}).get("hash_lane"))
        )
        results.append(
            _to_match_result(
                cand.item,
                score=score,
                channel=channel,
                spec_verdict=verdict,
                canonized=canonized,
                rate_line_unit=rate_lu,
                rate_override=rate_val,
                id_twin=twin,
            )
        )
    if session is not None:
        voters = [
            r for r in results
            if r.id_twin and r.spec_verdict != "conflict" and r.rate_line_unit
        ]
        if voters:
            voter_ids = {id(r) for r in voters}
            for r in results:
                if id(r) in voter_ids:
                    r.canonized = True
                elif getattr(r, "canonized", False):
                    r.canonized = False
    return results


# Two restated descriptions of the same priced item typically differ by
# a qualifier or two - 4/5 shared content tokens is echo territory.
_ECHO_JACCARD = 0.70

# Canon object-agreement gate: the КСС wrap-up/transport boilerplate stems
# every line repeats ('вкл. всички свързани с това разходи', натоварване/
# транспортиране/складиране на депо…) must not count as object evidence.
# Canonization asks whether the candidate names the same WORK OBJECT -
# 'съществуващ' on both sides is boilerplate, 'врат'/'шахт'/'осветител'
# against a 'знац' line is a different object and can never canonize.
_OBJ_GATE_STOP = frozenset(
    {
        "всич", "свърза", "свързан", "свързва", "това", "разход", "включителн",
        "вкл", "съществуващ", "натоварва", "натоварване", "транспортира",
        "разтоварва", "складира", "депо", "регламентиран", "материал",
        "изпълнение", "обекта", "трасето", "блок", "едноетажн", "едноетажнот",
        "двуетажн", "триетажн", "тяло", "тела", "система", "системи",
    }
)

# Verb/process boilerplate that is never object evidence in ANY inflection:
# _desc_tokens normalizes conjugations to one stem ('свързване' -> 'свързва'),
# so a stem-close pass over ONLY this subset blocks the whole verb class.
# Noun-family stop entries stay out of it: their stem cousins may be real
# objects ('систем' survives while surface 'системи' is exact-stopped), and
# fuzzing nouns is what dropped legitimate object stems.
_OBJ_GATE_MORPH = frozenset(
    {
        "всич", "свърза", "свързан", "свързва", "разход", "включителн",
        "вкл", "съществуващ", "натоварва", "натоварване", "транспортира",
        "разтоварва", "складира", "регламентиран", "изпълнение",
    }
)


@lru_cache(maxsize=131072)
def _object_stems(text: str) -> frozenset:
    """The line's object-bearing stems - content minus wrap-up boilerplate and bare numbers.

    Two-layer stop: exact surface minus for every stop entry (noun/context
    words included), then a stem-close pass over _OBJ_GATE_MORPH only - the
    operation-verb class whose inflections must all be refused ('свързване на
    X' phrases object-agreeing with any 'свързване' row regardless of object).
    """
    toks = _desc_tokens(text) - _OBJ_GATE_STOP
    return frozenset(
        s for s in toks
        if any(ch.isalpha() for ch in s)
        and not any(_stem_close(s, w) for w in _OBJ_GATE_MORPH)
    )


def _stem_close(a: str, b: str) -> bool:
    """Stem agreement with spelling slack.

    Real bills carry orthographic variants - 'оттоци'/'отток' is a
    truncation, 'водостоци'/'водосточни' an adjective split. Exact set
    membership refuses them all; a >=4-char shared prefix reaching
    within 2 chars of the shorter stem is the same inflection-class
    rule the norm library matcher applies.
    """
    if a == b:
        return True
    if abs(len(a) - len(b)) > 3:
        return False
    short = min(len(a), len(b))
    if short < 4:
        return False
    if {a, b} & {"тава"} and {a, b} & {"таван", "таванен", "таванн"}:
        return False
    if {a, b} & {"покрив", "покри"} and any(x.startswith("покрити") for x in (a, b)):
        return False
    if any(x.startswith("профилакт") for x in (a, b)) and not all(x.startswith("профилакт") for x in (a, b)):
        return False
    i = 0
    while i < short and a[i] == b[i]:
        i += 1
    if i == 4 and short >= 5:
        palatal = (
            {"к", "ц"},
            {"к", "ч"},
            {"г", "з"},
            {"г", "ж"},
            {"х", "с"},
            {"х", "ш"},
        )
        if {a[4], b[4]} not in palatal:
            return False
    return i >= max(4, short - 2)


def _stems_overlap(a: frozenset, b: frozenset) -> bool:
    """Any agreeing stem pair between two sets - exact or _stem_close."""
    if a & b:
        return True
    return any(_stem_close(x, y) for x in a for y in b)


# The fixed КСС wrap-up clause - 'натоварване, транспортиране,
# разтоварване и складиране на материалите на регламентирано депо за
# строителни отпадъци', 'съгласно изискванията на ТС' - ends nearly every
# demolition/excavation line. Its cargo words (отпадъци, депо, материали)
# are not the priced object: on both the line and the candidate side the
# fingerprint must stop reading there. Cut only when a marker follows
# real content - a line ABOUT transport ('ИЗВОЗВАНЕ ОТПАДЪЦИ') keeps it.
_WRAP_TAIL = re.compile(
    r"(натоварв|транспортир|разтоварв|складир|извозв|съгласно|\bвкл\b|включителн)"
)


@lru_cache(maxsize=131072)
def _head_text(text: str | None) -> str:
    """The description before the fixed КСС wrap-up clause starts.

    'ДЕМОНТАЖ НА … ЗА ПЪТНА ЧАСТ, ВКЛ. НАТОВАРВАНЕ, ТРАНСПОРТИРАНЕ …'
    scores and fingerprints as 'ДЕМОНТАЖ НА … ЗА ПЪТНА ЧАСТ' - the
    disposal tail is identical on every demolition line, so it can
    neither distinguish candidates nor name the priced object. A text
    whose FIRST content token is the marker ('ИЗВОЗВАНЕ ОТПАДЪЦИ') is
    about transport - nothing to cut.
    """
    from app.modules.cost_match.bulgarian import _ANCILLARY_DETAIL_RES, deabbreviate

    t = deabbreviate(text or "")
    for pat in _ANCILLARY_DETAIL_RES:
        t = pat.sub(" ", t)
    seen_content = False
    for m in re.finditer(r"\w+", t.lower()):
        tok = m.group(0)
        # Marker check BEFORE the nonhead skip - the wrap-up verbs are
        # themselves nonhead words, so skipping first would never cut.
        if seen_content and _WRAP_TAIL.match(tok):
            return t[: m.start()].rstrip(" ,;:.-–—")
        if tok in _BG_NONHEAD:
            continue
        seen_content = True
    return t.strip()


@lru_cache(maxsize=131072)
def _desc_tokens(text: str) -> frozenset:
    """Content-token fingerprint of a description for echo dedupe.

    Function words and generic work verbs (на/и/за, доставка/монтаж) are
    dropped via _BG_NONHEAD; what remains is what the row is actually
    about. Mixed-script tokens fold first, and every token reduces to
    its inflection-free stem so 'проба'/'проби' echo each other. The
    stemmer is asymmetric on -ова/-ови ('часова'→'часов' vs
    'часови'→'часо'), so a trailing 'в' clips off too - these are
    fingerprints, not display strings.
    """
    t = _fold_mixed((text or "").lower())
    out = set()
    for tok in re.findall(r"\w+", t):
        if out and _WRAP_TAIL.match(tok):
            break
        if tok in _BG_NONHEAD:
            continue
        stem = _head_stem(tok)
        if stem.endswith("ов") and len(stem) > 4:
            stem = stem[:-1]
        out.add(stem)
    return frozenset(out)


def _evidence_keys(item: CostItem) -> list[tuple]:
    """Identity keys for 'same evidence, restated' dedupe.

    Two key shapes: (desc, unit, rate) catches byte-identical echoes; a
    trailing-n code ('TND-…-0285n' - the feed's normalized variant of
    '…-0285') shares evidence with its base code on equal rate+unit.
    """
    code = (item.code or "").strip()
    unit = (item.unit or "").strip().lower()
    rate = _candidate_rate(item)
    norm_desc = re.sub(r"\s+", " ", (item.description or "").lower()).strip()
    keys: list[tuple] = [("d", norm_desc, unit, rate)]
    if code:
        # Feed variant suffix: '…-0285n' shares evidence with '…-0285'
        # (same tender position, restated). Both rows fold to one base key.
        m = re.match(r"^(.*\d)n$", code)
        keys.append(("c", m.group(1) if m else code, unit, rate))
    return keys


# ── Position-driven entry point ────────────────────────────────────────────


async def match_cwicr_for_position(
    session: AsyncSession,
    position_id: uuid.UUID,
    *,
    top_k: int = _DEFAULT_TOP_K,
    mode: str = "lexical",
    lang: str | None = None,
    region: str | None = None,
) -> list[MatchResult]:
    """Look up a :class:`Position` and run the matcher on its description.

    Returns an empty list if the position exists but has no description.
    Raises :class:`LookupError` if the position is not found - the router
    converts that into a 404.
    """
    # Local import to avoid a hard circular dep between costs ↔ boq.
    from app.modules.boq.models import Position

    pos = await session.get(Position, position_id)
    if pos is None:
        raise LookupError(f"Position {position_id} not found")

    return await match_cwicr_items(
        session,
        pos.description or "",
        unit=pos.unit or None,
        lang=lang,
        top_k=top_k,
        mode=mode,
        region=region,
    )


# ── Candidate loading ──────────────────────────────────────────────────────


# Posting lists fetched per token in the trigram phase: the intersection
# of a token's two rarest shingles is already near the full coverage set,
# so fetching more postings only buys stray false positives the ILIKE
# re-check would discard anyway.
_TRGM_POSTINGS_PER_TOKEN = 2


def _trgm_item_id(value):
    """Item id from the trgm sidecar, typed like the ORM's GUID processor.

    The corpus ids are deterministic hashes (``mpg-<sha256>``) since the
    set-identity migration, while legacy rows may carry canonical UUIDs.
    ``GUID.process_result_value`` already tolerates both - mirror it here
    instead of hard-casting, which crashed the suggestion pass on every
    hash-id posting.
    """
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return str(value)


async def _trgm_candidate_ids(
    session: AsyncSession,
    tokens: list[str],
) -> set | None:
    """Item ids covering enough of some token's shingles to be a hit.

    ``oe_costs_trgm`` (alembic ``v50_costs_trgm``) holds the shingles of
    ``lower(translate(description || '\\n' || code))`` per active item. A
    token is a substring of that folded text only if all of its trigrams
    appear in the item's set. Intersecting any *subset* of the token's
    posting lists therefore yields a superset of its true ``ILIKE '%tok%'``
    hits - the caller re-checks the surviving ids with the real
    predicates, keeping results identical to a full-table scan while the
    index does the narrowing.

    Per token only its rarest shingles are fetched: a zero-frequency
    shingle proves the token absent outright, and the two most selective
    postings bound the result to ~the true hit count plus scattered-shingle
    noise instead of the fat common-gram lists (' на ', ' пол') that every
    corpus row posts.

    Returns ``None`` when the index is unusable (empty/not yet backfilled),
    telling the caller to fall back to the unfiltered ILIKE scan.
    """
    if not tokens:
        return None
    per_token = [[t[i : i + 3] for i in range(len(t) - 2)] for t in tokens]
    grams = {g for t_grams in per_token for g in t_grams}
    if not grams:
        return None
    # Posting frequencies decide selectivity (which shingles to fetch),
    # not membership - read the materialized ``oe_costs_trgm_freq`` table
    # (refreshed on corpus-write waves) instead of counting ~1M posting
    # rows per query. Grams absent from the table are live-counted below:
    # a missing entry could mean a novel gram from a just-inserted row,
    # and treating it as zero would break the "provably absent" honesty.
    freq_stmt = (
        select(cost_item_trgm_freq.c.gram, cost_item_trgm_freq.c.n)
        .where(cost_item_trgm_freq.c.gram.in_(grams))
    )
    freq = {g: n for g, n in (await session.execute(freq_stmt)).all()}
    missing = grams - set(freq)
    if missing:
        live_stmt = (
            select(cost_item_trgm.c.gram, func.count())
            .where(cost_item_trgm.c.gram.in_(missing))
            .group_by(cost_item_trgm.c.gram)
        )
        freq.update({g: n for g, n in (await session.execute(live_stmt)).all()})
    if not freq:
        # No shingle matched anything. Distinguish "index empty" (fall back
        # to the scan) from "provably absent" (no item can contain any
        # token as a substring) with a one-row existence probe.
        probe = select(cost_item_trgm.c.item_id).limit(1)
        if (await session.execute(probe)).first() is None:
            return None
        return set()
    usable: list[list[str]] = []
    for t_grams in per_token:
        if any(g not in freq for g in t_grams):
            continue  # a missing shingle proves this token absent
        rarest = sorted(t_grams, key=lambda g: freq[g])[:_TRGM_POSTINGS_PER_TOKEN]
        usable.append(rarest)
    if not usable:
        return set()
    candidate_ids: set = set()
    # asyncpg binds at most 32767 args - a doubled corpus makes the union
    # of per-token supersets exceed that on ordinary lines ('доставка'
    # posts ~10k rows alone). Accumulate per-token intersections ordered
    # by posting rarity: a rare token's superset is already tight and
    # discriminative; ids recalled ONLY by fat tokens are the window-rank
    # noise the downstream ordering would cut anyway.
    _TRGM_ID_CAP = 24_000
    ranked = sorted(
        usable,
        key=lambda rarest: min(freq.get(g, 0) for g in rarest),
    )
    fat_singles: list[list[str]] = []
    cap_overflow = False
    for rarest in ranked:
        if len(rarest) == 1 and freq[rarest[0]] > _TRGM_ID_CAP:
            # A single shingle posting more than the cap cannot be
            # intersected - fetching it floods the wire for nothing.
            # Defer: if rarer tokens already recall, its contribution is
            # the noise the docstring above cuts anyway; if nothing else
            # recalls, returning None falls back to the honest full scan
            # instead of a truncated (incomplete) superset.
            fat_singles.append(rarest)
            continue
        # Intersect in the database: the wire carries only the small
        # shared hit-set, not each gram's full posting list (a fat gram
        # posts 100k+ rows - that was the multi-second cost).
        k = len(rarest)
        stmt = (
            select(cost_item_trgm.c.item_id)
            .where(cost_item_trgm.c.gram.in_(rarest))
            .group_by(cost_item_trgm.c.item_id)
            .having(func.count(func.distinct(cost_item_trgm.c.gram)) == k)
        )
        ids = {
            _trgm_item_id(item_id)
            for (item_id,) in (await session.execute(stmt)).all()
        }
        if len(candidate_ids) + len(ids) > _TRGM_ID_CAP:
            # The superset EXISTS but is too fat to fetch - this token is
            # unproven, NOT provably absent (a missing gram proves absence;
            # an overflow does not). A common word like 'монтаж' posts ~48k
            # rows - dropping it silently made a single-word browse query
            # report "0 rows" for a token present in a third of the corpus.
            cap_overflow = True
            continue
        candidate_ids.update(ids)
    if not candidate_ids and (fat_singles or cap_overflow):
        return None
    for rarest in fat_singles:
        stmt = (
            select(cost_item_trgm.c.item_id)
            .where(cost_item_trgm.c.gram == rarest[0])
            .limit(_TRGM_ID_CAP)
        )
        candidate_ids.update(
            _trgm_item_id(item_id)
            for (item_id,) in (await session.execute(stmt)).all()
        )
    return candidate_ids


def _line_work(text: str):
    """Work signature of the line (object/materials/operations) via the
    same catalog that tagged the corpus - never let a parse error break
    matching, it only forfeits the signature arm."""
    try:
        from app.modules.cost_match.work_catalog import canonical_work

        return canonical_work(text)
    except Exception:
        return None


def _sig_hit_clause(line_work):
    """SQL condition: the corpus row's STORED ``canonical_work`` agrees
    with the line's signature. Same work object, or an object-less row
    sharing the line's material + operation ('битумен разлив' rows tag
    object=null + bitumen + install - the same work a 'битумен грунд'
    line signs as primer+bitumen+prime/install). This is the
    vocabulary-independent recall arm: surface words that never made the
    catalog still bridge through the signature.

    Built as ``-> 'canonical_work' -> 'work'`` equality/containment so the
    arms ride ``ix_oe_costs_item_canon_obj`` (object btree) and
    ``ix_oe_costs_item_canon_work_gin`` (materials/operations containment)
    instead of seq-scanning JSON text with LIKE (the old form paid a full
    scan per scored line - it only felt free while the in-RAM corpus
    mirror short-circuited the lane). Element-equality semantics are
    identical to the retired ``LIKE '%"mat"%'`` on the JSON text.
    """
    if line_work is None:
        return None
    from sqlalchemy import cast as _cast
    from sqlalchemy.dialects.postgresql import JSONB as _pgJSONB

    work = CostItem.metadata_.op("->")("canonical_work").op("->")("work")

    def _cont(field: str, vals) -> Any:
        return or_(
            *(
                work.op("@>")(_cast(json.dumps({field: [v]}), _pgJSONB))
                for v in vals
            )
        )

    arms: list[Any] = []
    if line_work.object:
        arms.append(work.op("->>")("object") == line_work.object)
    if line_work.materials and line_work.operations:
        objless = func.coalesce(work.op("->>")("object"), "") == ""
        arms.append(
            and_(
                objless,
                _cont("materials", line_work.materials),
                _cont("operations", line_work.operations),
            )
        )
    elif line_work.materials and not line_work.object:
        # Vague line (no resolved object): any row sharing a material is
        # recall-worthy - scoring still decides.
        arms.append(_cont("materials", line_work.materials))
    return or_(*arms) if arms else None


def _sig_agree(line_work, item) -> bool:
    """Stored-signature agreement between line and candidate, symmetric
    with ``_sig_hit_clause``: equal objects, or an object-less side
    bridged by shared material (+ shared op when the LINE named its
    object - a named-object line asks the row to explain itself)."""
    if line_work is None:
        return False
    try:
        cw = (item.metadata_ or {}).get("canonical_work") or {}
        work = cw.get("work") or {}
    except AttributeError:
        return False
    cobj = work.get("object")
    cmats = set(work.get("materials") or ())
    cops = set(work.get("operations") or ())
    lmats = set(line_work.materials or ())
    lops = set(line_work.operations or ())
    if line_work.object and cobj:
        return line_work.object == cobj
    if not line_work.object:
        return bool(lmats & cmats)
    # line named its object, candidate did not: material AND operation
    return bool(lmats & cmats and lops & cops)


# RETIRED (2026-10-29): the in-memory corpus mirror (_MEM_CORPUS_CACHE +
# _load_candidates_mem) hydrated every active row as ORM + rebuilt a Python
# trigram posting index in RAM - ~2-3GB steady-state plus a full-table
# SELECT * rehydration on every stamp change. The SQL lane below is the
# designed replacement and is always on: ``oe_costs_trgm`` postings
# (v50, now actually backfilled + trigger-maintained) narrow the ILIKE
# window, and the signature arm is GIN-indexed containment
# (ix_oe_costs_item_canon_work_gin / ix_oe_costs_item_canon_obj).


async def _load_candidates(
    session: AsyncSession,
    query: str,
    *,
    region: str | None,
    source: str | None,
    cap: int,
) -> list[_Candidate]:
    """Pull a bounded candidate window via OR-ILIKE on description + code."""
    tokens = _query_tokens(query)
    base = select(CostItem).where(CostItem.is_active.is_(True))
    if region:
        from app.modules.costs.repository import region_scope_clause

        base = base.where(region_scope_clause(region))
    if source:
        base = base.where(CostItem.source == source)

    # C-collation safe: ILIKE folds ASCII only, so Cyrillic terms need the
    # translate-folded column and a Python-lowered pattern.
    from app.modules.costs.repository import _folded

    conditions: list[Any] = []
    hit_terms: list[Any] = []
    # Window-rank hits count only IDENTITY tokens - object stems and spec
    # discriminators. The КСС wrap-up tail ('вкл', 'всички', 'свързани',
    # 'това', 'разходи'…) is shared by every tender row, so counting it
    # let thousands of boilerplate hits outrank rows naming the actual
    # object and pushed them outside the cap.
    q_obj_stems = _object_stems(query)
    # Signature recall arm: rows whose stored canonical_work agrees with
    # the line's work signature are on-work evidence no surface token can
    # name ('битумен разлив' carries no 'грунд' gram - only the signature
    # bridges it). The arm joins both the OR conditions and the lead
    # ordering so signature rows survive the cap.
    line_work = _line_work(_head_text(query.lower()))
    sig_cond = _sig_hit_clause(line_work)

    def _is_identity(tok: str) -> bool:
        if any(ch.isdigit() for ch in tok) or "ф" in tok:
            return True  # spec discriminators (ф50, SN8, 15/25…)
        # stem-close so a deep-stem recall token ('сляган') counts for its
        # object family ('слягани' in the line fingerprint)
        return _stems_overlap(frozenset(_desc_tokens(tok)), q_obj_stems)

    for tok in tokens:
        if len(tok) < 3:
            continue
        pattern = f"%{tok.lower()}%"
        token_hit = or_(
            _folded(CostItem.description).ilike(pattern),
            _folded(CostItem.code).ilike(pattern),
        )
        conditions.append(token_hit)
        if _is_identity(tok):
            hit_terms.append(case((token_hit, 1), else_=0))
    if not hit_terms:
        # pure-boilerplate line - fall back to counting every token
        hit_terms = [case((c, 1), else_=0) for c in conditions]

    rows: list[CostItem] | None = None
    hits = None
    if conditions:
        gram_ids = await _trgm_candidate_ids(
            session, [t for t in tokens if len(t) >= 3]
        )
        if gram_ids is not None and gram_ids:
            # Fast path: the postings union is already the superset of all
            # token hits, so the rows it names can be re-checked in Python
            # (``pat in folded`` - the identical substring truth the ILIKE
            # arm ran per row in SQL) instead of paying a translate()+
            # pattern eval on every candidate row. Window ranking is the
            # same contract: literal head presence first, then distinct
            # identity-token hits, then id for determinism.
            base = base.where(CostItem.id.in_(gram_ids))
            pre_rows = list((await session.execute(base)).scalars().all())
            toks3 = [(t.lower(), _is_identity(t)) for t in tokens if len(t) >= 3]
            head = _head_token(tokens)
            hstem = (_head_stem(_fold_homoglyphs(head)) or "").lower() if head else ""
            ranked: list[tuple[int, int, Any]] = []
            for it in pre_rows:
                d = (it.description or "").lower()
                c = (it.code or "").lower()
                hitn = 0
                any_hit = False
                for tl, is_id in toks3:
                    if tl in d or tl in c:
                        any_hit = True
                        if is_id:
                            hitn += 1
                if any_hit:
                    ranked.append((1 if (hstem and hstem in d) else 0, hitn, it))
            ranked.sort(key=lambda t: (-t[0], -t[1], str(t[2].id)))
            rows = [it for _, _, it in ranked[:cap]]
        elif gram_ids is not None:
            # index live but no token shingles survived: either provably
            # absent (empty set) or deferred to the signature lane
            if not gram_ids and sig_cond is None:
                return []
            base = base.where(sig_cond)
            stmt = base.limit(cap)
            rows = list((await session.execute(stmt)).scalars().all())
        else:
            base = base.where(or_(*conditions))
            # Rank the window before the cap: a fat token ('доставка' ~4k
            # rows, 'and' -> every 'legrAND' row) floods the LIMIT with an
            # arbitrary slice while rows matching more distinct tokens
            # sit outside it. Ordering by distinct-token hits keeps the
            # best-overlap rows in the window; the final fuzzy score
            # still decides the ranking.
            hits = hit_terms[0]
            for term in hit_terms[1:]:
                hits = hits + term
            # Window ordering, literal head presence first, then identity
            # hits: a row naming the priced object once is worth more than
            # a row hitting three modifier tokens ('скоби за водосточни
            # тръби' — the скоби rows must survive the cap even when
            # hundreds of тръби rows flood it).
            head = _head_token(tokens)
            order: list[Any] = []
            if head:
                hstem = _head_stem(_fold_homoglyphs(head))
                order.append(
                    case(
                        (_folded(CostItem.description).ilike(f"%{hstem}%"), 1),
                        else_=0,
                    ).desc()
                )
            order.extend((hits.desc(), CostItem.id))
            base = base.order_by(*order)
    # If no usable tokens (single-char query, etc.) we still do a bounded
    # scan rather than returning empty - caller may still want a unit-only
    # filter to surface something.

    if rows is None:
        stmt = base.limit(cap)
        result = await session.execute(stmt)
        rows = list(result.scalars().all())

    # Signature lane, uncapped-by-token-window: rows whose stored
    # canonical_work agrees with the line's signature are on-work evidence
    # that vocabulary alone cannot name ('битумен разлив' shares no gram
    # with 'битумен грунд'). The token cap exists to bound a fat OR; the
    # signature clause is already selective, so its rows append wholesale
    # (bounded defensively) and let the scorer decide.
    if sig_cond is not None and rows:
        seen = {r.id for r in rows}
        sig_stmt = select(CostItem).where(
            CostItem.is_active.is_(True),
            sig_cond,
            ~CostItem.id.in_(seen),
        )
        if hits is not None:
            sig_stmt = sig_stmt.order_by(hits.desc(), CostItem.id)
        else:
            sig_stmt = sig_stmt.order_by(CostItem.id)
        sig_stmt = sig_stmt.limit(600)
        if region:
            from app.modules.costs.repository import region_scope_clause

            sig_stmt = sig_stmt.where(region_scope_clause(region))
        if source:
            sig_stmt = sig_stmt.where(CostItem.source == source)
        extra = (await session.execute(sig_stmt)).scalars().all()
        rows.extend(extra)
    elif sig_cond is not None:
        # token lane empty (no grams at all): signature rows are the whole
        # answer, still bounded.
        sig_stmt = (
            select(CostItem)
            .where(CostItem.is_active.is_(True), sig_cond)
            .order_by(CostItem.id)
            .limit(cap)
        )
        rows = list((await session.execute(sig_stmt)).scalars().all())

    return [_Candidate(item=r) for r in rows]


# Bulgarian possessive-adjective endings worth a stem probe. BOQ writers
# inflect the material (``латексова боя``, ``циментова замазка``,
# ``армирана мазилка``) while the corpus tends to store the noun
# (``латекс``, ``цимент``) or the process (``армиране``). A full stemmer
# would fold unrelated words together (``стена``/``стенен`` is fine but
# ``боя``-family and short roots explode false positives), so the list is
# deliberately just the endings where the stripped stem is still the
# material/process root: noun-form adjectives (-ов*) and the two participle
# families (-ан*/-ен*). Stems of <4 chars are refused (``подова`` ->
# ``под`` is rejected; ``%под%`` would flood the prefilter).
_BG_ADJ_SUFFIXES = ("ова", "ово", "ови", "ена", "ено", "ени", "ана", "ано", "ани")

# Diameter glyphs all meaning ф: Latin ø/Ø, math empty-set ∅ (CAD paste),
# ASCII d, Cyrillic д. ``\w`` tokenization deletes them outright ("∅25"
# dies to a len-2 "25"), so the spec token vanishes from recall - that is
# exactly how "Тръба PP-R ∅25" returned circulation pumps.
_DIA_TOKEN_RE = re.compile(r"[øф∅dд]\s*=?\s*(\d+(?:[.,]\d+)?)")
# Hyphenated material codes split under \w+ into sub-3 fragments
# ("PP-R"→"pp"+"r" - both dropped, the material evaporates). Emit the
# verbatim hyphen form and the collapsed one ("ppr").
_HYPHEN_TOKEN_RE = re.compile(r"\w+(?:-\w+)+")

# Tokens that can never be the priced object: work verbs, prepositions,
# generic adjectives. The FIRST remaining token is the line's head noun -
# "скоби за водосточни тръби" prices скоби, not тръби.
_BG_NONHEAD = frozenset(
    {
        "доставка", "доставяне", "монтаж", "монтиране", "полагане",
        "изработка", "направа", "демонтаж", "демонтиране", "подмяна", "отстраняване",
        "отвеждане", "поставяне", "изпълнение", "ремонт", "почистване",
        "разрушаване", "разваляне", "разкъртване", "разчукване", "премахване",
        "къртене", "разбиване", "събаряне", "фрезоване", "механизирано",
        "изкоп", "засипване", "навиване", "окабеляване",
        "натоварване", "транспортиране", "разтоварване", "складиране",
        "извозване",
        "за", "на", "от", "и", "с", "в", "по", "към", "до", "без",
        "при", "включително", "вкл", "нова", "ново", "нови", "нов",
        "стара", "старо", "стари", "стар", "сглобяем", "несглобяем",
        "вид", "тип", "комплект", "к-т", "бр", "под",
    }
)

# Score multipliers for object-class and scope misses. A candidate that
# never names the priced object (pipes offered for a clamps line) is not
# merely worse - it is a different thing; 0.35 drops a token-overlap 70%
# to an honest ~25%, below the canon floor and out of the operator's way.
_HEAD_MISS_FACTOR = 0.35

# Existing-object scope gate. 'съществуващ' survives tokenization but is
# excluded from object stems - here it is THE signal: a removal/
# maintenance line on EXISTING objects ('почистване на съществуващи
# бетонови тръби') must not price new-supply rows ('доставка и полагане
# на PP тръби' scores 79% on тръб alone). The narrow form - existing +
# removal op on the line, supply op without existing on the candidate -
# avoids the reverted blanket supply demote: material lines and new-work
# lines never carry the 'съществуващ'+removal pair, so their evidence is
# untouched, and bare material rows (no verb at all) stay visible.
_SCOPE_EXISTING_RE = re.compile(r"съществуващ|същ\.")
_SCOPE_REMOVE_RE = re.compile(
    r"демонтаж|демонтир|почистван|разрушаван|развалян|премахван|отстраняван|"
    r"къртен|разкъртван|разчукв|разбиван|събарян|фрезован|очукван|"
    r"изкърпван|отпушаван|събор"
)
_SCOPE_SUPPLY_RE = re.compile(
    r"(?<![\w])(?:доставка|доставяне|полагане|монтаж|монтиран|направа|"
    r"изработка|изграждане|поставяне|вграждане|прокопаван)"
)  # 'монтаж' must not match inside 'демонтаж' - removal is not supply
# Work-vs-material: the line is a WORK ('направа битумен грунд в два
# пласта') but pricelist rows name only the material ('Грунд', 'Битумен
# грунд' - no work verb). Material price is not work price; demote such
# rows, never hide them. The guard is one-directional: 'доставка' alone
# does NOT count as execution, so a 'Доставка на цимент' line keeps its
# bare-material evidence at full rank.
_SCOPE_EXEC_RE = re.compile(
    r"полагане|полаган|монтаж|монтиран|направа|изработка|изграждане|"
    r"вграждане|поставяне|ремонт|изпълнение|демонтаж|демонтиран|"
    r"почистван|разрушаван|развалян|премахван|отстраняван|къртен|разкъртван|"
    r"разчукв|разбиван|събарян|фрезован|очукван|"
    r"изкърпван|отпушаван|събор|изкоп|засипване|навиване|окабеляване|"
    r"прокопаван"
)
_SCOPE_ANYWORK_RE = re.compile(
    _SCOPE_EXEC_RE.pattern + r"|доставка|доставяне|натоварване|"
    r"транспортиране|разтоварване|складиране|извозване"
)
# NOTE: a supply-scope demote (material-only line vs доставка+монтаж
# candidate) was tried and reverted - the corpus's honest price rows mostly
# carry work verbs, so the demote suppressed exactly the evidence a
# material line needs. Scope mismatch stays visible via spec_verdict and
# the composite gate in cost_match, not via score surgery here.


# Latin→Cyrillic lookalikes: Excel/CAD pastes constantly mix scripts
# ('Kонтакт' with a Latin K). A mixed-script token is a Bulgarian word
# with a stray glyph - fold it or every check downstream misfires.
_HOMOGLYPH = str.maketrans(
    {"a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х",
     "y": "у", "k": "к", "m": "м", "t": "т", "h": "н"}
)


def _fold_homoglyphs(s: str) -> str:
    return s.translate(_HOMOGLYPH)


# Invisible unicode padding pasted into tender files (word joiners,
# zero-width spaces, soft hyphens) splits \w+ tokens mid-word and makes
# verbatim rows unmatchable - 'ЛЕНТА УПЛЪТНИТЕЛНА ЗА ГИПСОКАРТОН' with
# embedded \u2060s never produces the stem 'уплътнителн'. Strip the Cf
# class before any tokenization.
_FORMAT_CHARS = dict.fromkeys(
    [0x00AD] + list(range(0x200B, 0x2010)) + [0x202F, 0x205F, 0x2060, 0xFEFF],
    None,
)


@lru_cache(maxsize=131072)
def _fold_mixed(s: str) -> str:
    """Fold homoglyphs ONLY inside mixed-script tokens.

    A pure-Latin token ('ip21', 'pp-r', 'concrete') keeps its glyphs -
    folding it would mangle spec regexes that expect Latin ('ip21' →
    'iр21' breaks _SPEC_IP_RE). A mixed token ('Kонтакт') is a BG word
    with a stray Latin glyph and folds whole.
    """
    s = s.translate(_FORMAT_CHARS)
    def _f(m: re.Match) -> str:
        tok = m.group(0)
        if re.search(r"[a-z]", tok) and re.search(r"[а-яёіїєґ]", tok):
            return _fold_homoglyphs(tok)
        return tok
    return re.sub(r"\w+", _f, s)


_WORK_DEFS = Path(__file__).resolve().parent.parent / "cost_match" / "work_definitions_bg.json"


@lru_cache(maxsize=1)
def _object_patterns() -> tuple[re.Pattern, ...]:
    """Compiled object-family regexes from work_definitions_bg.json."""
    try:
        data = json.loads(_WORK_DEFS.read_text(encoding="utf-8"))
    except OSError:
        return ()
    return tuple(
        re.compile(p, re.IGNORECASE)
        for fam in data.get("families", [])
        for p in fam.get("object_patterns", [])
    )


@lru_cache(maxsize=4096)
def _is_object_token(tok: str) -> bool:
    return any(p.search(tok) for p in _object_patterns())


_REL_PREPOSITIONS = frozenset(
    {"под", "над", "около", "към", "между", "при", "върху", "срещу", "с", "със"}
)


def _head_token(tokens: list[str]) -> str | None:
    """First content token - the priced object's noun in a BG bill line.

    Prefer a token naming a known object family ('кутия' in
    'комбинирана кутия' - not the adjective 'комбинирана', or every
    'комбинирана люлка/скара/касета' in the corpus passes the head
    check). Stops at relational prepositions ('под'/'над'/'около'...) once
    content has appeared so 'пясъчна подложка под тръби' heads on
    'подложка', never on 'тръби'. Falls back to the first non-adjective
    content token (or first content token) when the line names no known family.
    """
    pre_rel: list[str] = []
    for t in tokens:
        if pre_rel and t in _REL_PREPOSITIONS:
            break
        if t not in _BG_NONHEAD and not any(ch.isdigit() for ch in t) and _desc_tokens(t):
            pre_rel.append(t)
    content = pre_rel or [
        t
        for t in tokens
        if t not in _BG_NONHEAD and not any(ch.isdigit() for ch in t) and _desc_tokens(t)
    ]
    for t in content:
        if _is_object_token(t):
            return t
    for t in content:
        if not t.endswith(_BG_ADJ_SUFFIXES) and not t.endswith(("на", "но", "ни", "ен")):
            return t
    return content[0] if content else None


def _head_stem(tok: str) -> str:
    """Inflection-free stem of the head noun ('скоби'→'скоб', 'тръба'→'тръб').

    One ending only, conservative: ``%скоб%`` catches скоба/скоби/скобите
    without folding unrelated words. Refuses to stem below 4 chars.
    """
    for suf in (
        "ята", "ите", "ете", "те", "та", "ти", "ве", "ви", "ни",
        "на", "не", "ки", "ка", "ке", "ци", "и", "а", "е", "о", "я",
    ):
        if tok.endswith(suf) and len(tok) - len(suf) >= 4:
            return tok[: -len(suf)]
    return tok


def _query_tokens(query: str) -> list[str]:
    """Split a query into lower-case alphanumeric tokens, dedup, len>=3.

    Adjective stems are appended after the surface forms: ``латексова``
    also emits ``латекс`` so the OR-ILIKE prefilter reaches noun-form
    corpus rows. Diameter specs emit every glyph spelling (ф25, ø25,
    ∅25, d25 …) because the corpus stores whichever one the writer used;
    hyphenated codes emit both verbatim and collapsed forms; the head
    noun emits its inflection-free stem. These exist purely to widen the
    candidate pool - lexical and semantic scoring still run on the
    original description.
    """
    # ``\w`` is Unicode-aware: ``[a-z0-9]`` dropped every Cyrillic word and a
    # Bulgarian query tokenized to its digits alone.
    raw = [t for t in re.findall(r"\w+", query.lower()) if len(t) >= 3]
    seen: set[str] = set()
    out: list[str] = []
    for t in raw:
        if t not in seen:
            seen.add(t)
            out.append(t)
        # Mixed-script token ('Kонтакт'): emit the cyrillic-folded twin so
        # a stray Latin glyph can't hide the word from the corpus. Pure
        # Latin tokens stay untouched - 'concrete' is not cyrillic text.
        if re.search(r"[a-z]", t) and re.search(r"[а-яёіїєґ]", t):
            ft = _fold_homoglyphs(t)
            if ft != t and ft not in seen and len(ft) >= 3:
                seen.add(ft)
                out.append(ft)
    for t in list(out):
        for suffix in _BG_ADJ_SUFFIXES:
            if t.endswith(suffix) and len(t) - len(suffix) >= 4:
                stem = t[: -len(suffix)]
                if stem not in seen:
                    seen.add(stem)
                    out.append(stem)
                break
    # Deep stem per content token: 'слягания' and 'слягане' share no
    # substring, but share root 'сляган' - ILIKE on the deep stem folds
    # inflection classes the surface token can never recall. Content
    # tokens only (a stem exists): boilerplate roots ('всич', 'свърз')
    # would just flood the window.
    for t in list(out):
        if len(t) < 6 or not _object_stems(t):
            continue
        s = t
        while True:
            nxt = _head_stem(s)
            if nxt == s or len(nxt) < 4:
                break
            s = nxt
            if s not in seen:
                seen.add(s)
                out.append(s)

    q_lower = query.lower()
    # Diameter: every spelling convention as its own recall token.
    for m in _DIA_TOKEN_RE.finditer(q_lower):
        n = m.group(1).replace(",", ".")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        for v in (
            f"ф{n}", f"ф {n}", f"ø{n}", f"ø {n}",
            f"∅{n}", f"d{n}", f"{n}мм", f"{n}mm",
        ):
            if len(v) >= 3 and v not in seen:
                seen.add(v)
                out.append(v)
    # Hyphenated codes: verbatim + collapsed (PP-R -> pp-r, ppr).
    for m in _HYPHEN_TOKEN_RE.finditer(q_lower):
        for v in (m.group(0), m.group(0).replace("-", "")):
            if len(v) >= 3 and v not in seen:
                seen.add(v)
                out.append(v)
    # Head noun: emit the inflection-free stem so plural/singular corpus
    # spellings all recall ('скоби' line reaches 'скоба' rows).
    head = _head_token(out)
    if head:
        stem = _head_stem(head)
        if len(stem) >= 4 and stem not in seen:
            seen.add(stem)
            out.append(stem)
    return out


# ── Lexical scoring ────────────────────────────────────────────────────────


def _score_lexical(
    candidates: list[_Candidate],
    *,
    query: str,
    unit: str | None,
    lang: str | None,
) -> list[_Candidate]:
    """Compute ``cand.lexical`` (0..1) for every candidate.

    Uses :func:`rapidfuzz.fuzz.token_set_ratio` against the candidate's
    description (and any localized description in the request lang). The
    raw 0..100 ratio is normalized to 0..1, then we apply small additive
    bonuses for unit-of-measure match and lang-key presence - both
    capped so the final score never exceeds 1.0.
    """
    try:
        from rapidfuzz import fuzz
    except ImportError:  # pragma: no cover - rapidfuzz is a base dep
        # Without rapidfuzz we have no lexical signal at all. Be honest
        # about it: return zero scores rather than fabricating values.
        for c in candidates:
            c.lexical = 0.0
        return candidates

    q = query.strip().lower()
    unit_norm = (unit or "").strip().lower() or None
    lang_norm = (lang or "").strip().lower() or None

    # Priced-object + scope agreement, computed once: the head noun's stem
    # must appear in the candidate description (word-start prefix match so
    # 'скоб' sees скоба/скоби but not и**скоб**и embedded inside a longer
    # word), and a material-only line prefers material-only rows.
    # Score the head of the line: the КСС wrap-up tail ('вкл. натоварване
    # … депо за строителни отпадъци') is identical scope boilerplate on
    # every demolition line - inside token_set_ratio it outscored real
    # object words and parked депо/отпадъци rows above the priced object.
    q_scored = _head_text(q)
    q_tokens = _query_tokens(q_scored)
    q_head_raw = _head_token(q_tokens)
    # Fold the head only when it carries Cyrillic at all - a pure-Latin
    # head ('concrete') must not be mangled into lookalike glyphs.
    q_head = (
        _fold_homoglyphs(q_head_raw)
        if q_head_raw and re.search(r"[а-яёіїєґ]", q_head_raw)
        else q_head_raw
    )
    q_hstem = _head_stem(q_head) if q_head else None
    q_head_re = (
        re.compile(rf"(?<![\w]){re.escape(q_hstem)}") if q_hstem else None
    )
    # Object fingerprint of the line, wrap-up tail cut: 'натоварване/
    # транспортиране… депо за строителни отпадъци' is scope boilerplate
    # every demolition line repeats - a candidate matching ONLY those
    # tokens is a different work priced by accident, not a near miss.
    q_objs = _object_stems(q)
    # The line's work signature, computed once: candidates whose stored
    # canonical_work agrees are on-work regardless of surface wording -
    # that forgives head-miss and object-miss demotes the way a catalog
    # vocabulary bridge would ('битумен разлив' IS 'битумен грунд').
    q_work = _line_work(q_scored)
    q_lops = set(q_work.operations) if q_work and q_work.operations else set()
    # Line stem fingerprint for the stem-folded ratio below.
    q_stems = sorted(_desc_tokens(q_scored))
    q_stem_str = " ".join(q_stems)
    # Existing-object / removal scope: line demolishes/removes objects
    q_remove = bool(_SCOPE_REMOVE_RE.search(q_scored) and not _SCOPE_SUPPLY_RE.search(q_scored))
    q_scope_existing = bool(
        _SCOPE_EXISTING_RE.search(q) and _SCOPE_REMOVE_RE.search(q)
    )
    # Execution line: the line prices a work, not a purchase
    q_exec = bool(_SCOPE_EXEC_RE.search(q))

    for c in candidates:
        item = c.item
        # Best ratio over: primary description + any localized variants.
        descs = [item.description or ""]
        if isinstance(item.descriptions, dict):
            for v in item.descriptions.values():
                if isinstance(v, str) and v:
                    descs.append(v)
        # Token-set-ratio is order-insensitive and tolerant of extra
        # words on either side - exactly the right shape for matching
        # short BOQ descriptions against verbose CWICR rate descriptions.
        best = 0.0
        for d in descs:
            r = float(fuzz.token_set_ratio(q_scored, _head_text(d.lower())))
            if r > best:
                best = r
        # Stem-folded ratio: inflection splits ('покрив'/'покривни') and
        # boilerplate noise dilute the raw-token ratio on true relatives
        # ('ВОРОНКИ ПОКРИВ БИТУМНА ХИДРОИЗОЛАЦИЯ' vs 'хидроизолация около
        # покривни воронки'). Stems fold via _stem_close so a row naming
        # the same objects in different inflections scores like a match;
        # wrong-object rows have no stems to fold onto and stay low.
        if q_stem_str:
            for d in descs:
                if not d:
                    continue
                d_stems = _desc_tokens(d)
                if not d_stems:
                    continue
                folded = {
                    next((qs for qs in q_stems if _stem_close(qs, ds)), ds)
                    for ds in d_stems
                }
                # Capped just under 100 so unit/lang bonuses keep
                # headroom to differentiate otherwise-identical rows.
                sr = min(float(fuzz.token_set_ratio(q_stem_str, " ".join(sorted(folded)))), 99.0)
                if sr > best:
                    best = sr
        # Also score against the code so codes like "C30/37" still win
        # when the user types "c30 37". Capped lower than description
        # because codes are sparse signal.
        code_ratio = float(fuzz.token_set_ratio(q, (item.code or "").lower())) * 0.6
        raw = max(best, code_ratio) / 100.0  # Normalize 0..1.

        bonus = 0.0
        if unit_norm and (
            (item.unit or "").strip().lower() == unit_norm
            or re.sub(r"[\s.]", "", (item.unit or "").lower()).replace("²", "2").replace("³", "3")
            == re.sub(r"[\s.]", "", unit_norm).replace("²", "2").replace("³", "3")
        ):
            bonus += _UNIT_BONUS
        if lang_norm and isinstance(item.descriptions, dict):
            if lang_norm in {k.lower() for k in item.descriptions if isinstance(k, str)}:
                bonus += _LANG_BONUS

        c.lexical = max(0.0, min(1.0, raw + bonus))

        # Object-class miss: candidate never names the priced object
        # (tръби offered for a скоби line). token_set_ratio can't see it;
        # the stem check can. A one-char typo in the head ('concrte' for
        # 'concrete') must NOT demote - fall back to a per-word fuzzy
        # check before punishing.
        sig_ok = _sig_agree(q_work, item)
        if q_head_re is not None and q_head is not None:
            # Per-token fold only - an unconditional _fold_homoglyphs maps
            # Latin lookalikes to Cyrillic, mangling pure-Latin product
            # names ('OLIMPYC HALF RACK' -> 'оliмрус наlf rаск') so the
            # head stem can never match its own verbatim row. _fold_mixed
            # normalizes stray-glyph tokens and leaves pure-Latin intact.
            # Check _head_text(d) so an object mentioned only inside a
            # candidate's ', вкл. пясъчна подложка' inclusion tail cannot
            # pass as the candidate's main priced object.
            haystack = _fold_mixed(" ".join(_head_text(d).lower() for d in descs if d))
            if (
                not sig_ok
                and not q_head_re.search(haystack)
                and not any(
                    fuzz.ratio(w, q_head) >= 87 for w in haystack.split()
                )
            ):
                c.lexical *= _HEAD_MISS_FACTOR
        # Object-class miss at the fingerprint level: the head check only
        # sees ONE token - a line headed by a generic word ('демонтаж' is
        # nonhead, but 'системи' alone is thin) still floods with rows
        # sharing just the wrap-up tail. No shared object stem at all =
        # different object entirely; same 0.35 penalty as the head miss.
        # Stems agree fuzzily - 'оттоци' in the line vs 'отток' in the
        # candidate is one work, not a miss.
        if q_objs and not sig_ok and not any(
            _stems_overlap(q_objs, _object_stems(d)) for d in descs if d
        ):
            c.lexical *= _HEAD_MISS_FACTOR
        # Scope miss: line maintains/demolishes EXISTING objects, the
        # candidate supplies+installs NEW ones - 'доставка и полагане на
        # PP тръби' is not evidence for 'почистване на съществуващи тръби'.
        c_remove = any(
            _SCOPE_REMOVE_RE.search(_head_text(d.lower()))
            and not _SCOPE_SUPPLY_RE.search(_head_text(d.lower()))
            for d in descs
            if d
        )
        if q_remove != c_remove:
            c.lexical *= _HEAD_MISS_FACTOR
        elif q_scope_existing:
            scope_hay = " ".join(d.lower() for d in descs if d)
            if (
                _SCOPE_SUPPLY_RE.search(scope_hay)
                and not _SCOPE_EXISTING_RE.search(scope_hay)
            ):
                c.lexical *= _HEAD_MISS_FACTOR
        # Work line vs bare-material row: 'направа битумен грунд' prices
        # a work; 'Грунд' prices the material. The row stays visible but
        # can't outrank a work-priced candidate.
        if (
            q_exec
            and getattr(item, "source", "") != "won_or_filed_tender"
            and not any(_SCOPE_ANYWORK_RE.search(d.lower()) for d in descs if d)
        ):
            c.lexical *= _HEAD_MISS_FACTOR
        if q_exec and re.search(r"\bдоставк\w*", q_scored):
            if any(
                _SCOPE_EXEC_RE.search(_head_text(d.lower()))
                and not re.search(r"\bдоставк\w*", d.lower())
                for d in descs
                if d
            ):
                c.lexical *= _HEAD_MISS_FACTOR
        # Operation-family mismatch: both signatures name operations and
        # share none - 'извозване на депо' (transport) is not evidence
        # for 'разриване на депо' (spread) even though 'депо' stems
        # overlap. Untagged/object-less rows are untouched.
        if q_lops:
            try:
                c_ops = set(
                    ((item.metadata_ or {}).get("canonical_work") or {})
                    .get("work", {}).get("operations") or ()
                )
            except AttributeError:
                c_ops = set()
            if c_ops and not q_lops & c_ops:
                c.lexical *= _HEAD_MISS_FACTOR

    return candidates


# ── Semantic scoring (optional) ────────────────────────────────────────────


async def _score_semantic(candidates: list[_Candidate], *, query: str) -> bool:
    """Populate ``cand.semantic`` via the configured text embedder.

    The encode runs in a worker thread (``asyncio.to_thread``): a
    ~400-candidate BGE batch burns multiple CPU seconds and running it
    inline would freeze the whole event loop for the duration - every
    concurrent request stalls behind one copilot grounding.

    Returns ``True`` if semantic scoring succeeded, ``False`` if any
    optional dependency is missing or the call fails. On failure, we
    leave ``cand.semantic`` at 0.0 - callers in lexical/hybrid mode
    will simply use the lexical channel.
    """
    global _warned_missing_semantic_deps

    try:
        encoder = _load_sentence_encoder()
    except _SemanticDepsMissing as exc:
        if not _warned_missing_semantic_deps:
            # What this path wants is sentence-transformers, which the desktop
            # lock resolves through [semantic-encoder], so a bundle reaching
            # here is damaged rather than lean: the repair wording, not
            # DESKTOP_NO_EXTRA.
            from app.core.self_upgrade import repair_hint  # noqa: PLC0415

            logger.warning(
                "CWICR matcher: semantic mode requested but optional deps missing (%s) - falling back to lexical. %s",
                exc,
                repair_hint("Install the [semantic] extra to enable."),
            )
            _warned_missing_semantic_deps = True
        return False
    except Exception:  # pragma: no cover - defensive
        logger.exception("CWICR matcher: semantic encoder failed to load")
        return False

    try:
        # One batch: query vector first, then all candidate descriptions.
        descs = [(c.item.description or "") for c in candidates]
        if not any(descs):
            return False
        # ``encode_texts_cached_async`` serves each unique (model, text)
        # pair once from the persistent rerank cache, encoding only misses -
        # a ~1000-candidate batch drops from ~100s of CPU-bound encoding to
        # a ~ms sqlite fetch once the corpus texts are warm. Plain
        # ``encode_texts_async`` stays as the fallback when the cached
        # variant isn't importable. A non-vector encoder (test doubles, the
        # bare SentenceTransformer fallback) still goes through a thread so
        # the event loop is never blocked by the CPU-bound batch.
        try:
            from app.core.vector import encode_texts as _vec_sync
            from app.core.vector import encode_texts_async as _vec_async
            from app.core.vector import encode_texts_cached_async as _vec_cached_async
        except Exception:  # pragma: no cover - vector module always present in prod
            _vec_sync = None
            _vec_async = None
            _vec_cached_async = None
        if _vec_cached_async is not None and encoder is _vec_sync:
            vecs = await _vec_cached_async([query, *descs])
        elif _vec_async is not None and encoder is _vec_sync:
            vecs = await _vec_async([query, *descs])
        else:
            import asyncio

            vecs = await asyncio.to_thread(encoder, [query, *descs])
        q_vec, d_vecs = vecs[0], vecs[1:]
        for c, d_vec in zip(candidates, d_vecs, strict=True):
            sim = _cosine(q_vec, d_vec)
            # cosine on normalized embeddings ∈ [-1, 1]; clamp to [0,1]
            # since negative similarity is uninformative for ranking.
            c.semantic = max(0.0, min(1.0, sim))
    except Exception:  # pragma: no cover - defensive
        logger.exception("CWICR matcher: semantic scoring failed")
        return False
    return True


def _load_sentence_encoder() -> Any:
    """Lazily build a callable ``texts -> list[list[float]]`` encoder.

    Tries (in order):
      1. The shared :func:`app.core.vector.encode_texts` helper if it's
         available - that's the production path because it reuses the
         already-warmed model and respects deployment-side configuration.
      2. ``sentence_transformers.SentenceTransformer`` directly - only
         used when ``app.core.vector`` doesn't expose the helper, e.g.
         in an isolated unit test.

    Raises :class:`_SemanticDepsMissing` when neither path is reachable.
    """
    # Path 1 - production helper.
    try:
        from app.core.vector import encode_texts
    except Exception:
        encode_texts = None  # type: ignore[assignment]

    if callable(encode_texts):
        return encode_texts

    # Path 2 - direct sentence-transformers.
    try:
        from sentence_transformers import SentenceTransformer  # noqa: F401
    except ImportError as exc:
        raise _SemanticDepsMissing(f"sentence_transformers unavailable: {exc}") from exc

    try:
        import qdrant_client  # noqa: F401  (kept as a marker dep)
    except ImportError as exc:
        # qdrant_client is logically optional for pure local encoding,
        # but the spec requires both to be present before we trust the
        # semantic channel.
        raise _SemanticDepsMissing(f"qdrant_client unavailable: {exc}") from exc

    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")

    def _encode(texts: list[str]) -> list[list[float]]:
        return model.encode(texts, convert_to_numpy=True, show_progress_bar=False).tolist()

    return _encode


def _cosine(a: list[float] | Any, b: list[float] | Any) -> float:
    """Cosine similarity between two equal-length vectors. NumPy-free."""
    # Allow ndarray / list - cast both sides to list-of-floats.
    av = list(a) if not hasattr(a, "tolist") else a.tolist()
    bv = list(b) if not hasattr(b, "tolist") else b.tolist()
    if len(av) != len(bv) or not av:
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(av, bv, strict=True):
        x = float(x)
        y = float(y)
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return float(dot / ((na**0.5) * (nb**0.5)))


# ── Result construction ────────────────────────────────────────────────────


_SPEC_MAP_MEMO: dict = {}
_SPEC_MAP_MEMO_MAX = 262144


def _candidate_spec_map(item: CostItem) -> dict[str, set[str]]:
    """Spec values declared by the candidate across all description variants."""
    descs = getattr(item, "descriptions", None)
    content_key = (
        getattr(item, "description", "") or "",
        tuple(sorted(v for v in descs.values() if isinstance(v, str))) if isinstance(descs, dict) else (),
    )
    key = getattr(item, "id", None)
    if key is not None:
        hit = _SPEC_MAP_MEMO.get(key)
        if hit is not None and hit[0] == content_key:
            return hit[1]
    merged: dict[str, set[str]] = {}
    texts = [content_key[0], *content_key[1]]
    for text in texts:
        for cls, values in _spec_map(text).items():
            merged.setdefault(cls, set()).update(values)
    if key is not None:
        if len(_SPEC_MAP_MEMO) >= _SPEC_MAP_MEMO_MAX:
            _SPEC_MAP_MEMO.clear()
        _SPEC_MAP_MEMO[key] = (content_key, merged)
    return merged


def _candidate_rate(item: CostItem) -> float:
    try:
        return float(item.rate)
    except (TypeError, ValueError):
        return 0.0


def _to_match_result(
    item: CostItem,
    *,
    score: float,
    channel: str,
    spec_verdict: str = "",
    canonized: bool = False,
    rate_line_unit: float | None = None,
    rate_override: float | None = None,
    id_twin: bool = False,
) -> MatchResult:
    """Coerce a SQLAlchemy :class:`CostItem` into a public MatchResult."""
    rate_val = rate_override if rate_override is not None else _candidate_rate(item)
    as_of = getattr(item, "price_as_of", None) or getattr(item, "created_at", None)
    # CWICR rows historically persisted ``currency = ''`` (the parquet has no
    # currency column). Resolve it from the row's region so match results carry
    # the catalogue's true currency - without this, callers like
    # assemblies.apply_template received an empty currency for every CWICR
    # match. Lazy import avoids a circular dependency (router imports matcher).
    from app.modules.costs.router import _resolve_currency

    return MatchResult(
        cost_item_id=str(item.id),
        code=item.code or "",
        description=item.description or "",
        unit=item.unit or "",
        unit_rate=rate_val,
        currency=_resolve_currency(item.currency, getattr(item, "region", None)),
        score=round(min(max(score, 0.0), 1.0), 4),
        source=channel,
        spec_verdict=spec_verdict,
        canonized=canonized,
        rate_line_unit=round(rate_line_unit, 4) if rate_line_unit else None,
        price_as_of=as_of.isoformat() if as_of else None,
        origin_ref=_origin_of(item),
        id_twin=id_twin,
    )


# 1 EUR = 1.95583 BGN is the irrevocable euro-adoption peg - converting
# evidence between the two is exact arithmetic, not an FX guess. Any other
# currency pair is refused: averaging an unknown-denomination rate into the
# median would silently fabricate the line's price.


def _rate_in_currency(rate: float, src: str, dst: str) -> float | None:
    # Evidence conversion: BGN -> EUR carries the legacy era uplift (BUGHUNT F25, 2026-11-24 -
    # this used the bare peg while the v2 matcher and the KCC feed applied x1.3).
    from app.modules.costs.currency import evidence_rate_in_currency

    return evidence_rate_in_currency(rate, src, dst)


def compute_canon_price(rates: list[float] | tuple[float, ...], seed_key: str = "") -> float | None:
    """Select an actual observed market rate from the sorted canonized pool:
    - Odd count (e.g. 3 twins [11.25, 15.60, 24.71]): exact middle item 15.60 (never an unexisting average 17.19).
    - Even count (e.g. 2 twins [11.25, 24.71]): deterministic 50/50 dice between the two middle items."""
    s = sorted(float(r) for r in rates if r is not None and float(r) > 0)
    if not s:
        return None
    core = s[1:-1] if len(s) >= 5 else s
    n = len(core)
    if n % 2 == 1:
        return round(core[n // 2], 4)
    import hashlib as _hl_cp
    sk = seed_key or "|".join(f"{v:.4f}" for v in core)
    idx = int(_hl_cp.sha256(sk.encode("utf-8")).hexdigest(), 16) % 2
    return round(core[(n // 2) - 1 + idx], 4)


def canonized_median(
    results: list[MatchResult], *, currency: str = "EUR",
    now: datetime | None = None,
) -> dict[str, Any]:
    """The line's price per the pricing doctrine: median of canonized candidates.

    Fresh candidates (``price_as_of`` within ``_FRESH_WINDOW``) form the
    pool; when none are fresh the whole canonized pool is used but flagged
    ``stale``. No canonized candidates -> ``median=None`` - the doctrine
    forbids minting a price from unverified recall.

    Member rates are normalised into ``currency`` first: a 51.94 BGN row and
    a 26.11 EUR row are the same evidence only after the peg conversion.
    Candidates in a currency that cannot be proven against ``currency`` are
    excluded from the pool (reported in ``n_excluded_currency``).
    """
    now = now or datetime.now(timezone.utc)
    pool = [
        r for r in results
        if r.canonized
        and (getattr(r, "id_twin", False) or not any(getattr(x, "id_twin", False) for x in results))
        and r.rate_line_unit
    ]
    priced = [
        (conv, r)
        for r in pool
        if (conv := _rate_in_currency(r.rate_line_unit, r.currency, currency))
        is not None
    ]
    fresh = []
    for conv, r in priced:
        try:
            ts = datetime.fromisoformat(r.price_as_of or "")
        except ValueError:
            ts = None
        if ts is not None:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if now - ts <= _FRESH_WINDOW:
                fresh.append((conv, r))
    src = fresh or priced
    rates = sorted(v for v, _ in src)
    if len(rates) < 2:
        # Lone canonized row doctrine: a lone identity twin prices at its
        # own observed rate, and a lone canon row applies directly only
        # when score >= 0.85 - a single unverified vote is not a market.
        lone = src[0][1] if src else None
        try:
            lone_score = float(getattr(lone, "score", 0) or 0)
        except (TypeError, ValueError):
            lone_score = 0.0
        lone_ok = lone is not None and (
            getattr(lone, "id_twin", False) or lone_score >= 0.85
        )
        return {
            "median": rates[0] if lone_ok else None,
            "currency": currency,
            "n_canonized": len(pool),
            "n_fresh": len(fresh),
            "n_excluded_currency": len(pool) - len(priced),
            "stale": bool(priced) and not fresh,
            "lone": lone_ok,
            "codes": [r.code for _, r in src],
        }
    # Divergence honesty (same band as pool_verdict): a scattered pool's
    # observed middle rate still stands as the suggestion - flagged, never
    # hidden. An incoherent pool beyond 3x carries ``diverged`` so the card
    # names the evidence weak instead of presenting a clean number.
    coherent = any(
        abs(r1 - r2) <= max(r1, r2) * 0.30
        for i, r1 in enumerate(rates)
        for r2 in rates[i + 1:]
    )
    ratio = rates[-1] / rates[0] if rates[0] > 0 else float("inf")
    diverged = not coherent and ratio > 3
    pair_dice = False
    if len(rates) == 2:
        import hashlib as _hl_dice
        key = "|".join(sorted(str(r.code) for _, r in src))
        idx = int(_hl_dice.sha256(key.encode()).hexdigest(), 16) % 2
        pair_dice = True
        pick = rates[idx]
    else:
        pick = None
    return {
        "median": pick if pair_dice else compute_canon_price(rates),
        "currency": currency,
        "n_canonized": len(pool),
        "n_fresh": len(fresh),
        "pair_dice": pair_dice,
        "diverged": diverged,
        "disagreeing": not coherent and not diverged and ratio > 1,
        "n_excluded_currency": len(pool) - len(priced),
        "stale": bool(priced) and not fresh,
        "codes": [r.code for _, r in src],
    }


def verify_pool(query: str, results: list[MatchResult]) -> dict[str, Any]:
    """Deterministic audit of a matched pool — the per-line carousel gate.

    Re-checks every median voter against the declared-material / colour /
    reused-stock families (defense in depth over the veto that already ran
    inside scoring) and counts what the veto kept out. Returns a verdict
    block persisted under ``price_suggestion.verification`` so a suspect
    pool can never be presented as clean.

    verdict: ``clean`` (voters exist, no leaks), ``suspect`` (a voter slipped
    a declared conflict past the veto), ``empty`` (no voters - line stays
    honestly unpriced).
    """
    pool = [
        r
        for r in results
        if r.canonized
        and (getattr(r, "id_twin", False) or not any(getattr(x, "id_twin", False) for x in results))
        and r.rate_line_unit
    ]
    q_mats = _mat_obj_pairs(_head_text((query or "").lower()))
    q_cols = _colors_of(_head_text((query or "").lower()))
    q_reused = bool(_REUSED_STOCK_RE.search(_head_text((query or "").lower())))
    leaks = []
    for r in pool:
        v_head = _head_text((r.description or "").lower())
        v_mats = _mat_obj_pairs(v_head)
        shared = set(q_mats) & set(v_mats)
        bad_mats = {o: (q_mats[o], v_mats[o]) for o in shared if q_mats[o] != v_mats[o]}
        v_cols = _colors_of(v_head)
        bad_cols = bool(q_cols and v_cols and not (q_cols & v_cols))
        bad_reused = not q_reused and bool(_REUSED_STOCK_RE.search(v_head))
        if bad_mats or bad_cols or bad_reused:
            leaks.append(
                {
                    "code": r.code,
                    "desc": (r.description or "")[:140],
                    "material": bad_mats or None,
                    "color": bad_cols or None,
                    "reused_stock": bad_reused or None,
                }
            )
    return {
        "verdict": "suspect" if leaks else ("clean" if pool else "empty"),
        "n_voters": len(pool),
        "n_conflicted_out": sum(1 for r in results if r.spec_verdict == "conflict"),
        "leaks": leaks,
    }


__all__ = [
    "MatchResult",
    "canonized_median",
    "match_cwicr_for_position",
    "match_cwicr_items",
    "verify_pool",
]
