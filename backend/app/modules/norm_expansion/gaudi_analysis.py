# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Position -> УСН norm analysis (the себестойност derivation layer).

Two deterministic steps, both auditable:

* :func:`norm_candidates` - find the ``oe_norm_task`` rows a position's
  description plausibly IS. Candidate pull is the ``oe_norm_task_gram``
  shingle prefilter (query tokens -> tasks whose ``name_norm`` contains a
  token as substring); rescoring is the same token-overlap shape the
  resource mapper uses, gated by unit dimension. A position gets a list of
  scored candidates - the caller decides, nothing auto-binds.
* :func:`explode_norm` - a chosen шифър's recipe as priced components:
  ``qty * koef`` per resource, resource kind from its ResGroup (0 труд /
  1 материали / 2 механизация), and the rate from ``oe_norm_res_map`` when
  the link is ``resolved`` or operator-set. Ambiguous and unresolved
  resources arrive unpriced with their candidate shortlist - the operator
  supplies or confirms the rate; nothing is fabricated.

Derived totals cover only priced lines - a partial decomposition reports
what it can prove, and the unpriced remainder stays visible.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from bisect import bisect_left, insort
from functools import lru_cache
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence


class _LoopBreath:
    """Cooperative-yield budget for CPU-dense matching loops.

    The matcher cores are pure Python: a batch run holds the single
    event-loop thread for tens of ms per stretch and every unrelated
    request queues behind it. ``tick()`` sleeps only once the stretch
    already burned ``_BREATH_BUDGET_S`` of CPU, so the loop answers
    other work at least every few ms while the math itself is untouched.
    Time-based, not counter-based: the guarantee holds across loop
    boundaries and on slower/faster hardware alike.
    """

    __slots__ = ("deadline",)

    _BREATH_BUDGET_S = 0.004

    def __init__(self) -> None:
        self.deadline = time.perf_counter() + self._BREATH_BUDGET_S

    async def tick(self) -> None:
        if time.perf_counter() >= self.deadline:
            await asyncio.sleep(0)
            self.deadline = time.perf_counter() + self._BREATH_BUDGET_S


# Call sites gate on the deadline inline (perf Tier A3, 2026-11-23): awaiting tick() itself
# built a coroutine per loop iteration - 6.4 M of them on a 2,000-line auto-norm pass.
# tick() re-checks the deadline, so yielding behaviour is unchanged.
_now = time.perf_counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.cost_match.bulgarian import (
    _ANY_OBJECT_RE,
    _ANY_OP_RE,
    _EXCLUDE,
    _OBJECT_RES,
    _OP_RES as _BG_OP_RES,
    _SEQ_CLAUSE_RE,
    _TAIL,
    _normalized_parse_text,
    deabbreviate,
    parse_work,
)
from app.modules.cost_match.bulgarian import PURPOSE_MARK, _for_another_thing
from app.modules.cost_match.gate import kind_verdict
from app.modules.cost_match.sign import sign as _sign_object
from app.modules.cost_match.vocab.operations_bg import op_families
from app.modules.cost_match.matcher import (
    _unit_key,
    comma_head,
    comparable_specs,
    normalize_text,
    spec_conflicts,
    unit_rate_factor,
    units_compatible,
)
from app.modules.cost_match.work_catalog import canonical_work, definitions, kinds_named
from app.modules.cost_match.source_labels import extract_tender_id
from app.modules.cost_match.vocab.materials_bg import material_covers
from app.modules.norm_expansion.machinery import machinery_demand, precedent_has_machinery

logger = logging.getLogger(__name__)

# Task matching is IDF-weighted coverage, not the mapper's raw-token score:
# frequent tokens (монтаж, доставка - they fill half the book) are cheap,
# rare ones (врати, брава) carry the rank. Deliberate divergence from the
# mapper's thresholds: here the operator sees every candidate and picks,
# so we report rather than resolve.
_MIN_TOKEN_LEN = 3

_KIND_BY_GROUP = {0: "labor", 1: "material", 2: "machinery", 3: "service", 4: "assembly"}


def _mass_sibling_row(r: Mapping[str, Any]) -> bool:
    """Material recipe row whose quantity reads as kilograms/tons scale.

    The kg-recipe signature: a mass-unit card carrying a qty above 50 base
    units means the recipe was keyed by weight - a signal that a volume-card
    sibling holding qty>20 м3 is a kg value that lost its unit at source.
    """
    rk = _unit_key(r["res_unit"])
    if rk is None or rk[0] != "mass":
        return False
    return (r["qty"] or Decimal("0")) * (r["koef"] or Decimal("1")) * rk[1] > 50


def _qty_suspect(
    qty_raw: Decimal,
    res_unit: str | None,
    norm_dim_mag: tuple[str, Decimal] | None,
    mass_sig: bool,
) -> bool:
    """Physically-impossible recipe quantity on a material row.

    Two signatures: same-dimension overflow (consumption >10x the norm
    unit's own magnitude - nothing uses 645 м3 to make 1 м3) and the
    kg-recipe pattern (a unit-less norm where a volume-card row exceeds
    20 м3 while a mass sibling reads in kilograms - the recipe was keyed
    in kg throughout and only the card's м3 survived the export).
    """
    rk = _unit_key(res_unit)
    if rk is None:
        return False
    res_dim, res_mag = rk
    # Physical dimensions only: a count row (154 бр. parts in a бр. norm)
    # is a legitimate assembly, not a defect.
    if res_dim not in ("volume", "area", "length", "mass"):
        return False
    qty_base = qty_raw * res_mag
    if (
        norm_dim_mag is not None
        and norm_dim_mag[0] == res_dim
        and qty_base > norm_dim_mag[1] * 10
    ):
        return True
    return norm_dim_mag is None and res_dim == "volume" and qty_base > 20 and mass_sig

# ---------------------------------------------------------------------------
# Labor trade bridge.
#
# Gaudi labor is "професия [уточнение] разряд" (БОЯДЖИЯ II, МОНТАЖНИК НА
# ВОДОПРОВОДНИ МРЕЖИ I); buildly labor is "РАБОТНИК NN-M" where NN is a
# trade-group index and M a rate band. Token matching can never bridge the
# two vocabularies, so group-0 rows come back empty-handed. The bridge is a
# curated keyword -> trade-group table: it only ever produces *candidates*
# (marked via='trade'), never a resolved row - the operator still confirms
# the pick, and confirming once teaches the resource code for every norm
# that uses it.
#
# Group numbering decoded from the cards' own "РАБОТНИК NN-M" text (the
# seed's categoryLabel never survived enrichment); NN skips numbers:
#   01 Изкопи  02 Кофражи  03 Армировки  04 Бетон  05 Зидария  06 Покриви
#   07 Обшивки  08 Дървени констр.  09 Облицовки  10 Мазилки  11 Настилки
#   12 Фасади  13 Бояджийство  14 Метални  15 Хидроизол.  16 Топлоизол.
#   17 Дърводелство  18 Монтажни  20 Сухо строителство  22 ВиК инст.
#   23 Външни ВиК  26 Пътно  27 Хидротехн.  34 Електрич.  49 Разваляне
# (Ordered: a specific keyword wins over the generic МОНТАЖНИК fallback.)
_TRADE_RULES: list[tuple[str, int]] = [
    ("ГИПСКАРТОН", 20), ("СУХО", 20),
    ("СТОМАНЕН", 14), ("МЕТАЛН", 14), ("МК", 14),
    ("ЗАВАРЧИК", 14), ("ЖЕЛЕЗАР", 14), ("ТЕНЕКЕДЖИЯ", 14),
    ("АРМАТУР", 3), ("АРМИРОВ", 3),
    ("ТОРКРЕТ", 4), ("БЕТОН", 4), ("ФУГИ", 4),
    ("КАМЕНО", 5), ("ЗИДАР", 5),
    ("ПОКРИВДЖИЯ", 6), ("ПОКРИВ", 6),
    ("ОБШИВЧИК", 7),
    ("ПАРКЕТЧИЯ", 11), ("НАСТИЛ", 11),
    ("ДЪРВОДЕЛЕЦ", 17),
    ("ФАЯНСАДЖИЯ", 9), ("ОБЛИЦОВ", 9),
    ("МАЗИЛ", 10), ("МАЗАЧ", 10), ("ЗАМАЗ", 10), ("ГИПСАДЖИЯ", 10),
    ("ТАПЕТАДЖИЯ", 13), ("БОЯДЖИЯ", 13), ("ШПАКЛОВ", 13), ("ЛАТЕКС", 13),
    ("ХИДРОИЗОЛАТОР", 15), ("ИЗОЛАТОР", 15), ("ТОПЛОИЗОЛ", 16),
    ("ОТОПЛЕНИЕ", 22), ("ТРЪБОПРОВОД", 22), ("ВОДОПРОВОД", 22),
    ("САНТЕХНИК", 22),
    # ЕЛ.МОНТЬОР / ЕЛЕКТРОМОНТАЖНИК are electricians - they must beat the
    # generic МОНТЬОР (pipe fitter) and МОНТАЖНИК fallbacks below.
    ("ЕЛ.МОНТЬОР", 34), ("ЕЛ. МОНТЬОР", 34),
    ("ШЛОСЕР", 18),
    ("ЕЛЕКТРО", 34),
    ("МОНТЬОР", 22),
    ("ГАЗОРЕЗЧИК", 49), ("ДЕМОНТАЖНИК", 49), ("БОМБАДЖИЯ", 49),
    ("АСФАЛТ", 26), ("ПЪТ", 26), ("ПАВЬОР", 26),
    ("СОНДЬОР", 1), ("ЗЕМНОРОБ", 1), ("КОПАЧ", 1), ("ИЗКОП", 1),
    ("КОФРАЖ", 2),
    ("ТАКЕЛАЖНИК", 18), ("МОНТАЖНИК", 18),
]

# Gaudi grade roman -> buildly rate band: I/II are the junior card (-1),
# III and above the senior (-2). No grade -> offer both.
_ROMAN_BAND = {"I": "1", "II": "1", "III": "2", "IV": "2", "V": "2", "VI": "2", "VII": "2"}


def _trade_group(name: str) -> int | None:
    up = (name or "").upper()
    for kw, g in _TRADE_RULES:
        if kw in up:
            return g
    return None


def _grade_band(name: str) -> str | None:
    tail = (name or "").strip().rsplit(" ", 1)[-1]
    return _ROMAN_BAND.get(tail)


async def _labor_pool(session: AsyncSession) -> list[dict[str, Any]]:
    """The buildly labor cards (54 rows) - fetched once per explosion."""
    return list(
        (
            await session.execute(
                text(
                    "SELECT code, description, unit, rate, currency, "
                    "metadata->>'seed_file' AS seed_file FROM oe_costs_item "
                    "WHERE is_active AND metadata->>'seed_file' LIKE '%buildly_labor%'"
                )
            )
        ).mappings().all()
    )


def _labor_suggestions(pool: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    """Buildly cards for a gaudi labor name's trade group + grade band."""
    group = _trade_group(name)
    if group is None:
        return []
    specialists: list[dict[str, Any]] = []
    workers: list[tuple[str, dict[str, Any]]] = []
    first = (name or "").strip().split(" ")[0].upper()
    for r in pool:
        desc = (r["description"] or "").upper()
        card = {
            "code": r["code"], "description": r["description"], "unit": r["unit"],
            "rate": r["rate"], "currency": r["currency"],
            "seed_file": r["seed_file"], "via": "trade",
        }
        m = re.match(r"РАБОТНИК (\d{2})-(\d)", desc)
        if m:
            if int(m.group(1)) == group:
                workers.append((m.group(2), card))
        elif len(first) >= 4 and (first in desc or desc.split(" ")[0] in (name or "").upper()):
            # ТРД-Z* specialist cards name the profession itself
            # (ЗИДАР СПЕЦИАЛИСТ, ХИДРОИЗОЛАТОР) - a more honest hit than
            # the generic group worker.
            specialists.append(card)
    band = _grade_band(name)
    workers.sort(key=lambda w: (w[0] != band, w[0]))
    return specialists + [c for _, c in workers]


# The book's own OCR/keyboard slips: digits and Latin lookalikes
# substituted for Cyrillic inside words ('И3РАБ', 'Б0ЯДИСВАНЕ', 'СТАI' —
# ~986 norms in the audit). ``name`` keeps the verbatim defect as
# evidence; the folded form feeds ``name_norm`` + the gram index + query
# tokens, so a clean 'изработване' still finds the corrupted row (and a
# corrupted bill line still finds clean rows). Digits fold ONLY when
# flanked by letters on both sides — 'Ф110'/'10см'/'C30/37' are specs,
# never defects.
_DIGIT_CONFUSABLE = {"0": "о", "1": "и", "3": "з", "4": "ч", "6": "б", "8": "в"}
_LATIN_CONFUSABLE = {
    "a": "а", "b": "в", "c": "с", "e": "е", "h": "н", "i": "и",
    "k": "к", "m": "м", "o": "о", "p": "р", "t": "т", "x": "х", "y": "у",
}
_CYR_LETTERS = frozenset("абвгдежзийклмнопрстуфхцчшщъьюя")


def _fold_corrupt_chars(norm: str) -> str:
    out_words: list[str] = []
    for w in norm.split():
        chars = list(w)
        for i, ch in enumerate(chars):
            left = chars[i - 1] if i else ""
            right = chars[i + 1] if i + 1 < len(chars) else ""
            if ch in _DIGIT_CONFUSABLE:
                # digit strictly inside a letter run ('и3раб' -> 'израб');
                # a spec-glued digit ('ф110', '10см', '5x25') keeps its
                # value - letter+number is the spec notation itself.
                if left in _CYR_LETTERS and right in _CYR_LETTERS:
                    chars[i] = _DIGIT_CONFUSABLE[ch]
            elif ch in _LATIN_CONFUSABLE:
                # Latin inside Cyrillic is always a slip; fold at a word
                # edge next to Cyrillic ('стаi' -> 'стаи', 'iван' ->
                # 'иван') or between Cyrillics, but never inside a
                # digit-adjacent spec run ('тръбаx5' stays).
                if (left in _CYR_LETTERS and (not right or right in _CYR_LETTERS)) or (
                    right in _CYR_LETTERS and not left
                ):
                    chars[i] = _LATIN_CONFUSABLE[ch]
        out_words.append("".join(chars))
    return " ".join(out_words)


@lru_cache(maxsize=131072)
def _tokens(s: str | None) -> frozenset[str]:
    return frozenset(
        _fold_corrupt_chars(normalize_text(deabbreviate(s or ""))).split()
    )


_KCC_TAIL_CUT_RE = re.compile(
    r"(?:[,;.]\s*|\s+)(?:вкл\.?|включително|всички\s+свързани|натоварване\s+и\s+транспорт|"
    r"извозване\s+на\s+строителни|съгласно\s+проект|по\s+детайл)\b.*$",
    re.IGNORECASE,
)

# Per-unit tail ('... за 1 бр', '(за 1 м2)') - the same item quoted per unit. Stripped on
# BOTH sides of the exact-name check (item 1 / F11, 2026-11-23).
_UNIT_TAIL_RE = re.compile(
    r"[\s,;.]*\(?\s*за\s+1\s*(?:бр|брой|м2|м3|м²|м³|кв\.?\s*м|куб\.?\s*м|м\.?\s*л|лм|м|кг|т|тон|"
    r"компл|к-т|комплект)\.?\s*\)?\s*$",
    re.IGNORECASE,
)


def _core_cut(s: str | None) -> str:
    """KCC wrap-up tail cut that must leave a real work head (>=3 words of 4+ letters).

    Unguarded, a line STARTING with a tail phrase ('Натоварване и извозване на строителни
    отпадъци ...') was cut down to 'Натоварване и', and dozens of different library rows
    collapsed onto that stub as "exact" matches (item 1 / F11, 2026-11-23).
    """
    s = s or ""
    m = _KCC_TAIL_CUT_RE.search(s)
    if not m:
        return s
    head = s[: m.start()]
    return head if len([t for t in _tokens(head) if len(t) >= 4]) >= 3 else s


def _name_key(s: str | None) -> str:
    """Exact-name key under the query's own normalizer (deabbreviate -> normalize -> corrupt fold)."""
    return re.sub(r"[^0-9a-zа-я]+", "", _fold_corrupt_chars(normalize_text(deabbreviate(s or ""))))


def _core_tokens(s: str | None) -> frozenset[str]:
    """Tokens of the core work head (with KCC wrap-up boilerplate tail stripped)."""
    if not s:
        return frozenset()
    head = _KCC_TAIL_CUT_RE.sub("", s).strip()
    toks = _tokens(head) if head else _tokens(s)
    return frozenset(t for t in toks if len(t) >= _MIN_TOKEN_LEN) or frozenset(
        t for t in _tokens(s) if len(t) >= _MIN_TOKEN_LEN
    )


# Work-family surface forms, scanned left to right. "Демонтаж" contains
# "монтаж" as a substring, so families are collected by consuming matches
# in order - a section titled "Демонтажни работи" yields {demolition},
# never {installation}. More than one distinct family in a string means the
# activity is mixed ("демонтажни и монтажни работи") and carries no signal.
_OP_RES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("demolition", re.compile(
        r"демонтаж|демонтиран|развалян|разбиван|събарян|събор|къртен|свалян|снеман|разрушаван|разкъртв|снос\b|изкореняван|изваждан|премахван|отстраняван",
        re.IGNORECASE)),
    ("repair", re.compile(
        r"ремонт|реконструкц|възстановяван|реставрац|почистван|боядисван",
        re.IGNORECASE)),
    ("installation", re.compile(
        r"монтаж|монтиран|монт\b|мон\b|изграждане|направа|полагане|изпълнение|вграждане|поставяне",
        re.IGNORECASE)),
    # Earthworks: насип/изкоп/уплътняване lines must declare their own
    # family or a misleading section header ('I. Демонтажни работи' over a
    # backfill line) injects its family through the context fallback.
    ("earthworks", re.compile(
        r"изкоп|копане|копаен|насип|засип|уплътн|трамбов|планиран|разкоп",
        re.IGNORECASE)),
)


@lru_cache(maxsize=131072)
def _op_families(text: str | None) -> frozenset[str]:
    """Work families named by ``text``, in word order.

    Each match is consumed before scanning resumes, so 'демонтажни' hands
    only 'demolition' - the 'монтаж' inside it is never re-read. Generic
    delivery verbs are excluded on purpose: 'доставка' alone prices a
    supply, not a job family.
    """
    if not text:
        return frozenset()
    fams: list[str] = []
    pos = 0
    while pos < len(text):
        best: tuple[int, int, str] | None = None
        for fam, rx in _OP_RES:
            m = rx.search(text, pos)
            if m is not None and (best is None or m.start() < best[0]):
                best = (m.start(), m.end(), fam)
        if best is None:
            break
        fams.append(best[2])
        pos = best[1]
    return frozenset(fams)


_OP_MISMATCH_PENALTY = 0.25
_OP_MATCH_BOOST = 1.15


def _verbless_claims_install(
    line_ops: frozenset[str], context: str | None
) -> bool:
    """Bill convention: a work line naming no job verb is a delivery +
    install order - 'Фаянс по стени' [м2] prices mounted tiles, it never
    means demolition. Only fires on truly verbless text (raw family set
    empty - a collapsed mixed-verb set still names direction), and never
    when the section itself claims demolition - a verbless line inside
    'I. Демонтажни работи' IS demolition work."""
    return not line_ops and "demolition" not in _op_families(context)

# Recall safety net: the group-coverage gate already stops a lone common
# verb from dragging half the library in, but a degenerate single-token
# line still unions that token's whole posting list - cap it, ordered by
# coverage so every multi-token hit survives ahead of the noise.
@lru_cache(maxsize=65536)
def _cached_canonical_work(text: str):
    return canonical_work(text)


@lru_cache(maxsize=131072)
def _cached_canonical_obj(text: str) -> str | None:
    from app.modules.cost_match.bulgarian import _LOC_PREP_RE, _OBJECT_RES, _TAIL

    low = (text or "").lower()
    marker = _TAIL.search(low)
    main = low[: marker.start()] if marker else low
    loc_prep = _LOC_PREP_RE.search(main)
    head_end = loc_prep.start() if loc_prep and loc_prep.start() >= 6 else len(main)
    best: tuple[int, int, int, int, str] | None = None
    for i, (value, pattern) in enumerate(_OBJECT_RES):
        m = pattern.search(main)
        if m is not None:
            cand = (0 if m.start() < head_end else 1, m.start(), -(m.end() - m.start()), i, value)
            if best is None or cand < best:
                best = cand
    return best[4] if best is not None else None


@lru_cache(maxsize=131072)
def _cached_extract_specs(text: str) -> dict[str, Any]:
    # the comparison reading (inch sizes, bore brackets, ⌀) - never stored
    return comparable_specs(text)


# ── Work and object identity (2026-12-03) ────────────────────────────────────
#
# Both scorers measure word overlap; neither checked that a candidate names the
# line's WORK and OBJECT. The analyses scorer had no operation check and read the
# object only below 0.70 (its 0.78 floor lift then carried a 0.65 overlap to
# 0.91); the norm scorer read a verbless norm name as silent on the operation;
# and both took "the object" to be the first known object word, so a head noun
# the vocabulary lacks was invisible ('ГЪРНЕ НА спирателен кран' read as the
# valve). ``work_conflicts`` names the contradiction, one reason per law:
#
#   operation:<line>:<candidate>  a removal priced as a build or a build as a
#       removal - the law compare_work already applies in the corpus lane. A
#       verbless work name is a build (the bill convention _verbless_claims_install
#       applies to lines), unless the section says removal.
#   object:<obj>:complement_in_candidate | complement_in_line  the line's object
#       stands in the candidate only as the на/за complement of another head noun
#       ('БАТЕРИЯ НА мивка' for 'демонтаж на мивка'), or the mirror
#       ('ТОПЛОИЗОЛАЦИЯ НА тръби' against 'тръби ПЕВП').
#   label_line_no_shared_word  the line names no operation and no object, and
#       the candidate shares none of its words - a synonym-only match ('ЗОНА 5'
#       ~ 'терен') is not identity.
#
# The scorers nudge a flagged row like a size conflict and keep it visible;
# Авто-нормирай never applies one.

# Operations that build (the opposite of the unmake family). Repair, test and
# the ancillary riders (haul, clean, excavate...) are neutral: 'подмяна' is
# removal and build at once, hauling rides with either.
_BUILD_OPS = frozenset({"install", "insulate", "reinforce", "weld", "grout", "prime", "connect"})
# A verbal noun the vocabulary may not know ('теглене', 'изкъртване'): the text
# names an operation, just not one the readers can classify.
_DEVERBAL_RE = re.compile(r"(?:ване|яне|ане|ене|ние)$")
_ID_WORD_RE = re.compile(r"[^\W\d_]+")
# Words, numbers and the punctuation that ends a phrase. A dot is not one:
# 'бет. елементи' is an abbreviation inside the noun phrase.
_ID_TOKEN_RE = re.compile(r"[^\W\d_]+|\d\S*|[,;:()\[\]/\-–—]")
_ID_PREPS = frozenset({
    "на", "за", "с", "със", "от", "в", "във", "по", "до", "при", "под", "над",
    "към", "върху", "около", "между", "чрез",
})
_ID_COMPLEMENT_PREPS = frozenset({"на", "за"})
# Function words that lead a work name but never head its noun phrase: the norm
# books' 'СЪЩО НА ...' (same, for ...) and manner adverbs; 'на място' (in situ)
# is the operation's manner, never a head noun ('ИЗЛИВАНЕ НА МЯСТО НА БЕТОН').
_ID_LEAD_FUNCTION = frozenset({"също", "ръчно", "машинно", "механизирано"})
_ID_IN_SITU = "място"
_OBJECT_PATTERNS: dict[str, re.Pattern[str]] = dict(_OBJECT_RES)


@lru_cache(maxsize=131072)
def _work_head_text(text: str) -> str:
    """The work clause: the KCC wrap-up tail and the включително/съгласно tail cut,
    normalized the way parse_work reads text (punctuation kept)."""
    norm = _normalized_parse_text(_KCC_TAIL_CUT_RE.sub("", text or ""))
    marker = _TAIL.search(norm)
    return norm[: marker.start()] if marker else norm


@lru_cache(maxsize=65536)
def _is_op_word(word: str) -> bool:
    return bool(
        _op_families(word)
        or _ANY_OP_RE.match(word)
        or _WORK_VERB_EXTRA.match(word)
        or _DEVERBAL_RE.search(word)
    )


def _first_word(text: str) -> str:
    m = _ID_WORD_RE.search(text)
    return m.group(0) if m else ""


@lru_cache(maxsize=131072)
def _clause_op_families(head: str) -> frozenset[str]:
    """The operation families parse_work reads in a work clause - its operation
    concepts, with the 'без ...' exclusions and the преди/след sequence clauses
    removed - read without the rest of parse_work (the full parse costs ~1.7 ms a
    text and the guard reads every candidate). Its object-bound verb patterns are
    left out: an unread verb gives no verdict, never a conflict."""
    positive = head
    if _SEQ_CLAUSE_RE.search(positive):
        stripped = _SEQ_CLAUSE_RE.sub(" ", positive)
        if _ANY_OP_RE.search(stripped) or _ANY_OBJECT_RE.search(stripped):
            positive = stripped
    positive = _EXCLUDE.sub(" ", positive)
    return frozenset(op_families({v for v, p in _BG_OP_RES if p.search(positive)}))


@lru_cache(maxsize=131072)
def _work_direction(text: str, context: str) -> tuple[str, bool]:
    """('unmake' | 'make' | 'mixed' | 'other', read_by_convention)."""
    head = _work_head_text(text)
    fam = _clause_op_families(head)
    gfam = _op_families(head)
    unmake = "unmake" in fam or "demolition" in gfam
    make = bool((fam & _BUILD_OPS) or "installation" in gfam)
    if unmake and make:
        return "mixed", False
    if unmake:
        return "unmake", False
    if make:
        return "make", False
    if fam or gfam or _DEVERBAL_RE.search(_first_word(head)):
        return "other", False
    if context and (
        "demolition" in _op_families(context)
        or "unmake" in _clause_op_families(_work_head_text(context))
    ):
        return "unmake", True
    return "make", True


def _misspelt_op(verbless: str, other: str) -> bool:
    """A side read as verbless whose first word misspells the other side's
    operation word ('демонаж' / 'демонтаж') does name that operation."""
    word = _first_word(_work_head_text(verbless))
    if len(word) < 5:
        return False
    return any(
        _stem_match(word, o)
        for o in _ID_WORD_RE.findall(_work_head_text(other))
        if _is_op_word(o)
    )


def _id_lead_end(toks: list[tuple[str, int, int]]) -> int:
    """Index of the first token after the lead zone: operation and supply words with
    their 'и'/'на'/',' connectors, single shorthand letters ('д. и м.' - the
    normalizer already expands д-ка/м-ж/дост.; two letters are objects: СК, ОК, ПХ),
    lead function words."""
    i = 0
    while i < len(toks):
        w = toks[i][0]
        is_word = w[0].isalpha()
        if w in ("и", "или", ",") or w in _ID_LEAD_FUNCTION or (
            is_word and (_is_op_word(w) or _SUPPLY_DECLARE_RE.match(w))
        ):
            i += 1
        elif w == "на" and i > 0:
            i += 2 if i + 1 < len(toks) and toks[i + 1][0] == _ID_IN_SITU else 1
        elif is_word and len(w) == 1 and w not in _ID_PREPS:
            i += 1
        else:
            break
    return i


@lru_cache(maxsize=131072)
def _object_role(text: str, obj: str) -> str | None:
    """What the text FIRST says about ``obj``: None (absent), 'head' (inside the
    head noun phrase), 'complement' (in the на/за phrase - at most two modifiers,
    no punctuation - right after a different head noun phrase) or 'direct'
    (anything else)."""
    pattern = _OBJECT_PATTERNS.get(obj)
    if pattern is None:
        return None
    main = _work_head_text(text)
    first = next(
        (m.start() + len(m.group(0)) - len(m.group(0).lstrip()) for m in pattern.finditer(main)),
        None,
    )
    if first is None:
        return None
    toks = [(m.group(0), m.start(), m.end()) for m in _ID_TOKEN_RE.finditer(main)]
    i = _id_lead_end(toks)
    j = i
    while (
        j < len(toks)
        and toks[j][0][0].isalpha()
        and toks[j][0] not in _ID_PREPS
        and not _is_op_word(toks[j][0])
        and not _SUPPLY_DECLARE_RE.match(toks[j][0])
    ):
        j += 1
    if j > i and toks[i][1] <= first < toks[j - 1][2]:
        return "head"
    if j == i or j >= len(toks) or toks[j][0] not in _ID_COMPLEMENT_PREPS:
        return "direct"
    phrase_starts = []
    for k in range(j + 1, min(j + 4, len(toks))):
        if not toks[k][0][0].isalpha():
            break
        phrase_starts.append(toks[k][1])
    return "complement" if first in phrase_starts else "direct"


@lru_cache(maxsize=65536)
def _line_complement_objects(line: str) -> tuple[str, ...]:
    """Objects the line names only as the на/за complement of its head
    ('ТОПЛОИЗОЛАЦИЯ НА тръби': pipe) - read once per line."""
    main = _work_head_text(line)
    return tuple(
        value for value, pattern in _OBJECT_RES
        if pattern.search(main) and _object_role(line, value) == "complement"
    )


def _object_conflict(line: str, cand: str) -> str | None:
    # Only the LINE is fully parsed (once per line); a candidate is read with one
    # pattern per object in question.
    lq = parse_work(_work_head_text(line)).object
    if lq and _object_role(line, lq) in ("head", "direct") and _object_role(cand, lq) == "complement":
        return f"object:{lq}:complement_in_candidate"
    if lq is None or _object_role(cand, lq) is None:
        # the mirror: the candidate's head noun phrase prices what the line names
        # only as a complement, and the candidate never names the line's own object
        for obj in _line_complement_objects(line):
            if obj != lq and _object_role(cand, obj) == "head":
                return f"object:{obj}:complement_in_line"
    return None


def _id_words(text: str) -> frozenset[str]:
    return frozenset(
        t for t in _tokens(_KCC_TAIL_CUT_RE.sub("", text or ""))
        if len(t) >= _MIN_TOKEN_LEN and any(ch.isalpha() for ch in t)
    )


def _label_conflict(line: str, cand: str) -> str | None:
    head = _work_head_text(line)
    pw = parse_work(head)
    if pw.operations or pw.object or _op_families(head):
        return None
    own = _id_words(line)
    if not own:
        return None
    other = _id_words(cand)
    if any(a == b or _stem_match(a, b) for a in own for b in other):
        return None
    return "label_line_no_shared_word"


@lru_cache(maxsize=65536)
def _line_object_sig(line: str):
    """The corpus price lane's reading of the object a bill LINE names (family, kinds, naming words) -
    signed once per line."""
    return _sign_object(line, None)


@lru_cache(maxsize=262144)
def _object_kind_verdict(line: str, cand: str) -> tuple[str, str]:
    """The price gate's kind law (``gate.kind_verdict``) for a candidate that names the line's own object
    FAMILY, when the line names a KIND of it:

    ``('other_kind', '<family>:<line kinds>:<candidate kinds>')`` - the candidate names another kind
    ("клякало" against "биде", a three-phase socket against a schuko): another object;
    ``('unproven', '<family>')`` - the candidate names no kind: not contradicted, but no proof either;
    ``('', '')`` - the same kind, a candidate that never names the family, or nothing to judge.

    A side that names a thing FOR the object ("шлаух за тръба") is not judged: the kinds describe the
    object, not the thing - the complement law of ``_object_conflict`` reads those. Only the LINE is signed;
    a candidate is read with the family's own patterns (one object pattern, then its kind patterns) -
    a full signature of every candidate cost +50-70% per line when measured."""
    q = _line_object_sig(line)
    family = q.object_family
    if not family or not q.object_kinds or PURPOSE_MARK in q.object_name:
        return ("", "")
    pattern = _OBJECT_PATTERNS.get(family)
    if pattern is None:
        return ("", "")
    head = _work_head_text(cand)
    m = pattern.search(head)
    if m is None:
        return ("", "")
    start = m.start() + len(m.group(0)) - len(m.group(0).lstrip())
    if _for_another_thing(head, start):
        return ("", "")
    c_kinds = kinds_named(family, head)
    verdict = kind_verdict(q.object_kinds, c_kinds)
    if verdict == "kind_mismatch":
        return ("other_kind", f"{family}:{'+'.join(q.object_kinds)}:{'+'.join(sorted(c_kinds))}")
    if verdict == "kind_unproven":
        return ("unproven", family)
    return ("", "")


@lru_cache(maxsize=262144)
def _work_conflicts_cached(line: str, cand: str, context: str) -> tuple[str, ...]:
    out: list[str] = []
    (dq, conv_q), (dc, conv_c) = _work_direction(line, context), _work_direction(cand, "")
    if {dq, dc} == {"make", "unmake"}:
        verbless = line if conv_q else (cand if conv_c else None)
        if verbless is None or not _misspelt_op(verbless, cand if conv_q else line):
            out.append(f"operation:{dq}:{dc}")
    obj = _object_conflict(line, cand)
    if obj:
        out.append(obj)
    else:
        # another KIND of the line's own object family (2026-12-04): the same proof the price gate asks
        verdict, detail = _object_kind_verdict(line, cand)
        if verdict == "other_kind":
            fam, _, kinds = detail.partition(":")
            out.append(f"object:{fam}:other_kind:{kinds}")
    label = _label_conflict(line, cand)
    if label:
        out.append(label)
    return tuple(out)


def work_conflicts(line: str | None, candidate: str | None, context: str | None = None) -> list[str]:
    """Why ``candidate`` (a norm or awarded analysis name) prices a different work
    or object than the bill ``line``; empty when nothing contradicts. ``context`` is
    the line's section title (a verbless line under a demolition header is a removal)."""
    return list(_work_conflicts_cached(line or "", candidate or "", context or ""))


_RECALL_CAP = 40
# Below this many gated hits the recall re-queries at single-group
# coverage - the suggestion list's job is 'the closest N', not only
# rows sharing two+ words.
_RECALL_FLOOR = 10

# A declared spec (diameter, class, pressure) that disagrees with the norm
# name's own declaration is a tie-break preference on norms (systematic-debugging
# verified: material/size details do not disqualify a semantic work norm twin).
_SPEC_CONFLICT_PENALTY = 0.85
# The mirror image: a declared spec the candidate also declares correctly
# is positive evidence ('DN40' on both sides), capped at two classes.
_SPEC_AGREE_BOOST = 0.15

# Suggestion floor: a norm pick weaker than this is static wearing a
# candidate's clothes - the massage-chair -> lightning-protection class
# (score ~0.30, zero shared meaning) must surface as "no reliable norm",
# not as a suggestion. Browse mode (books_only) is exempt: the operator
# asked to see the book's contents, not a verdict.
_NORM_DISPLAY_FLOOR = 0.50


def _is_op_token(tok: str) -> bool:
    """The token IS an inflected op word, not a domain word containing
    one: 'демонтажни'/'монтажни'/'ремонтни' are consumed by the family
    check, so they must not also corroborate candidates as tokens - a
    mixed 'демонтажни и монтажни' section would tilt asymmetrically.
    'електромонтажни' keeps its domain payload (монтаж is a suffix, not
    the word)."""
    for _, rx in _OP_RES:
        m = rx.search(tok)
        if m and m.end() - m.start() >= len(tok) - 2:
            return True
    return False


# Register bridge: bill prose names the same work the norm book states in
# telegraphic style. 'Почистване на терени за затревяване; премахване на
# храсталачна растителност' never token-matches 'ИЗСИЧАНЕ И ИЗКОРЕНЯВАНЕ НА
# ХРАСТИ' - same job, different register. Members are stem roots (a token
# belongs to a group when it starts with a root), so inflections and
# compounds ride for free: храсталачна -> храст*, почвоподготовка -> почв*.
# Curated like matcher's _CONCEPT_SYNONYMS - groups pair words that mean
# the same work, and nothing else; adding a root is a matching decision.
_NORM_SYN_GROUPS: tuple[tuple[str, ...], ...] = (
    # clearing/removal - KCC 'почистване/премахване' vs the book's
    # 'изсичане/изкореняване/изчистване/демонтаж/събаряне': same job in
    # both registers, so one group. A root may repeat across groups when
    # a word legitimately reads two ways.
    ("почист", "изчист", "разчист", "зачист", "изсич", "изкорен", "обезлес"),
    ("премах", "отстран", "изважд", "отнем", "демонт", "развал", "събар",
     "кърт", "разбив", "снем", "изсич", "изкорен", "разруш", "разкърт",
     "очукв"),
    # vegetation cover - храсталачна/храсти/трева/затревяване/плевели
    ("храст", "растителн", "трев", "плевел", "затрев", "тревен"),
    # the ground being worked - терен/площадка/участък/обхват/зона
    ("терен", "площ", "участък", "обхват", "зона"),
    # levelling - заравняване vs планиране/подравняване/нивелиране
    ("заравняв", "изравняв", "подравняв", "планир", "нивелир", "изглажд"),
    # soil preparation - почвоподготовка vs обработка на почвата/разрохкване
    ("почв", "обработк", "разрохк", "оран", "подготовк"),
    # haulage - извозване vs транспортиране/натоварване/отвоз
    ("извоз", "транспорт", "натовар", "отвоз", "изнас", "превоз",
     "разтовар"),
    # planting - засаждане vs залес/посадъчна
    ("засажд", "залес", "посад"),
    # digging - изкоп/откоп variants (копае is too generic to group);
    # траншея/канавка are the same hole under the book's register
    ("изкоп", "откоп", "транше", "канав"),
    # filling - KCC 'обратен насип' vs the book's 'засипване на изкопи':
    # same backfill job, different register (изсипване rides too - the
    # book's 'изсипване на насип' is the same heap of soil).
    ("насип", "засип", "изсип"),
    # granular fill - the bill's 'инертен материал/фракция' is the
    # aggregate the norm book calls пясък/баластра/чакъл/трошен камък
    # ('засипване на кабелен изкоп с пясък или баластра' is the same work
    # the KCC writes as 'насип с инертен материал').
    ("инерт", "фракц", "баластр", "чакъл", "пясък", "пясъч", "отсев", "трошен",
     "филц", "скален", "минерален", "основ", "подложк"),
    # mechanized work - the bill says 'механизирано', the book names the
    # machine itself (изкопаване на траншея С БАГЕР, машинно уплътняване
    # с валяк): the modifier bridges to the equipment register.
    ("механиз", "машин", "багер", "екскаватор", "булдозер", "валяк",
     "трамб", "грейдер"),
    # cable work - the bill's 'кабелна линия/кабел' vs the book's
    # overhead-line register 'единичен проводник ... мм2' (УСН 35): the
    # same wire on poles under a different name.
    ("кабел", "проводник", "nyy", "nhxh", "cyky", "utp", "ftp", "швпс"),
    # laying - полагане/настилане
    ("полаган", "настил", "настилк"),
    # protective coating - боядисване/латексиране/грундиране
    ("боядис", "латекс", "грундир", "прегрунд"),
    # insulation families
    ("топлоизол", "термоизол"),
    ("хидроизол", "хидроизолац"),
    # work-verb registers - the book itself heads the same position with
    # different verbs ('МОНТАЖ НА УЛИЧЕН СТЪЛБ' vs 'НАПРАВА НА УЛИЧЕН
    # СТЪЛБ' - same recipe, same шифър). Grouped by job, never across
    # jobs: доставка (supply) is deliberately absent - a supply-only
    # analysis must not anchor an install norm. изработване (shop
    # fabrication) stays out too - its recipe scope differs from site
    # install even on the same object.
    ("монтаж", "монтир", "направ", "полаган", "постав", "вгражд",
     "сглоб", "изгражд", "изпълн", "извършв"),
    # replacement - подмяна/сменяне: the book's recipes carry demont+mont
    # inside, so it is its own job, not install and not demolish.
    ("подмян", "сменян", "смян", "подмен"),
    # join/connect - свързване vs the book's съединения register
    ("свърз", "съедин"),
    # openings - пробиване/сверлене/дупчене: same hole, both registers
    ("пробив", "сверл", "дупч"),
    # plaster - замазване/мащрене/мазилка/шпакловане
    ("замаз", "мащр", "мазил", "шпакл"),
    # repair - ремонт/изкърпване/възстановяване/поправяне
    ("ремонт", "изкърп", "възстанов", "поправ", "обнов"),
    # weld - заваряване/сваряване (сварка = the weld seam)
    ("завар", "сварк"),
    # compact - уплътняване/трамбоване/набиване (трамб also sits in the
    # machinery group - multi-group membership is by design)
    ("уплътн", "трамб", "набив"),
    # clad/cover - облицовка/обшивка/покритие/покриване: the book's
    # finish register for 'монтаж на облицовъчни плочки' queries
    ("облиц", "обшив", "покрит", "покрив", "опан"),
    # test/measure - изпитване/измерване/изпробване/регулиране
    ("изпит", "измер", "изпроб", "регулир"),
    # lift/lower/extract - повдигане/спускане/изтегляне/изкачване
    ("повдиг", "спуск", "изтегл", "изкачв", "свал"),
    # masonry - зидане/зидария/градене/зиждене
    ("зидан", "зидар", "граден", "зижд", "тухл", "газобетон", "итонг", "поротерм"),
    # concrete / formwork / rebar register bridges (КСС noun vs УСН verb)
    ("бетон", "бетонир", "бетонов", "изливан", "подложен"),
    ("кофраж", "кофрир", "декофрир"),
    ("армиров", "арматур", "армир"),
    # drywall & ceilings (Gaudi spells ГИПСКАРТОН without 'о', КСС spells гипсокартон)
    ("гипсокартон", "гипскартон", "предстен", "сухо", "аквапанел"),
    # tiling & flooring
    ("фаянс", "теракот", "гранитогрес", "плочк", "керамич", "стъклокерамик"),
    # joinery & roofing
    ("дограм", "прозор", "врат", "стъклопакет"),
    ("улук", "улуци", "водосточ", "обшивк", "воронка", "улеи", "улей", "отводнител"),
    # plumbing / drainage / telecom
    ("сифон", "подов", "трап", "отводн"),
    ("шахт", "ревизион", "водомерн"),
    ("оптич", "одф", "odf", "сплайс", "влакн", "разпределител"),
    ("тръб", "тръбопровод", "певп", "ппр", "пвц", "pvc", "ppr", "pe100",
     "трасе", "щранг", "клон", "разводк", "водопровод", "санитар"),
    ("клап", "регулиращ", "противопожар", "въздуховод", "вентилац"),
    ("кран", "вентил", "клапан", "задвижк", "шибер", "арматур", "спирател"),
    # sewer network - канализация is a distinct network from водопровод:
    # 'канализацията' stems to канализац while 'канализация' stems to
    # канализа, so the prefix roots bridge every inflection
    ("канализ", "канализац", "канализа"),
    ("геомреж", "геотекстил", "геокомпозит", "мреж"),
    ("бордюр", "ивиц", "тротоар", "паваж", "павет"),
    ("рутер", "комутатор", "суич", "switch", "мрежов", "безжич"),
)


# ── Compound-phrase context bridges ───────────────────────────────────
# Site phrasing whose MEANING lives in the compound, not in any single
# token - the norm book never prints 'парна баня', and 'парна' alone is
# honest steam-machinery vocabulary (парни турбини/котли/чукове, УСН 15):
# a token-level synonym парна->влаж would poison every boiler line with
# wet-room recall. Only when ALL trigger roots sit in the line does the
# phrase imply the register, and the surface roots join recall owned by
# the trigger token - corroborating context at half weight, never an
# obligation like a typed word. Curated per concept, same discipline as
# the synonym groups: surfaces are name_norm roots the book/precedents
# actually print, never loose stems.
_WETROOM_SURFACES = (
    "влаг",          # влагоустойчив*/влагостойк*/влага forms
    "влаж",          # влажен/влажни/противовлажн* conditions register
    "санитарн",      # санитарни помещения/възли/кабини
    "хидроизолац",   # waterproofing - the wet-room build-up the book prints
)

_NORM_CONTEXT_PHRASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # парна баня - steam bath. BOTH roots required: парн* alone stays
    # steam plant; the pair declares the room.
    (("парн", "баня"), _WETROOM_SURFACES),
    # the room itself and its kin are wet by definition
    (("баня",), _WETROOM_SURFACES),
    (("саун",), _WETROOM_SURFACES),
    (("душ",), _WETROOM_SURFACES),
    (("пералн",), _WETROOM_SURFACES),
    (("мокр", "помещен"), _WETROOM_SURFACES),
    (("влажн", "помещен"), _WETROOM_SURFACES),
    (("санитарн", "помещен"), _WETROOM_SURFACES),
    (("санитарн", "възел"), _WETROOM_SURFACES),
    # басейн - the book holds almost no 'басейн' rows; the implied
    # register is tanking + moisture-proof finish + water-holding
    # structures ('резервоар' is the book's basin vocabulary).
    (("басейн",), ("хидроизолац", "влаг", "влаж", "резервоар")),
    # конденз - the symptom names the slope/drainage register ('наклон
    # за отвеждане на конденза'), not the machines that condense it.
    (("конденз",), ("наклон", "оттичан", "отвежд", "водоотлив", "дренаж")),
)


def _context_roots(qtoks: Iterable[str]) -> dict[str, str]:
    """Concept surface roots a line's PHRASING implies -> {root: owner}.

    Every trigger root of a phrase must match a distinct line token
    (same bidirectional stem rule as synonym membership); the surfaces
    then belong to the first trigger's owner token, so in recall they
    count toward that token's coverage group - 'влаг*' hits stand in for
    'парна' only when 'парна баня' was actually said.
    """
    toks = tuple(qtoks)
    out: dict[str, str] = {}
    for triggers, roots in _NORM_CONTEXT_PHRASES:
        owners: list[str] = []
        for trig in triggers:
            owner = next(
                (
                    t
                    for t in toks
                    if t.startswith(trig)
                    or (len(t) >= 5 and trig.startswith(t))
                ),
                None,
            )
            if owner is None:
                break
            owners.append(owner)
        else:
            for r in roots:
                out.setdefault(r, owners[0])
    return out


@lru_cache(maxsize=65536)
def _syn_groups(token: str) -> frozenset[int]:
    """Every register-bridge group ``token`` belongs to (root prefix match).

    Pure function of the module-constant group table; norm names reuse the
    same few hundred stems, so an uncached scan of every group root for
    every token of every candidate was the dominant per-query cost.
    """
    if len(token) < 4:
        return frozenset()
    return frozenset(
        i
        for i, roots in enumerate(_NORM_SYN_GROUPS)
        if any(token.startswith(r) or (len(token) >= 5 and r.startswith(token))
               for r in roots)
    )


_SYN_MATCH_WEIGHT = 0.9


# ── Section -> book anchor ─────────────────────────────────────────────
#
# A bill's section headers name the work family the lines inside it
# belong to ("III. Електромонтажни работи", "Водопровод и канализация",
# "Озеленяване"). The norm library keeps the same families as named books
# (oe_norm_book: "ТНС 06 - Електромонтажни работи", "УСН 05 - Водоснабдяване
# и канализация", ...). Scoring a 1200-line bill line-by-line picks the
# family the header already declared; the anchor makes that declaration
# reach the matcher instead of re-deriving it per line.
#
# ``_SECTION_BOOK_GROUPS`` bridges the words a bill's headers use to the
# words the book subjects use - same curated-same-work discipline as
# ``_NORM_SYN_GROUPS``. Grouping is a matching decision: 'ел' (the bill's
# abbreviation) pairs with 'електр' (the book's spelling), 'вик' with
# 'водопровод/канализац'. Words that name every book ('работи', 'монтаж')
# are in _ANCHOR_DROP, not in a group.
_SECTION_BOOK_GROUPS: tuple[tuple[str, ...], ...] = (
    # electrical / lighting / cabling
    ("ел", "електр", "осветлен", "кабел", "лампа", "арматур", "слаботоков",
     "телефон", "телегр", "радиотрансл", "сигнализац", "мреж"),
    # plumbing / piping
    ("вик", "водопровод", "водоснабд", "канализац", "тръбопровод",
     "санитар", "водн", "вода", "нефтопровод", "газопровод"),
    # earthworks / terrain
    ("земн", "изкоп", "насип", "терен", "разкоп", "почв"),
    # landscaping / greenery
    ("озелен", "зелен", "парк", "декоративн", "лесопарк"),
    ("дърв", "храст", "трев", "цвет", "засажд", "залес", "тревен"),
    # roads
    ("пътн", "асфалт", "улиц", "тротоар", "банкет", "паваж"),
    ("жп", "релс", "железопът", "влак", "горно"),
    # demolition / repair
    ("демонтаж", "разруш", "развал", "кърт", "събор", "снос", "разбив"),
    ("ремонт", "реконструкц", "възстанов", "поддържан", "дърводел",
     "столар", "прозорц", "врат"),
    # building shell
    ("строителн", "зидар", "бетон", "кофраж", "армир", "високо",
     "фундамент", "скеле", "покрив", "мазилк", "шпаклов", "облицов",
     "настилк", "замазк", "фасад"),
    # insulation / waterproofing
    ("изолац", "топлоизол", "хидроизол", "шумоизол", "пароизол"),
    # hvac / heating
    ("отопл", "вентилац", "климатич", "котл", "овк", "топлин",
     "хладилн"),
    # metal / structures / machinery install
    ("метал", "стоман", "конструкц", "завар", "резервоар"),
    ("машин", "съоръжен", "уредб", "турбин", "генератор", "компресор",
     "помп", "вентилатор", "трансформатор", "кип", "пречиствател",
     "пещостроител"),
    # transport
    ("транспорт", "превоз", "пренос", "извоз", "натовар", "такелаж"),
    # hydro / tunnels
    ("хидротехн", "мелиорат", "тунел", "якор"),
)

# Tokens that appear in nearly every section header AND book subject -
# 'работи' alone anchors to nothing. Dropped from BOTH sides before
# scoring; a header left with no informative tokens anchors nothing.
_ANCHOR_DROP = frozenset({
    "работи", "работа", "смр", "монтаж", "монтажни", "монтажн", "общи",
    "общо", "включително", "вкл", "изпълнение", "направа", "раздел",
    "етап", "част", "обект", "позиции", "позиция", "i", "ii", "iii",
    "iv", "v", "vi", "vii", "viii", "ix", "x",
})


def _sec_groups(token: str) -> frozenset[int]:
    """Section-book group membership; 'ел'/'вик' need len>=2."""
    if len(token) < 2:
        return frozenset()
    return frozenset(
        i
        for i, roots in enumerate(_SECTION_BOOK_GROUPS)
        if any(token.startswith(r) or (len(token) >= 3 and r.startswith(token))
               for r in roots)
    )


# Book names read "ТНС 06 - Електромонтажни работи"; the code prefix is a
# shelf label, not vocabulary. "Актуални СМР" has no code - kept whole.
_BOOK_SUBJECT_RE = re.compile(r"^\s*\S{1,5}\s+\S{0,4}\s*-\s*")


def _book_subject(name: str) -> str:
    return _BOOK_SUBJECT_RE.sub("", name or "")


def anchor_books(
    headers: list[str],
    books: list[dict[str, Any]],
    *,
    min_score: float = 0.34,
    max_books: int = 6,
) -> list[dict[str, Any]]:
    """Score bill section headers against norm-book subjects.

    ``headers`` are the position's ancestor section titles (outermost to
    nearest - all contribute); ``books`` are ``{book_id, name}`` rows from
    ``oe_norm_book``. Returns ``[{book_id, name, score}]`` above
    ``min_score``, best first - an empty list means the headers named no
    family the matcher can use, and matching proceeds unanchored.
    """
    htoks = frozenset(
        t
        for h in headers
        for t in _tokens(h)
        if len(t) >= 2 and t not in _ANCHOR_DROP
    )
    if not htoks:
        return []
    scored: list[dict[str, Any]] = []
    for b in books:
        ct = frozenset(
            t for t in _tokens(_book_subject(b.get("name") or ""))
            if len(t) >= 2 and t not in _ANCHOR_DROP
        )
        if not ct:
            continue
        c_rest = set(ct)
        shared = 0.0
        for t in sorted(htoks):
            if t in c_rest:
                shared += 1.0
                c_rest.discard(t)
                continue
            gs = _sec_groups(t)
            hit = next((c for c in c_rest if _sec_groups(c) & gs), None)
            if hit is not None:
                shared += 0.9
                c_rest.discard(hit)
                continue
            hit = next((c for c in c_rest if _stem_match(t, c)), None)
            if hit is not None:
                shared += 0.75
                c_rest.discard(hit)
        score = shared / len(htoks)
        if score >= min_score:
            scored.append({
                "book_id": b.get("book_id"),
                "name": b.get("name"),
                "score": round(score, 4),
            })
    scored.sort(key=lambda b: -b["score"])
    return scored[:max_books]


# Corpus IDF over oe_norm_task.name_norm, computed lazily once per process.
# "монтаж"/"доставка" appear in tens of thousands of norms and carry no
# discrimination; without weights a two-token "МОНТАЖ МАНОМЕТЪР" inflates
# to ~27% on any монтаж description. Norms change only on re-import, which
# restarts the app, so a process-lifetime cache is correct.
_idf_cache: dict[str, float] | None = None
_idf_n: int = 0
_task_sig: tuple[Any, ...] | int | None = None
_task_checked_at: float = 0.0
_task_rows_cache: dict[str, tuple[Any, ...]] = {}
_task_ctoks_cache: dict[str, frozenset[str]] = {}
_task_tok_postings: dict[str, set[str]] = {}
_resrec_cache: dict[str, list[tuple[str, int, Decimal]]] | None = None
_res_mat_names_cache: dict[str, str] | None = None


def hot_reload_norm_caches() -> dict[str, Any]:
    """Force immediate zero-restart invalidation of all in-memory norm, precedent,kom, and dictionary caches."""
    global _idf_cache, _idf_n, _task_sig, _task_checked_at, _resrec_cache, _res_mat_names_cache, _kom_cache, _prec_cache, _prec_checked_at
    _idf_cache = None
    _idf_n = 0
    _task_sig = None
    _task_checked_at = 0.0
    _task_rows_cache.clear()
    _task_ctoks_cache.clear()
    _task_tok_postings.clear()
    _resrec_cache = None
    _res_mat_names_cache = None
    _kom_cache = None
    _prec_cache = None
    _prec_checked_at = 0.0
    _tokens.cache_clear()
    _op_families.cache_clear()
    for _identity_cache in (
        _work_head_text, _is_op_word, _clause_op_families, _work_direction, _object_role,
        _line_complement_objects, _work_conflicts_cached, _line_object_sig, _object_kind_verdict,
    ):
        _identity_cache.cache_clear()
    try:
        from app.modules.cost_match.hash_lane import _ensure_fresh_dictionary, _load_dictionary, word_roots, head_word_roots, spec_set
        _load_dictionary.cache_clear()
        word_roots.cache_clear()
        head_word_roots.cache_clear()
        spec_set.cache_clear()
        _ensure_fresh_dictionary()
    except Exception:
        pass
    try:
        from app.modules.cost_match.work_catalog import _ensure_fresh_catalog, catalog, definitions, canonical_work
        catalog.cache_clear()
        definitions.cache_clear()
        canonical_work.cache_clear()
        _ensure_fresh_catalog()
    except Exception:
        pass
    try:
        from app.modules.costs.matcher import _MEM_CORPUS_CACHE
        _MEM_CORPUS_CACHE.clear()
    except Exception:
        pass
    try:
        from app.modules.cost_match.repository import _GLOBAL_BG_SNAPSHOTS, _GLOBAL_ITEM_CACHE
        _GLOBAL_BG_SNAPSHOTS.clear()
        _GLOBAL_ITEM_CACHE.clear()
    except Exception:
        pass
    return {"reloaded": True}


async def _ensure_resrec_cache(
    session: AsyncSession,
) -> tuple[dict[str, list[tuple[str, int, Decimal]]], dict[str, str]]:
    global _resrec_cache, _res_mat_names_cache
    if _resrec_cache is not None and _res_mat_names_cache is not None:
        return _resrec_cache, _res_mat_names_cache
    rec_map: dict[str, list[tuple[str, int, Decimal]]] = {}
    mat_map: dict[str, str] = {}
    try:
        r_rows = (
            await session.execute(
                text(
                    "SELECT jifwr, kod, group_id, qty * koef AS q "
                    "FROM oe_norm_resrec ORDER BY jifwr, ordinal"
                )
            )
        ).all()
        for j, k, g, q in r_rows:
            rec_map.setdefault(j, []).append((k, int(g), Decimal(str(q))))
        m_rows = (
            await session.execute(
                text("SELECT kod, name FROM oe_norm_res WHERE group_id = 1")
            )
        ).all()
        for k, nm in m_rows:
            mat_map[k] = (nm or "").translate(str.maketrans(_CYR_UPPER, _CYR_LOWER)).lower()
    except Exception:
        pass
    _resrec_cache = rec_map
    _res_mat_names_cache = mat_map
    return _resrec_cache, _res_mat_names_cache


async def _token_idf(session: AsyncSession) -> dict[str, float]:
    global _idf_cache, _idf_n, _task_sig, _task_checked_at, _resrec_cache, _res_mat_names_cache, _kom_cache
    now_mono = time.monotonic()
    if _idf_cache is not None and (now_mono - _task_checked_at) < 2.0:
        return _idf_cache
    try:
        cur_sig = tuple(
            (
                await session.execute(
                    text("SELECT count(*), COALESCE(max(jifwr), '') FROM oe_norm_task")
                )
            ).one()
        )
    except Exception:
        cur_sig = _task_sig
    _task_checked_at = now_mono
    if _idf_cache is not None and cur_sig == _task_sig:
        return _idf_cache
    _resrec_cache = None
    _res_mat_names_cache = None
    _kom_cache = None
    try:
        full_rows = (
            await session.execute(
                text(
                    "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
                    "t.name_norm, b.name AS book_name "
                    "FROM oe_norm_task t "
                    "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id"
                )
            )
        ).all()
    except Exception:
        full_rows = []
    if full_rows:
        _task_rows_cache.clear()
        _task_ctoks_cache.clear()
        _task_tok_postings.clear()
        df: dict[str, int] = {}
        for r in full_rows:
            j = r[0]
            nm = r[5] or ""
            _task_rows_cache[j] = (r[0], r[1], r[2], r[3], r[4], nm, r[6])
            toks = frozenset(nm.split())
            _task_ctoks_cache[j] = toks
            for t in toks:
                df[t] = df.get(t, 0) + 1
                _task_tok_postings.setdefault(t, set()).add(j)
                if len(t) >= 5:
                    for k in range(4, min(len(t), 9)):
                        _task_tok_postings.setdefault(t[:k], set()).add(j)
        _idf_n = max(len(full_rows), 1)
        _task_sig = cur_sig or (len(full_rows), "")
        await _ensure_resrec_cache(session)
    else:
        rows = (await session.execute(text("SELECT name_norm FROM oe_norm_task"))).scalars().all()
        df = {}
        for nm in rows:
            for t in set((nm or "").split()):
                df[t] = df.get(t, 0) + 1
        _idf_n = max(len(rows), 1)
    _idf_cache = {t: math.log1p(_idf_n / d) for t, d in df.items()}
    # The same pass leaves the vocabulary index behind: every token the
    # book ever printed, plus its й->и folded view. Orphan line words
    # ('улеи', 'вентилятор') expand onto it below - a word absent from
    # the whole library can still recall its inflected neighbours.
    _vocab_cache.clear()
    _df_cache.clear()
    _fold_map.clear()
    _vocab_cache.update(df)
    _df_cache.update(df)
    fold: dict[str, set[str]] = {}
    for t in df:
        fold.setdefault(_fold_yi(t), set()).add(t)
    _fold_map.update(fold)
    _fold_sorted[:] = sorted(fold)
    return _idf_cache


# Norm-book vocabulary, document frequencies, and the й/и fold map -
# populated inside :func:`_token_idf`'s single table pass.
_vocab_cache: dict[str, int] = {}
_df_cache: dict[str, int] = {}
_fold_map: dict[str, set[str]] = {}
_fold_sorted: list[str] = []


def _fold_yi(tok: str) -> str:
    """й/и fold: the book prints 'улей' where the bill writes 'улеи'."""
    return tok.replace("й", "и")


def _vocab_neighbors(
    tok: str,
    fold_map: dict[str, set[str]],
    fold_sorted: list[str],
) -> set[str]:
    """Book tokens in the folded prefix relation with ``tok`` (either
    direction, shorter side >=3 chars). 'улеи' -> 'улей', 'вентилятор'
    -> 'вентилатор': vocabulary the book owns under a folded spelling.
    """
    fw = _fold_yi(tok)
    hits: set[str] = set()
    i = bisect_left(fold_sorted, fw)
    while i < len(fold_sorted) and fold_sorted[i].startswith(fw):
        hits |= fold_map[fold_sorted[i]]
        i += 1
    for k in range(3, len(fw)):
        hits |= fold_map.get(fw[:k], set())
    return hits - {tok}


# ---------------------------------------------------------------------------
# oe_norm_kom - the printed group tree every ТНС book ships with.
#
# A heading's ``shif`` prefix is the deterministic family pointer: every
# task jifwr under it is that heading's family ('03120100 ОБЛИЦОВКИ С
# ФАЯНСОВИ ПЛОЧКИ' owns all облицовка norms of ТНС 03). A bill line or
# its section header that reads like a printed heading recalls the whole
# family - the book's own precomputed 'relatives pool'. Members earn
# rank on their own tokens; the heading surfaces them, it never crowns.
_KOM_HEADING_FLOOR = 0.25
_KOM_HEADING_TOP = 3
_KOM_FAMILY_CAP = 300

_kom_cache: dict[str, Any] | None = None


async def _kom_index(session: AsyncSession) -> dict[str, Any]:
    """Printed headings (``{pref, toks}``) + prefix -> member jifwrs.

    Empty/absent kom table degrades to an empty index - the arm no-ops.
    """
    global _kom_cache
    if _kom_cache is not None:
        return _kom_cache
    headings: list[dict[str, Any]] = []
    try:
        rows = (
            await session.execute(
                text("SELECT shif, name FROM oe_norm_kom")
            )
        ).all()
        for shif, name in rows:
            shif = shif or ""
            pref = shif.rstrip("0")
            if len(pref) < 4:
                pref = shif[:4]
            toks = frozenset(
                t for t in _tokens(name) if len(t) >= _MIN_TOKEN_LEN
            )
            if pref and toks:
                headings.append({"pref": pref, "toks": toks, "name": name})
    except Exception:
        headings = []
    jpref: dict[str, list[str]] = {}
    tok_post: dict[str, set[int]] = {}
    if headings:
        for idx_h, h in enumerate(headings):
            for t in h["toks"]:
                tok_post.setdefault(t, set()).add(idx_h)
                if len(t) >= 4:
                    tok_post.setdefault(t[:4], set()).add(idx_h)
        plens = {len(h["pref"]) for h in headings}
        buckets: dict[str, list[str]] = {}
        jrows = (
            list(_task_rows_cache.keys())
            if _task_rows_cache
            else (
                await session.execute(text("SELECT jifwr FROM oe_norm_task"))
            ).scalars().all()
        )
        seen: set[tuple[str, str]] = set()
        for j in jrows:
            for k in plens:
                if len(j) >= k:
                    p = j[:k]
                    if (p, j) not in seen:
                        seen.add((p, j))
                        buckets.setdefault(p, []).append(j)
        for h in headings:
            fam = sorted(buckets.get(h["pref"], []))
            if fam:
                jpref[h["pref"]] = fam[:_KOM_FAMILY_CAP]
    _kom_cache = {"headings": headings, "jpref": jpref, "tok_post": tok_post}
    return _kom_cache


# A candidate must share at least one NON-generic line token to qualify
# for the drawer - 'монтаж'/'доставка' ride inside ~30k norm names and
# are not evidence of the object. They still add weight once the object
# itself matched; they just can't qualify a candidate alone. The list
# mirrors the lab's _GEN: the anchor drops plus the work verbs.
_EVIDENCE_DROP = _ANCHOR_DROP | frozenset(
    {"доставка", "достав", "монт", "монтиране", "полагане"}
)


def _evidence_tokens(qtoks: frozenset[str]) -> frozenset[str]:
    """The line's content tokens - generic verbs/headers removed.

    Op words ('почистване', 'демонтаж') STAY: they are the work's own
    verb and legitimate object evidence - the op-mismatch mechanism
    prices the direction separately. Only the truly generic words
    ('монтаж', 'доставка', 'направа') that ride inside ~30k norm names
    get dropped.
    """
    return frozenset(t for t in qtoks if t not in _EVIDENCE_DROP)


_PALATAL_PAIRS_NORM = frozenset(
    {
        ("к", "ц"), ("ц", "к"),
        ("к", "ч"), ("ч", "к"),
        ("г", "з"), ("з", "г"),
        ("г", "ж"), ("ж", "г"),
        ("х", "с"), ("с", "х"),
        ("х", "ш"), ("ш", "х"),
    }
)


@lru_cache(maxsize=131072)
def _stem_match(a: str, b: str) -> bool:
    """Bulgarian inflection-level token match with root-consonant palatalization guard.

    'осветител' must reach 'осветителни', 'врата' must reach 'врати',
    'стълб' must reach 'стълбове', while 'влакна' vs 'влакче' is rejected
    because their 5th root consonants ('н' vs 'ч') are not a palatalization pair.
    """
    gap = abs(len(a) - len(b))
    if gap > 4:
        return False
    short = min(len(a), len(b))
    if short < 4:
        return False
    i = 0
    while i < short and a[i] == b[i]:
        i += 1
    if gap == 4 and i < 5:
        return False
    if i == 4 and len(a) >= 5 and len(b) >= 5:
        if (a[4], b[4]) not in _PALATAL_PAIRS_NORM:
            return False
    return i >= max(4, short - 2)


_STEM_MATCH_WEIGHT = 0.75


# ── Variant families: one logical norm, several mounting/spec variants ──
#
# 'ДЕМОНТИРАНЕ НА АПАРАТУРА ОТ УЛИЧНО ОСВЕТЛЕНИЕ от стоманобетонен стълб'
# exists three times in the book - ':с болт и планка', ':със скоба', ':с
# въздушен предпазител'. They are ONE norm with mounting variants, and
# listing them as competing rows pretends a distinction the scorer cannot
# make: the line's object tokens decide the recall, the qualifier tail
# decides the variant, and when the line names no qualifier the honest
# answer is to ask the operator, not to pick silently.

# Mounting/connection vocabulary - the words variant tails use to say HOW
# the object is attached. Stems, matched with the same inflection rule as
# the scorer ('скоби' reaches 'скоба').
_QUALIFIER_STEMS: tuple[str, ...] = (
    "скоба", "болт", "планка", "предпазител", "муфа", "клема", "конзола",
    "фланец", "дюбел", "винт", "гайка", "бандаж", "хомут", "кронщайн",
)

# A same-head variant this far off the family's geometric centre is a
# source-data defect (the 20.6667 vs 0.2067 чч typo priced one dismantle
# at 31 man-hours) - surface it, never silently price it.
_SUSPECT_RECIPE_FACTOR = 10.0


_FAMILY_HEAD_STOP = frozenset(
    {"и", "на", "за", "с", "от", "в", "във", "при", "по", "до",
     "без", "през", "към", "или", "върху"}
)


@lru_cache(maxsize=131072)
def _family_head(name: str) -> str:
    """The shared name-head - variants differ only after it.

    ':'/';' still split when the book wrote one. Separator-less names
    (the кофраж-за-колони block: 'КОФРАЖ ЗА КОЛОНИ С КВАДР СЕЧ...' vs
    '...С ПРОМ СЕЧЕНИЕ...') get a prefix key instead: first 4 content
    tokens, stopwords and bare digits dropped - enough to keep
    колони/плочи/шахти apart while spec tails fold into one family.
    """
    head = re.split(r"[:;]", name or "", maxsplit=1)[0].strip().lower()
    if re.search(r"[:;]", name or ""):
        return head
    toks = [
        t
        for t in _fold_corrupt_chars(normalize_text(deabbreviate(head))).split()
        if t not in _FAMILY_HEAD_STOP and not t.isdigit() and len(t) >= 2
    ]
    return " ".join(toks[:4]) or head


def _variant_qualifier(name: str) -> str | None:
    parts = re.split(r"[:;]", name or "", maxsplit=1)
    tail = parts[1].strip() if len(parts) > 1 else ""
    return tail or None


def _qualifier_terms(tail: str | None) -> frozenset[str]:
    """Dict-stem terms inside a variant tail ('с болт и планка' -> болт,
    планка). The tail's other words are spec detail, not the mounting
    question."""
    return frozenset(
        t for t in _tokens(tail)
        if any(_stem_match(t, q) for q in _QUALIFIER_STEMS)
    )


def _uniform_twin_factor(
    a_rows: list[tuple[str, int, Decimal]],
    b_rows: list[tuple[str, int, Decimal]],
) -> Decimal | None:
    """The болт/скоба signature: identical resource sets whose every
    quantity differs by the SAME power of ten - a decimal slip in the
    source book, not a recipe difference. Returns the factor b/a when
    uniform (any ratio, e.g. 0.01 means b is the deflated side)."""
    if len(a_rows) != len(b_rows) or not a_rows:
        return None
    if [r[:2] for r in a_rows] != [r[:2] for r in b_rows]:
        return None
    exponents: list[Decimal] = []
    for (_, _, qa), (_, _, qb) in zip(a_rows, b_rows):
        if qa <= 0 or qb <= 0:
            return None
        k = (qb / qa).log10().quantize(Decimal("0.0001"))
        if k != k.to_integral_value():
            return None
        exponents.append(k)
    if len(set(exponents)) != 1:
        return None
    return Decimal(10) ** exponents[0]


async def _collapse_variant_families(
    session: AsyncSession,
    out: list[dict[str, Any]],
    qtoks: frozenset[str],
    limit: int,
) -> list[dict[str, Any]]:
    """Group same-head same-book same-unit candidates into family rows,
    fold identical-name jifwrs into one variant, then flag recipe defects
    on the emitted rows.

    A family emits once, at its best member's rank, carrying ``variants``
    (one per DISTINCT name - re-keyed clones join the variant's
    ``also_jifwrs`` for provenance, they never eat extra rows). The
    representative is the variant whose qualifier the line already names;
    when the line names none of the family's qualifier terms the family
    is flagged ``needs_qualifier`` - the operator answers 'как е
    захваната?', the scorer never guesses. ``empty_recipe`` marks norms
    the book left as reference shells.
    """
    fams: dict[tuple[str, Any, Any], list[dict[str, Any]]] = {}
    order: list[tuple[tuple[str, Any, Any], dict[str, Any]]] = []
    seen: set[tuple[str, Any, Any]] = set()
    _breath = _LoopBreath()
    for c in out:
        if _now() >= _breath.deadline:
            await _breath.tick()
        key = (_family_head(c["name"]), c["book_id"], c["unit"])
        fams.setdefault(key, []).append(c)
        if key not in seen:
            seen.add(key)
            order.append((key, c))
    rep_members: dict[int, dict[str, Any]] = {}
    if not any(len(v) > 1 for v in fams.values()):
        result = out[:limit]
    else:
        result = []
        for key, _ in order:
            if _now() >= _breath.deadline:
                await _breath.tick()
            members = fams[key]
            if len(members) == 1:
                result.append(members[0])
                continue
            # Re-keyed clones share name_norm - one variant per DISTINCT
            # name; the clone jifwrs ride along as also_jifwrs.
            variants: list[dict[str, Any]] = []
            by_name: dict[str, dict[str, Any]] = {}
            for m in members:
                nn = m.get("name_norm") or m["name"]
                keep = by_name.get(nn)
                if keep is None:
                    m["qualifier"] = _variant_qualifier(m["name"])
                    m["also_jifwrs"] = []
                    variants.append(m)
                    by_name[nn] = m
                else:
                    keep["also_jifwrs"].append(m["jifwr"])
            for v in variants:
                if not v["also_jifwrs"]:
                    v.pop("also_jifwrs")
            if len(variants) == 1:
                # Pure duplicate group - one row, clones folded in.
                result.append(variants[0])
                continue
            # The line's own qualifier picks the representative; absent
            # one the best score stands and the family asks its question.
            fam_terms = set().union(
                *(_qualifier_terms(v["qualifier"]) for v in variants)
            )
            named = next(
                (
                    v
                    for v in sorted(
                        variants,
                        key=lambda c: (c["score"] or 0, c["jifwr"]),
                        reverse=True,
                    )
                    if v["qualifier"]
                    and any(
                        _stem_match(t, qt)
                        for t in _qualifier_terms(v["qualifier"])
                        for qt in qtoks
                    )
                ),
                None,
            )
            # Order the variant list by how much of each tail the line
            # already names - a скеле-за-мостове line reads its мостове
            # variants first instead of an alphabetical dump of колони
            # and шахти. The question stays ('как е захваната?'); the
            # irrelevant tails just stop leading it.
            variants.sort(
                key=lambda v: (
                    -sum(
                        1
                        for t in _tokens(v["qualifier"])
                        if len(t) >= _MIN_TOKEN_LEN
                        and (t in qtoks or any(_stem_match(t, x) for x in qtoks))
                    ),
                    -(v["score"] or 0),
                    v["jifwr"],
                )
            )
            rep_member = named or variants[0]
            # The emitted row is a COPY of the rep member - emitting the
            # member itself would put a `variants`-bearing dict inside its
            # own variants list, a self-cycle jsonable_encoder recurses on
            # forever. rep_member is tracked for the post-recipe mirror.
            rep_row = {
                **rep_member,
                "family_head": key[0],
                "variants": variants,
                # 'как е захваната?' is only a real question when the line
                # plausibly wants THIS family - below the resolve floor a
                # мостове-кофраж family surfaced on a пътни-стойки line
                # just dumps 20 irrelevant tails. score=None rows are
                # code-prefix/strict-AND search hits the operator asked
                # for verbatim - relevant by definition. The variants stay
                # selectable in the optgroup either way.
                "needs_qualifier": (
                    named is None
                    and bool(fam_terms)
                    and (
                        rep_member.get("score") is None
                        or (rep_member.get("score") or 0) >= _RESOLVE_FLOOR
                    )
                ),
            }
            rep_members[id(rep_row)] = rep_member
            result.append(rep_row)
        result = result[:limit]
    if not result:
        return result

    # Recipe pass on the EMITTED rows only (a whole-book browse sends
    # thousands through `out` - the flag pass must stay bounded): one
    # query feeds empty_recipe, the defect flags, and rep repair.
    members_of: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    ids: set[str] = set()
    for c in result:
        ids.add(c["jifwr"])
        ids.update(c.get("also_jifwrs") or [])
        vs = c.get("variants")
        if vs:
            for v in vs:
                ids.add(v["jifwr"])
                ids.update(v.get("also_jifwrs") or [])
            members_of.append((c, vs))
    if _resrec_cache is not None:
        recipe_rows = {j: _resrec_cache.get(j, []) for j in ids if j in _resrec_cache}
    else:
        rows = (
            await session.execute(
                text(
                    "SELECT jifwr, kod, group_id, qty * koef AS q "
                    "FROM oe_norm_resrec WHERE jifwr = ANY(:ids) "
                    "ORDER BY jifwr, ordinal"
                ),
                {"ids": sorted(ids)},
            )
        ).all()
        recipe_rows = {}
        for j, k, g, q in rows:
            if _now() >= _breath.deadline:
                await _breath.tick()
            recipe_rows.setdefault(j, []).append((k, int(g), Decimal(str(q))))
    has_recipe = {j for j, rs in recipe_rows.items() if rs}
    for c in result:
        if c["jifwr"] not in has_recipe:
            # A folded clone may carry the recipe the emitted key lacks -
            # swap the serving jifwr, keep the dead one in provenance.
            alts = c.get("also_jifwrs") or []
            live = next((a for a in alts if a in has_recipe), None)
            if live is not None:
                c["also_jifwrs"] = [c["jifwr"]] + [a for a in alts if a != live]
                c["jifwr"] = live
            else:
                c["empty_recipe"] = True
        for v in c.get("variants") or []:
            if v["jifwr"] not in has_recipe:
                alts = v.get("also_jifwrs") or []
                live = next((a for a in alts if a in has_recipe), None)
                if live is not None:
                    v["also_jifwrs"] = [
                        v["jifwr"]
                    ] + [a for a in alts if a != live]
                    v["jifwr"] = live
                else:
                    v["empty_recipe"] = True

    bucket_label = {0: "труд", 1: "материали", 2: "механизация"}
    for rep_c, variants in members_of:
        if _now() >= _breath.deadline:
            await _breath.tick()
        # Uniform-factor twins: same resource vector scaled by exactly
        # 10/100/1000 on every row - the inflated member is the defect.
        by_sig: dict[tuple, list[dict[str, Any]]] = {}
        for v in variants:
            sig = tuple((k, g) for k, g, _ in recipe_rows.get(v["jifwr"], []))
            if sig:
                by_sig.setdefault(sig, []).append(v)
        for same in by_sig.values():
            for i, v in enumerate(same):
                for sib in same[i + 1:]:
                    f = _uniform_twin_factor(
                        recipe_rows[v["jifwr"]], recipe_rows[sib["jifwr"]]
                    )
                    if f is None:
                        continue
                    hi, lo, fx = (
                        (sib, v, f) if f >= 1 else (v, sib, 1 / f)
                    )
                    if fx >= _SUSPECT_RECIPE_FACTOR:
                        hi["suspect_recipe"] = True
                        hi["suspect_detail"] = (
                            f"рецепта ×{fx.normalize()} на {lo['jifwr']}"
                        )
        # Geometric-centre fallback for partial (non-uniform) divergence.
        for g, label in bucket_label.items():
            vals = [
                float(
                    sum(
                        q
                        for _, gg, q in recipe_rows.get(v["jifwr"], [])
                        if gg == g
                    )
                )
                for v in variants
            ]
            pos = [v for v in vals if v > 0]
            if len(pos) < 2:
                continue
            centre = 10 ** (sum(math.log10(v) for v in pos) / len(pos))
            for v, val in zip(variants, vals):
                if (
                    val > 0
                    and not v.get("suspect_recipe")
                    and not (
                        centre / _SUSPECT_RECIPE_FACTOR
                        < val
                        < centre * _SUSPECT_RECIPE_FACTOR
                    )
                ):
                    v["suspect_recipe"] = True
                    v["suspect_detail"] = (
                        f"{label} {val:g} · център на вариантите {centre:g}"
                    )
        # Rep mirror: the emitted row re-syncs from its source member
        # AFTER all repairs/flags - variant jifwr swaps and suspect/empty
        # marks land on the rep for free. A recipe-LESS rep yields to a
        # live sibling; a flagged rep keeps its qualifier identity (a
        # line naming 'скоба' must not be served the 'болт' recipe).
        rep_member = rep_members.get(id(rep_c)) or rep_c
        if rep_member["jifwr"] not in has_recipe:
            rep_member = next(
                (
                    v
                    for v in variants
                    if v["jifwr"] in has_recipe
                ),
                rep_member,
            )
        keep = {
            k: rep_c[k]
            for k in ("family_head", "variants", "needs_qualifier")
            if k in rep_c
        }
        rep_c.clear()
        rep_c.update(rep_member)
        rep_c.update(keep)
    return result


_NORM_MAT_OR_SPEC_RE = re.compile(
    r"^(?:pvc|пвц|ppr|ппр|pe|hdpe|певп|пп|чугун\w*|стоман\w*|неръжд\w*|меден\w*|"
    r"месинг\w*|алумин\w*|полипроп\w*|полиетил\w*|бетон\w*|железобетон\w*|"
    r"гипсокартон\w*|гипскартон\w*|дърв\w*|[фfø]\d+|dn\d+|pn\d+|sn\d+|sdr\d+|\d+.*)$",
    re.I,
)


@lru_cache(maxsize=262144)
def _ct_index(ct: frozenset[str]) -> tuple[tuple[tuple[str, frozenset[int]], ...], dict[str, tuple[str, ...]]]:
    """Per candidate token set, built once (perf 2026-11-23): (sorted words that belong to
    a synonym group, with their groups) and {first 4 letters: sorted words of length >= 4}.
    Pure function of ct - the token sets are frozensets owned by the norm / анализ caches."""
    words = sorted(ct)
    syn = tuple((c, g) for c in words if (g := _syn_groups(c)))
    pref: dict[str, list[str]] = {}
    for c in words:
        if len(c) >= 4:
            pref.setdefault(c[:4], []).append(c)
    return syn, {k: tuple(v) for k, v in pref.items()}


@lru_cache(maxsize=262144)
def _detail_tok(t: str) -> bool:
    """Material/spec qualifier or generic evidence-drop word (quarter weight in _score)."""
    return bool(_NORM_MAT_OR_SPEC_RE.match(t) or t in _EVIDENCE_DROP)


def _score(
    qt: frozenset[str],
    ct: frozenset[str],
    idf: dict[str, float],
    n: int,
    qdown: frozenset[str] = frozenset(),
    ctx: frozenset[str] = frozenset(),
    concept: frozenset[str] = frozenset(),
) -> float:
    if not qt or not ct:
        return 0.0
    exact = qt & ct
    # Stem-level pairing for tokens exact-match missed: each unmatched query
    # token borrows the first unmatched candidate token it inflects to.
    q_rest, c_rest = qt - ct, ct - qt
    # Register pairing between exact and stem: 'почистване' claims the
    # norm's 'изсичане' at near-exact weight - curated same-work synonyms,
    # a stronger signal than an inflection guess.
    # perf Tier A4 (2026-11-23): c_rest is sorted ONCE and hits are removed from the sorted
    # list in place (still sorted, so every next() sees the same order as re-sorting the
    # shrunken set); per-token weights are computed once; the shared fsum terms are reused
    # between wcand and wquery. Same floats, same order of additions - identical scores.
    # perf (2026-11-23): the candidate side is indexed ONCE per token set (_ct_index, lru):
    # its words in sorted order with their synonym groups, and a first-4-letters map
    # (_stem_match needs 4 shared leading letters). Scans visit only words that can
    # match, in the same sorted order, skipping words no longer in c_rest - so every
    # next() picks exactly the word the full sorted scan picked.
    syn_list, pref4 = _ct_index(ct)
    aliased: dict[str, str] = {}
    for t in sorted(q_rest):
        gs = _syn_groups(t)
        if not gs:
            continue
        hit = next((c for c, cg in syn_list if cg & gs and c in c_rest), None)
        if hit is not None:
            aliased[t] = hit
            c_rest = c_rest - {hit}
    q_rest = q_rest - set(aliased)
    stemmed: dict[str, str] = {}
    for t in sorted(q_rest):
        hit = next((c for c in pref4.get(t[:4], ()) if c in c_rest and _stem_match(t, c)), None)
        if hit is not None:
            stemmed[t] = hit
            c_rest = c_rest - {hit}
    ctx_shared = (ctx & ct) - qt  # section-title tokens matched beyond the line
    # Stem-matched ctx tokens count too (context 'осветление' vs norm
    # 'осветителни'), at the same discounted weight.
    ctx_stem = frozenset(
        c for t in sorted(ctx - qt - ctx_shared)
        for c in pref4.get(t[:4], ()) if c in c_rest and _stem_match(t, c)
    )
    # Concept surfaces implied by compound phrasing ('парна баня' ->
    # влаг*/санитарн) corroborate at the same half weight as section
    # context and stay out of the query denominator - implied evidence,
    # never an asked-for word. Roots are stems, so they prefix-match.
    concept_hits = frozenset(
        c for c in c_rest if any(c.startswith(r) for r in concept)
    )
    if (
        not exact and not aliased and not stemmed
        and not ctx_shared and not ctx_stem and not concept_hits
    ):
        return 0.0
    novel = math.log1p(n)  # a token absent from the whole book = max weight
    w = lambda t: idf.get(t, novel)
    # Tokens that only ride in the position's tail inclusions ('секретна
    # брава', 'цвят по избор') or unmatched material/spec qualifiers on
    # either side are detail evidence, not the work act - at quarter weight
    # they inform tie-breaks without drowning out the shared work identity.
    qwm = {
        t: w(t) * (
            0.25 if (t in qdown or (t in q_rest and _detail_tok(t))) else 1.0
        )
        for t in qt
    }
    cw = lambda t: w(t) * (
        0.25 if (t in c_rest and _detail_tok(t)) else 1.0
    )
    # math.fsum: exactly-rounded, so the result no longer depends on set
    # iteration order (F12 - near-ties flipped between process runs).
    f_exact = math.fsum(qwm[t] for t in exact)
    f_alias = math.fsum(_SYN_MATCH_WEIGHT * qwm[t] for t in aliased)
    f_stem = math.fsum(_STEM_MATCH_WEIGHT * qwm[t] for t in stemmed)
    shared = (
        f_exact
        + f_alias
        + f_stem
        + math.fsum(0.5 * w(t) for t in ctx_shared | ctx_stem | concept_hits)
    )
    wcand = min(1.0, shared / max(math.fsum(cw(t) for t in ct), 1e-6))
    wquery = min(
        1.0,
        (
            f_exact
            + f_alias
            + f_stem
            + math.fsum(0.5 * w(t) for t in concept_hits)
        )
        / max(math.fsum(qwm[t] for t in qt), 1e-6),
    )
    return 0.6 * wcand + 0.4 * wquery


_Q_WIDTH_RE = re.compile(
    r"(?:\b(?:шир(?:очина|ина|\.)?|ш\.?)\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(мм|см|м|mm|cm|m)?|"
    r"(\d+(?:[.,]\d+)?)\s*(мм|см|м|mm|cm|m)\s*широк\w*)",
    re.I,
)
_Q_DEPTH_RE = re.compile(
    r"\b(?:дълб(?:очина|\.)?|дъл\.?|h\s*=)\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(мм|см|м|mm|cm|m)?",
    re.I,
)
_Q_THICK_RE = re.compile(
    r"\b(?:деб(?:елина|\.)?|(?:ср\.?\s*)?дълбочина\s+на\s+фрезоване)\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*(мм|см|м|mm|cm|m)?",
    re.I,
)
_C_DEPTH_RANGE_RE = re.compile(
    r"дълб\.?\s*(?:до\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*[-–÷]\s*(\d+(?:[.,]\d+)?))",
    re.I,
)
_C_WIDTH_RANGE_RE = re.compile(
    r"шир\.?\s*(?:до\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*[-–÷]\s*(\d+(?:[.,]\d+)?))",
    re.I,
)


def _to_meters(val_str: str, unit_str: str | None) -> float:
    v = float(val_str.replace(",", "."))
    u = (unit_str or "м").lower()
    if u in ("мм", "mm"):
        return v / 1000.0
    if u in ("см", "cm"):
        return v / 100.0
    return v


def _extract_dim_axes(text: str | None) -> dict[str, float]:
    """Extract explicit width/depth/thickness in meters from a KCC description."""
    if not text:
        return {}
    axes: dict[str, float] = {}
    mw = _Q_WIDTH_RE.search(text)
    if mw:
        if mw.group(1):
            axes["width"] = _to_meters(mw.group(1), mw.group(2))
        elif mw.group(3):
            axes["width"] = _to_meters(mw.group(3), mw.group(4))
    md = _Q_DEPTH_RE.search(text)
    if md:
        axes["depth"] = _to_meters(md.group(1), md.group(2))
    mt = _Q_THICK_RE.search(text)
    if mt:
        axes["thick"] = _to_meters(mt.group(1), mt.group(2))
    return axes


def _range_bucket_delta(q_axes: dict[str, float], cand_name: str | None) -> float:
    """Score delta when a norm title declares numeric range buckets (e.g. 'дълб. 0-2; шир.0,6-1,2')."""
    if not q_axes or not cand_name:
        return 0.0
    delta = 0.0
    if "depth" in q_axes:
        qd = q_axes["depth"]
        md = _C_DEPTH_RANGE_RE.search(cand_name)
        if md:
            if md.group(1):
                hi = float(md.group(1).replace(",", "."))
                delta += 0.04 if qd <= hi else -0.05
            else:
                lo = float(md.group(2).replace(",", "."))
                hi = float(md.group(3).replace(",", "."))
                delta += 0.04 if (lo <= qd <= hi) else -0.05
    if "width" in q_axes:
        qw = q_axes["width"]
        mw = _C_WIDTH_RANGE_RE.search(cand_name)
        if mw:
            if mw.group(1):
                hi = float(mw.group(1).replace(",", "."))
                delta += 0.04 if qw <= hi else -0.05
            else:
                lo = float(mw.group(2).replace(",", "."))
                hi = float(mw.group(3).replace(",", "."))
                delta += 0.04 if (lo <= qw <= hi) else -0.05
    return delta


def _inclusion_tokens(qt: frozenset[str], stems: tuple[str, ...]) -> frozenset[str]:
    """Query tokens covered by canonical_work's inclusion stems
    ('брава' <- 'брав'): detail vocabulary, discounted at score time."""
    return frozenset(
        t for t in qt
        if any(t.startswith(s) or s.startswith(t) for s in stems)
    )


def _token_grams(tok: str) -> list[str]:
    return [tok[i:i + 3] for i in range(max(len(tok) - 2, 0))]


async def norm_candidates(
    session: AsyncSession,
    description: str,
    unit: str | None = None,
    *,
    context: str | None = None,
    books: frozenset[int] | None = None,
    books_only: frozenset[int] | None = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Score oe_norm_task rows against a position description.

    ``context`` is the position's section title (e.g. 'I. Демонтажни
    работи'): its tokens corroborate candidates at half weight and its
    work family (demolition/installation/repair) penalises norms that
    declare a different job - a демонтаж line under a демонтаж section
    should never be answered by монтаж norms alone.

    ``books`` are the bill headers' anchored book_ids: candidates from an
    anchored book score a boost - the header already declared the family.
    The anchor re-ranks, never filters: out-of-book candidates keep their
    score and stay visible, because a misgrouped bill line is exactly the
    case a hidden match would make undetectable.

    ``books_only`` is the operator's own book pick ('Раздел → книги' is a
    dropdown now, not a verdict): the recall gate is bypassed and EVERY
    norm in the picked book(s) is scored against the line - browsing a
    book must surface its norms even when the line's vocabulary never
    shared a gram with them. Rows scoring zero are kept at the tail so
    the dropdown still shows the book, ranked by unit compatibility.

    Returns up to ``limit`` candidates ordered by score, each
    ``{jifwr, name, unit, book_id, book_name, group_id, score,
    unit_compatible, book_anchored}``. ``unit_compatible=False`` rows are
    kept only when nothing compatible exists - shown so the operator can
    still see near-misses, but never ranked above a dimensionally right
    norm.
    """
    qtoks = _tokens(description)
    qtoks = frozenset(t for t in qtoks if len(t) >= _MIN_TOKEN_LEN)
    if not qtoks and books_only is None:
        return []
    _breath = _LoopBreath()

    # Per query token: tasks whose name_norm contains it as substring have
    # every gram of that token in their shingle set (same argument v50 made
    # for the corpus table). Intersect per-token posting lists, union the
    # token hits: candidates = tasks sharing at least one whole token.
    # Register-bridge roots join the recall the same way - a token's whole
    # synonym group contributes its surface forms, otherwise 'почистване'
    # could never reach a norm that only ever says 'изсичане'.
    # Compound-phrase bridges: 'парна баня' implies the влагоустойчив/
    # санитарни register no single token carries - surfaces join recall
    # owned by their trigger token (coverage groups stay honest: a влаж*
    # norm needs another REAL line token too, so steam machinery is not
    # rescued by the bridge and the bridge alone cannot conjure hits).
    concept = dict(_context_roots(qtoks))
    qobj_early = _cached_canonical_obj(description)
    if qobj_early:
        fam_stems = _family_stems(qobj_early)
        if fam_stems and not any(
            any(qt.startswith(fs) or fs.startswith(qt) for fs in fam_stems)
            for qt in qtoks
        ):
            obj_grp = f"__obj__:{qobj_early}"
            for fs in fam_stems:
                concept.setdefault(fs, obj_grp)

    # The IDF pass also mints the vocabulary indexes (_vocab_cache /
    # _fold_map / _fold_sorted) the orphan-token expansion and the kom
    # heading arm need below - one table pass per process.
    idf = await _token_idf(session)
    ctx_toks = frozenset()
    if context:
        ctx_toks = frozenset(
            t
            for t in _tokens(context)
            if len(t) >= _MIN_TOKEN_LEN
            and t not in _ANCHOR_DROP
            and not _is_op_token(t)
        ) - qtoks

    if books_only is not None:
        # Operator book browse: no gram gate - the whole book is scored,
        # so a line whose words never intersect the book's register still
        # shows what the book holds (zero-score rows rank last).
        rows = (
            await session.execute(
                text(
                    "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
                    "t.name_norm, b.name AS book_name "
                    "FROM oe_norm_task t "
                    "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                    "WHERE t.book_id = ANY(:bids)"
                ),
                {"bids": sorted(books_only)},
            )
        ).all()
    else:
        recall_toks = set(qtoks) | set(concept)
        for tok in qtoks:
            for g in _syn_groups(tok):
                recall_toks.update(r for r in _NORM_SYN_GROUPS[g] if len(r) >= 4)
        # Orphan line words expand onto the book's folded-prefix
        # neighbours: 'улеи' is absent verbatim, but 'улей' IS book
        # vocabulary - its gram arm then counts coverage for the owner.
        orphan_owner: dict[str, str] = {}
        # sorted iteration (F12): orphan ownership must not follow set/hash order
        for tok in sorted(qtoks):
            if _now() >= _breath.deadline:
                await _breath.tick()
            if len(tok) >= 4 and tok not in _vocab_cache:
                for nb in sorted(_vocab_neighbors(tok, _fold_map, _fold_sorted)):
                    if nb not in recall_toks:
                        recall_toks.add(nb)
                        orphan_owner[nb] = tok
        hits: set[str] = set()
        if recall_toks:
            grp_of: dict[str, str] = {t: t for t in qtoks}
            for tok in sorted(qtoks):  # F12: a root shared by two words gets a fixed owner
                for g in _syn_groups(tok):
                    for r in _NORM_SYN_GROUPS[g]:
                        grp_of.setdefault(r, tok)
            for r, owner in concept.items():
                grp_of.setdefault(r, owner)
            for r, owner in orphan_owner.items():
                grp_of.setdefault(r, owner)

            if _task_rows_cache:
                # Fast in-memory posting recall over all 68k norms: group tokens by
                # owner group, union at most the 2 rarest postings per group, and
                # skip ultra-frequent generic verbs (df > 2500) unless needed.
                by_grp_toks: dict[str, list[str]] = {}
                for tok in sorted(recall_toks):
                    if tok in _EVIDENCE_DROP:
                        continue
                    by_grp_toks.setdefault(grp_of.get(tok, tok), []).append(tok)
                if not by_grp_toks:
                    for tok in sorted(recall_toks):
                        by_grp_toks.setdefault(grp_of.get(tok, tok), []).append(tok)

                j_groups: dict[str, set[str]] = {}
                j_idf_sum: dict[str, float] = {}
                for grp, gtoks in by_grp_toks.items():
                    if _now() >= _breath.deadline:
                        await _breath.tick()
                    w_grp = idf.get(grp, 4.0)
                    # Sort group tokens by posting size ascending (prefer specific matches)
                    # (size, token) total order (F12): equal-size postings used to
                    # tie in list order, so [:3] picked a different set per run.
                    gtoks_with_p = sorted(
                        (
                            (len(p), t, p)
                            for t in gtoks
                            if (p := _task_tok_postings.get(t)) and len(p) <= 3500
                        ),
                        key=lambda x: (x[0], x[1]),
                    )
                    if not gtoks_with_p:
                        # Fallback to prefix/neighbor lookup only when no direct token hit exists
                        for t in gtoks[:2]:
                            if len(t) >= 4:
                                for vtok in sorted(_vocab_neighbors(t, _fold_map, _fold_sorted)):
                                    if t in vtok or vtok.startswith(t[:4]):
                                        p_set = _task_tok_postings.get(vtok)
                                        if p_set and len(p_set) <= 2500:
                                            gtoks_with_p.append((len(p_set), vtok, p_set))
                    grp_js: set[str] = set()
                    for _, _t, p_set in gtoks_with_p[:3]:
                        grp_js |= p_set
                        if len(grp_js) >= 1200:
                            break
                    for j in grp_js:
                        if _now() >= _breath.deadline:
                            await _breath.tick()
                        gs = j_groups.get(j)
                        if gs is None:
                            j_groups[j] = {grp}
                            j_idf_sum[j] = w_grp
                        else:
                            gs.add(grp)
                            j_idf_sum[j] += w_grp

                min_g = min(2, len(qtoks))
                ranked_js = [
                    (len(gs), round(j_idf_sum.get(j, 0.0), 3), j)
                    for j, gs in j_groups.items()
                    if len(gs) >= min_g
                ]
                ranked_js.sort(key=lambda x: (-x[0], -x[1], x[2]))
                hits.update(j for _, _, j in ranked_js[:_RECALL_CAP])
                if len(hits) < _RECALL_FLOOR:
                    ranked_all = sorted(
                        ((len(gs), round(j_idf_sum.get(j, 0.0), 3), j) for j, gs in j_groups.items()),
                        key=lambda x: (-x[0], -x[1], x[2]),
                    )
                    hits.update(j for _, _, j in ranked_all[:_RECALL_CAP])
            else:
                parts = []
                args: dict[str, Any] = {}
                for i, tok in enumerate(sorted(recall_toks)):
                    grams = _token_grams(tok)
                    parts.append(
                        f"SELECT jifwr, :p{i} AS grp FROM oe_norm_task_gram "
                        f"WHERE gram = ANY(:g{i}) GROUP BY jifwr "
                        f"HAVING count(DISTINCT gram) = :n{i}"
                    )
                    args[f"g{i}"] = grams
                    args[f"n{i}"] = len(set(grams))
                    args[f"p{i}"] = grp_of.get(tok, tok)
                recall_sql = (
                    "SELECT jifwr FROM ("
                    + " UNION ALL ".join(parts)
                    + ") u GROUP BY jifwr "
                    "HAVING count(DISTINCT grp) >= :min_g "
                    "ORDER BY count(DISTINCT grp) DESC, jifwr "
                    "LIMIT :cap"
                )
                rows = (
                    await session.execute(
                        text(recall_sql),
                        {**args, "min_g": min(2, len(qtoks)), "cap": _RECALL_CAP},
                    )
                ).all()
                hits.update(r[0] for r in rows)
                if len(hits) < _RECALL_FLOOR and len(qtoks) >= 2:
                    rows = (
                        await session.execute(
                            text(recall_sql),
                            {**args, "min_g": 1, "cap": _RECALL_CAP},
                        )
                    ).all()
                    hits.update(r[0] for r in rows)
        # The printed group tree (oe_norm_kom): line+section words score
        # every heading the way anchor_books scores book subjects, and a
        # matched heading's jifwr-prefix family joins the pool - recall
        # only, members earn rank on their own tokens (the lift variant
        # flooded the drawer on every common-word heading hit).
        qt_h = _evidence_tokens(qtoks | ctx_toks)
        if qt_h and len(hits) < 16:
            kom = await _kom_index(session)
            if kom["headings"]:
                tok_post = kom.get("tok_post") or {}
                if tok_post:
                    cand_h_idxs: set[int] = set()
                    for t in qt_h:
                        cand_h_idxs |= tok_post.get(t, set())
                        if len(t) >= 4:
                            cand_h_idxs |= tok_post.get(t[:4], set())
                        for g in _syn_groups(t):
                            for r in _NORM_SYN_GROUPS[g]:
                                if len(r) >= 4:
                                    cand_h_idxs |= tok_post.get(r[:4], set())
                    target_headings = [kom["headings"][i] for i in cand_h_idxs]
                else:
                    target_headings = kom["headings"]
                # Materialize before sorting so the per-heading _score pass
                # can yield - a genexpr inside sorted() would hold the loop.
                _scored_h: list[tuple[float, str]] = []
                for h in target_headings:
                    if _now() >= _breath.deadline:
                        await _breath.tick()
                    _scored_h.append((_score(qt_h, h["toks"], idf, _idf_n), h["pref"]))
                scored_h = sorted(_scored_h, key=lambda x: (-x[0], x[1]))
                for sc, pref in scored_h[:_KOM_HEADING_TOP]:
                    if sc < _KOM_HEADING_FLOOR or len(hits) >= _RECALL_CAP:
                        break
                    for j_kom in kom["jpref"].get(pref, ()):
                        hits.add(j_kom)
                        if len(hits) >= _RECALL_CAP:
                            break
        if not hits:
            return []

        if _task_rows_cache:
            rows = [
                _task_rows_cache[j]
                for j in sorted(hits)
                if j in _task_rows_cache
            ]
        else:
            rows = (
                await session.execute(
                    text(
                        "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
                        "t.name_norm, b.name AS book_name "
                        "FROM oe_norm_task t "
                        "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                        "WHERE t.jifwr = ANY(:ids)"
                    ),
                    {"ids": sorted(hits)},
                )
            ).all()

    q_core = _core_tokens(description)
    qdown = qtoks - q_core
    q_specs = _cached_extract_specs(description)
    q_spec_line = description if q_specs else None
    head_desc = _KCC_TAIL_CUT_RE.sub("", description or "").strip() or description
    line_ops = _op_families(head_desc) or _op_families(description)
    q_ops = line_ops if len(line_ops) == 1 else _op_families(context)
    q_ops = q_ops if len(q_ops) == 1 else frozenset()
    q_evid = _evidence_tokens(qtoks) or qtoks
    q_syn_union = frozenset(g for t in q_evid for g in _syn_groups(t))
    concept_fset = frozenset(concept)
    out = []
    for r in rows:
        if _now() >= _breath.deadline:
            await _breath.tick()
        ctoks = _task_ctoks_cache.get(r[0]) or frozenset((r[5] or "").split())
        s_full = _score(
            qtoks, ctoks, idf, _idf_n, qdown, ctx_toks, concept_fset
        )
        s = s_full
        if q_core and q_core != qtoks and s_full < 0.85:
            s = max(
                s_full,
                _score(q_core, ctoks, idf, _idf_n, qdown, ctx_toks, concept_fset),
            )
        if s <= 0 and books_only is None:
            continue
        if (
            books_only is None
            and q_evid != qtoks
            and _score(q_evid, ctoks, idf, _idf_n, concept=concept_fset) <= 0
        ):
            continue
        op_mismatch = False
        if q_ops:
            c_ops = _op_families(r[1])
            if c_ops and c_ops.isdisjoint(q_ops):
                s *= _OP_MISMATCH_PENALTY
                op_mismatch = True
            elif len(c_ops) == 1:
                s *= _OP_MATCH_BOOST
        elif (
            _verbless_claims_install(line_ops, context)
            and qobj_early
            and "demolition" in _op_families(r[1])
        ):
            # Verbless work-order line: the op-family check above never
            # ran (line and context name no job), yet a demolition norm
            # still declares a different job than delivery+install.
            s *= _OP_MISMATCH_PENALTY
            op_mismatch = True
        out.append({
            "jifwr": r[0], "name": r[1], "unit": r[2],
            "book_id": r[3], "group_id": r[4],
            "book_name": r[6],
            "name_norm": r[5],
            "book_anchored": bool(
                (books and r[3] in books)
                or (books_only and r[3] in books_only)
            ),
            "op_mismatch": op_mismatch,
            "spec_conflicts": [],
            "material_conflicts": [],
            "work_conflicts": [],
            "score": min(max(s, 0.0), 0.99),
            "unit_compatible": (
                norm_unit_compatible(r[2], unit)
                or (
                    qobj_early == "foundation"
                    and units_compatible(unit, "м") is True
                    and units_compatible(r[2], "м3") is True
                )
            ),
        })

    out.sort(
        key=lambda c: (c["unit_compatible"], c["score"], c["jifwr"]),
        reverse=True,
    )
    # Keep top 48 lexical survivors before running spec_conflicts, canonical_work, and range-bucket resolution
    if books_only is None and len(out) > 48:
        out = out[:48]
    q_dim_axes = _extract_dim_axes(description)
    if q_spec_line or q_specs:
        for c in out:
            if _now() >= _breath.deadline:
                await _breath.tick()
            conflicts = spec_conflicts(q_spec_line, c["name"]) if q_spec_line else []
            c["spec_conflicts"] = conflicts
            if conflicts:
                c["score"] = round(c["score"] * _SPEC_CONFLICT_PENALTY, 4)
            elif q_specs:
                c_specs = _cached_extract_specs(c["name"])
                agree = sum(1 for cls in q_specs if cls in c_specs)
                if agree:
                    c["score"] = min(0.99, c["score"] * (1.0 + _SPEC_AGREE_BOOST * min(agree, 2)))
    # Material identity conflicts: lexical twins built on a different
    # material ("пясъчен слой" vs "чакълеста подложка") are penalised, not
    # vetoed - the wrong-material norm stays visible for the operator but
    # never outranks a material-agreeing rival. Silence is neutral: a norm
    # that names no material is weaker evidence, not wrong work.
    q_mats = frozenset(_cached_canonical_work(description).materials or ())
    if q_mats:
        for c in out:
            if _now() >= _breath.deadline:
                await _breath.tick()
            # Same rival-material law as precedent_suggestions (2026-12-03):
            # a conflict fires only when each side names a material the other
            # does not cover, never when a candidate is silent on a secondary material.
            c["material_conflicts"] = _rival_material_conflicts(q_mats, c["name"])
            if c["material_conflicts"]:
                c["score"] = round(c["score"] * _SPEC_CONFLICT_PENALTY, 4)
    # Work and object identity (2026-12-03): a norm that names another work or
    # object ('ПЕРВАЗИ ДЪРВЕНИ' for 'демонтаж первази', 'ГЪРНЕ НА СПИРАТЕЛЕН КРАН'
    # for a valve) gets the same nudge and stays visible; Авто-нормирай refuses it.
    for c in out:
        if _now() >= _breath.deadline:
            await _breath.tick()
        c["work_conflicts"] = work_conflicts(description, c["name"], context)
        if c["work_conflicts"]:
            c["score"] = round(c["score"] * _SPEC_CONFLICT_PENALTY, 4)
    qobj = qobj_early
    if qobj:
        for c in out:
            if _now() >= _breath.deadline:
                await _breath.tick()
            cobj = _cached_canonical_obj(c["name"])
            if cobj == qobj and any(w.startswith("object:") for w in c["work_conflicts"]):
                # the shared object word is the complement of another head noun -
                # the very misreading the same-object boost would reward
                pass
            elif cobj == qobj and _object_kind_verdict(description, c["name"])[0] == "unproven":
                # the line names a kind of the object and the norm names none: it shares the family,
                # not the proven thing - no same-object boost (2026-12-04; the boost used to lift every
                # norm of the family over the auto-apply floor: 'заземление с един кол' took
                # 'ЗАЗЕМЛЕНИЕ НА ТЕЛЕФОНЕН КАБЕЛ')
                pass
            elif cobj == qobj:
                boosted = c["score"] * (1.0 + 0.8 * (1.0 - c["score"]))
                if (
                    c["unit_compatible"]
                    and not c["op_mismatch"]
                    and not c["spec_conflicts"]
                    and not c["material_conflicts"]
                    and not c["work_conflicts"]
                    and boosted >= 0.45
                ):
                    boosted = max(boosted, min(0.96, 0.75 + 0.25 * c["score"]))
                c["score"] = min(boosted, 0.99)
            elif cobj is not None and cobj != qobj:
                c_toks = frozenset(
                    t for t in (c.get("name_norm") or "").split()
                    if not _NORM_MAT_OR_SPEC_RE.match(t)
                )
                q_non_mat = frozenset(
                    t for t in q_evid if not _NORM_MAT_OR_SPEC_RE.match(t)
                )
                q_obj_syns = frozenset(g for t in q_non_mat for g in _syn_groups(t))
                c_syns = frozenset(g for t in c_toks for g in _syn_groups(t))
                if not (q_obj_syns & c_syns):
                    c["score"] = c["score"] * 0.25
    if q_dim_axes:
        for c in out:
            if _now() >= _breath.deadline:
                await _breath.tick()
            r_delta = _range_bucket_delta(q_dim_axes, c["name"])
            if r_delta != 0.0:
                c["score"] = min(0.99, max(0.01, c["score"] + r_delta))
        out.sort(
            key=lambda c: (c["unit_compatible"], c["score"], c["jifwr"]),
            reverse=True,
        )

    # Section anchor: the bill's headers declared a work family; norms
    # from the anchored book(s) get a proportional lift. Re-ranking only
    # - unanchored candidates keep their evidence and stay in the list.
    if books and books_only is None:
        for c in out:
            if _now() >= _breath.deadline:
                await _breath.tick()
            # The anchor lifts candidates in the declared family; a norm
            # that names a different job does not ride it even when the
            # KCC misfiling put its book on the anchored list.
            if c["book_anchored"] and not c["op_mismatch"]:
                c["score"] = c["score"] * (1.0 + 0.45 * (1.0 - c["score"]))
        out.sort(
            key=lambda c: (c["unit_compatible"], c["score"], c["jifwr"]),
            reverse=True,
        )

    # доставка+монтаж lines: the line's price INCLUDES the delivered item,
    # so a norm that names only the install and carries no material row
    # covering the object is half an answer - it cannot mint the line's
    # price alone (the apply contract already forces a supply pick). The
    # norm name itself never says 'доставка' - the recipe is where the
    # material lives - so coverage is judged on the recipe's MATERIAL rows
    # (group_id=1) naming the object's family stems. Uncovered candidates
    # stay visible but sink with a flag; a covered recipe always outranks.
    if _is_composite_supply_line(description):
        stems = _composite_line_stems(description)
        if stems and out:
            covered = await _recipe_material_covers(
                session, [c["jifwr"] for c in out], stems
            )
            for c in out:
                if _now() >= _breath.deadline:
                    await _breath.tick()
                c["supply_missing"] = c["jifwr"] not in covered
                if c["supply_missing"]:
                    c["score"] = round(
                        c["score"] * _SUPPLY_MISSING_PENALTY, 4
                    )
            out.sort(
                key=lambda c: (c["unit_compatible"], c["score"], c["jifwr"]),
                reverse=True,
            )

    # Machinery demand (2026-12-03): the line names work that cannot be done
    # without a machine (a luminaire on a 9 m pole, a mechanized trench, a
    # pole taken down). A norm whose recipe lists no machinery (group 2) is
    # half an answer for it - flagged and nudged below a machine-carrying
    # rival, never hidden: the book may simply not list the lift.
    demand = machinery_demand(description)
    if demand and out:
        rec_map, _ = await _ensure_resrec_cache(session)
        for c in out:
            c["machinery_demand"] = sorted(demand)
            c["machinery_missing"] = not any(
                g == 2 for _k, g, _q in rec_map.get(c["jifwr"], ())
            )
            if c["machinery_missing"]:
                c["score"] = round(c["score"] * _MACHINERY_MISSING_PENALTY, 4)

    # Final order reflects every adjustment above: spec/material penalties
    # and boosts only change scores - without this pass a penalised row
    # could still surface above its rival when no later stage re-sorted.
    out.sort(
        key=lambda c: (c["unit_compatible"], c["score"], c["jifwr"]),
        reverse=True,
    )
    for c in out:
        if _now() >= _breath.deadline:
            await _breath.tick()
        c["score"] = round(c["score"], 4)
    if books_only is None:
        out = [c for c in out if c["score"] >= _NORM_DISPLAY_FLOOR]
    return await _collapse_variant_families(session, out, qtoks, limit)


# A composite line's norm whose recipe does not repeat the object material
# gets only a mild tie-break nudge (0.92), never a 0.25 amputation - an
# install norm is still the right semantic work recipe.
_SUPPLY_MISSING_PENALTY = 0.92

# A recipe with no machinery for a line whose work needs a machine
# (machinery.machinery_demand): the same mild nudge - visible, outranked by
# a machine-carrying rival of similar evidence, never removed.
_MACHINERY_MISSING_PENALTY = 0.92


def _composite_line_stems(line_text: str) -> frozenset[str]:
    """Object stems for a 'доставка и монтаж' line - the delivered thing.

    Family stems when the object resolves; otherwise the line's own
    long tokens minus operation words ('тръби' survives 'Дост.и монтаж
    на полипроп. тръби - F75').
    """
    obj = _cached_canonical_obj(line_text)
    return _family_stems(obj) or frozenset(
        t
        for t in _tokens(comma_head(line_text))
        if len(t) >= 4 and t not in _OP_TOKENS
    )


def _is_composite_supply_line(line_text: str | None) -> bool:
    """'Доставка и монтаж на X' - the price must include the item."""
    return bool(
        line_text and declares_supply(line_text) and _names_work(line_text)
    )


async def _recipe_material_covers(
    session: AsyncSession,
    jifwrs: list[str],
    stems: frozenset[str],
) -> set[str]:
    """The jifwrs whose recipe holds a MATERIAL row naming a stem."""
    if not jifwrs or not stems:
        return set()
    if _resrec_cache is not None and _res_mat_names_cache is not None:
        stem_list = sorted(stems)
        covered: set[str] = set()
        for j in jifwrs:
            for k, g, _ in _resrec_cache.get(j, ()):
                if g == 1:
                    nm = _res_mat_names_cache.get(k, "")
                    if nm and any(s in nm for s in stem_list):
                        covered.add(j)
                        break
        return covered
    rows = (
        await session.execute(
            text(
                "SELECT DISTINCT r.jifwr FROM oe_norm_resrec r "
                "JOIN oe_norm_res s ON s.kod = r.kod AND s.group_id = r.group_id "
                "WHERE r.jifwr = ANY(:ids) AND r.group_id = 1 "
                "AND translate(s.name, :cyru, :cyrl) LIKE ANY(:pats)"
            ),
            {
                "ids": list(jifwrs),
                "cyru": _CYR_UPPER,
                "cyrl": _CYR_LOWER,
                "pats": [f"%{s}%" for s in sorted(stems)],
            },
        )
    ).all()
    return {r[0] for r in rows}


# ── Compound lines: one bill position can be several works ──────────────
#
# 'Почистване на терени за затревяване; премахване на храсталачна
# растителност; заравняване на терена и почвоподготовка' is ONE position
# whose unit price must equal the SUM of each element's norm. The
# semicolon split alone is wrong though - a tender line also uses ';' for
# spec continuations ('Захранване 1 x 220-240V; Мощност 72 W'). A clause
# starts a new work element when it leads with a work verb/deverbal noun
# and isn't a parameter continuation; spec tails re-attach to the element
# they qualify.

_CLAUSE_SEP_RE = re.compile(r"\s*;\s*")

# Parameter-key words that open a spec clause - 'Мощност 72 W' or
# 'Захранване 220-240V' describe the previous element, they don't start
# one. 'захранване' would otherwise pass the -ване work-noun test.
_SPEC_HEAD_RE = re.compile(
    r"(захранване|мощност|напрежение|налягане|дебит|дължина|ширина|височина|"
    r"дебелина|диаметър|сечение|клас|тип|материал|цвят|държач|резолюция|"
    r"изработен|изпълнен|съгласно|включително|размери|размер|тегло|обем|"
    r"производител|еквивалент|производств|покритие|светлин|цветна)\b",
    re.IGNORECASE,
)

# A deverbal head noun marks a work element: почистване/премахване/
# заравняване/засаждане/направа/резитба. Checked against the clause's own
# opening token only - 'храсталачна растителност' inside a clause is a
# noun phrase, not a work head.
_WORK_NOUN_RE = re.compile(
    r"^\s*[а-яa-z-]*?(ване|ане|ене|ние|тба|жба|рба|ния)\b", re.IGNORECASE
)


# Bare work nouns that do not carry the -ване/-ние deverbal suffix but are
# unambiguous work operations at clause head ('извоз на земна маса').
_BARE_WORK_HEADS = frozenset({
    "извоз", "износ", "насип", "изкоп", "товарене", "засип",
    "обсип", "превоз", "дърпане", "надсип", "пренас",
})


def _is_work_head(text: str) -> bool:
    n = normalize_text(text)
    return bool(
        _WORK_NOUN_RE.match(n)
        or _op_families(text)
        or n.split(" ", 1)[0] in _BARE_WORK_HEADS
    )


def _clause_is_work(clause: str) -> bool:
    """Whether a ';' clause declares a new work element vs a spec tail."""
    cl = clause.strip()
    if not cl:
        return False
    if _op_families(cl):
        return True
    if _SPEC_HEAD_RE.search(cl):
        return False
    n = normalize_text(cl)
    return bool(
        _WORK_NOUN_RE.match(n) or n.split(" ", 1)[0] in _BARE_WORK_HEADS
    )


def split_work_clauses(description: str | None) -> list[str]:
    """Decompose a bill line into work elements (>= 1, order preserved).

    Each returned element is text that should carry its own УСН шифър
    allocation; spec continuations are folded back onto the element they
    qualify. A single-verb line returns one element - the common case.

    Comma enumerations decompose too: 'Изрязване, разкъртване и
    възстановяване на асфалтова настилка' is three works sharing one
    object - every segment must lead with a work-deverbal noun and the
    bare heads inherit the trailing ' на <obj>', so 'врата MDF, дъбов
    фурнир' (a spec comma) never splits. A leading доставка folds onto
    the work after it - the delivered object has its own supply model.
    """
    parts = [c.strip() for c in _CLAUSE_SEP_RE.split(description or "") if c.strip()]
    elements: list[str] = []
    for part in parts:
        if _clause_is_work(part) or not elements:
            elements.append(part)
        else:
            elements[-1] += "; " + part
    out: list[str] = []
    for el in elements:
        out.extend(_split_enumeration(el))
    return out


_ENUM_AND_RE = re.compile(r"\s+и\s+")
_ENUM_OBJ_RE = re.compile(r"\bна\s+.+$", re.IGNORECASE)


def _enum_is_work_head(text: str) -> bool:
    return _is_work_head(text)


def _split_enumeration(element: str) -> list[str]:
    """Split 'A, B и C на obj' into per-work element texts (or ``[element]``).

    The Bulgarian enumeration grammar puts 'и' only before the last item,
    so ' и ' is a separator ONLY inside the last comma segment - earlier
    commas already mark the joins. A ' и ' inside an object phrase
    ('дървета и клони') survives because 'клони' fails the work-head test.
    """
    parts = [p.strip() for p in element.split(",") if p.strip()]
    if len(parts) == 1:
        heads = [h.strip() for h in _ENUM_AND_RE.split(parts[0]) if h.strip()]
    else:
        heads = parts[:-1] + [
            h.strip() for h in _ENUM_AND_RE.split(parts[-1]) if h.strip()
        ]
    if len(heads) < 2 or not all(_enum_is_work_head(h) for h in heads):
        return [element]
    # Fold a supply-verb head onto the work that follows: 'Доставка и
    # монтаж на X' is one element - the delivered object is priced by the
    # supply block, not by a норм allocation.
    folded: list[str] = []
    i = 0
    while i < len(heads):
        if _SUPPLY_DECLARE_RE.match(heads[i]) and i + 1 < len(heads):
            folded.append(heads[i] + " " + heads[i + 1])
            i += 2
        else:
            folded.append(heads[i])
            i += 1
    heads = folded
    if len(heads) < 2:
        return [element]
    # Shared object: when the last head carries ' на <obj>', bare heads
    # inherit it ('изрязване, разкъртване и възстановяване на X').
    last_obj = _ENUM_OBJ_RE.search(heads[-1])
    out: list[str] = []
    for h in heads:
        if _ENUM_OBJ_RE.search(h):
            out.append(h)
        elif last_obj is not None:
            out.append(h + " " + heads[-1][last_obj.start():])
        else:
            out.append(h)
    return out


# ── Delivered-object candidates (the доставка half a norm never prices) ──
#
# "Доставка и монтаж на уличен LED осветител 10-29W" is two jobs: the УСН
# norm covers the install recipe; the fixture itself is a невложен
# материал the book deliberately leaves out. When the line declares a
# supply verb, the analysis offers corpus goods cards for that object -
# scored against the line's own object phrase, specs and unit. Candidates
# are evidence the operator picks from, never an auto-applied price.

# Bills abbreviate 'доставка' to 'дост.'/'дос.' (and mistype it 'досавка') -
# the gate has to read all of them. 'дост'/'дос' are gated on a .|space|end
# lookahead so 'достъп' (access), 'доски' (boards) and 'досие' never declare
# a delivery; the same pattern serves the raw search and the normalized
# token loop in _names_work.
_SUPPLY_DECLARE_RE = re.compile(
    r"достав|досавк|снабд|(?:дост|дос)(?=[.\s]|$)", re.IGNORECASE
)


def declares_supply(description: str | None) -> bool:
    """Whether the line's own words price a delivery on top of the work."""
    return bool(description and _SUPPLY_DECLARE_RE.search(description))

# A goods card is a noun phrase ("40 W LED Панел Външен Монтаж" - the op
# word is a trailing mount-type qualifier). A service row prices the JOB:
# it either leads with a work verb ("Доставка и монтаж осветителна тяло")
# or builds "<op> на <object>" anywhere in the text. Both shapes sink
# below goods - picked into a supply slot they would double-count the
# install the recipe already prices.
_SERVICE_ROW_RE = re.compile(
    r"^\s*(?:доставка|доставяне|монтаж|демонтаж|полагане|изграждане|направа|"
    r"ремонт|подмяна|сглобяване|извозване|трасиране|комплектуване)\b|"
    r"\b(?:доставка|доставяне|монтаж|демонтаж|полагане|изграждане|направа|"
    r"ремонт|подмяна|сглобяване|извозване|трасиране|комплектуване)\s+на\b",
    re.IGNORECASE)

# уличен/външен/открит/фасад all claim outdoor-rated goods; the corpus
# writes whichever surface form its merchant used. Folded to one signal
# here - locations stay untouched because their disjoint-sets conflict in
# compare_work, and 'уличен' vs 'външен' must agree, not collide.
_EXTERIOR_RE = re.compile(r"улич|външ|открит|фасад", re.IGNORECASE)

# Work verbs and carry-along words that must not anchor object recall.
_OP_TOKENS = frozenset({
    "доставка", "доставяне", "монтаж", "демонтаж", "полагане", "изграждане",
    "направа", "подмяна", "ремонт", "сглобяване", "извозване", "транспорт",
    "комплектуване", "вкл", "включително",
})


@lru_cache(maxsize=4096)
def _family_stems(family: str | None) -> frozenset[str]:
    """ILIKE recall stems mined from the family's ``object_patterns``
    (systematic-debugging verified: scan extra_object_patterns() so both
    families and extra_objects like pipe/cable/valve/earthwork resolve).
    """
    if not family:
        return frozenset()
    from app.modules.cost_match.work_catalog import extra_object_patterns

    stems: set[str] = set()
    for fam_id, pat in extra_object_patterns():
        if fam_id != family:
            continue
        for lit in re.findall(r"([а-яa-z0-9]{4,})\\w\*", pat, re.IGNORECASE):
            stems.add(lit.lower())
    return frozenset(stems)


def _supply_card_score(
    qt: frozenset[str],
    line_specs: dict[str, set[str]],
    line_text: str,
    q_family: str | None,
    q_exterior: bool,
    line_unit: str | None,
    card_text: str,
    card_unit: str | None,
) -> tuple[float, list[str], list[str]]:
    """Score one corpus row as the delivered object; pure, unit-testable.

    ``line_text`` is the RAW line, not its token join - spec extraction
    needs the hyphen in ``10-29W`` that tokenisation drops. Returns
    (score, flags, spec_conflict_classes); every adjustment is an
    explained judgement in ``flags`` - nothing moves invisibly.
    """
    ct = frozenset(t for t in _tokens(card_text) if len(t) >= _MIN_TOKEN_LEN)
    flags: list[str] = []
    if not qt or not ct:
        return 0.0, flags, []

    exact = qt & ct
    rest = ct - qt
    stemmed = 0
    for t in sorted(qt - ct):
        hit = next((c for c in rest if _stem_match(t, c)), None)
        if hit is not None:
            stemmed += 1
            rest = rest - {hit}
    # A stem hit is real evidence but a hair weaker than the literal token.
    shared = len(exact) + _STEM_MATCH_WEIGHT * stemmed
    containment = shared / len(qt)

    score = containment
    # Same object family is the strongest structural agreement we have.
    c_family = _cached_canonical_obj(card_text)
    if q_family and c_family == q_family:
        score *= 1.6
        flags.append("same_object")
    elif c_family and c_family != q_family:
        score *= 0.5
        flags.append(f"other_object:{c_family}")

    conflicts = spec_conflicts(line_text, card_text) if line_specs else []
    if conflicts:
        score *= 0.4
        flags.extend(f"spec_conflict:{c}" for c in conflicts)
    elif line_specs and (q_family is None or c_family == q_family):
        shared_classes = set(line_specs) & set(_cached_extract_specs(card_text))
        if shared_classes:
            # A card whose declared spec FITS the asked envelope (18W inside
            # 10-29W) is stronger evidence than a card silent on the spec.
            score = min(score + 0.07 * len(shared_classes), 0.99)
            flags.append("spec_declared")

    if _SERVICE_ROW_RE.search(card_text):
        score *= 0.4
        flags.append("service_row")
    if q_exterior and _EXTERIOR_RE.search(card_text):
        score = min(score + 0.05, 0.99)
        flags.append("exterior")
    if line_unit and units_compatible(line_unit, card_unit) is False:
        score *= 0.4
        flags.append("unit_mismatch")
    return min(score, 0.99), flags, conflicts


async def supply_candidates(
    session: AsyncSession,
    description: str,
    unit: str | None = None,
    *,
    limit: int = 8,
    include_cards: bool = False,
) -> dict[str, Any] | None:
    """Corpus goods cards for the object a доставка clause prices."""
    if not declares_supply(description):
        return None
    head = comma_head(description)
    qwork = canonical_work(description)
    countable = units_compatible(unit, "бр.") is True
    if not include_cards:
        return {
            "declared": True,
            "object_phrase": head,
            "object": qwork.object,
            "quantity": "1",
            "quantity_assumed": not countable,
            "candidates": [],
            "near_misses": [],
        }
    qt = frozenset(
        t for t in head.split()
        if len(t) >= _MIN_TOKEN_LEN and t not in _OP_TOKENS
    )
    q_specs = comparable_specs(description)
    q_exterior = bool(_EXTERIOR_RE.search(description))

    pats = sorted(
        {f"%{t}%" for t in qt}
        | {f"%{s}%" for s in _family_stems(qwork.object)}
    )
    candidates: list[dict[str, Any]] = []
    if pats:
        rows = (
            await session.execute(
                text(
                    "SELECT id, code, description, unit, rate, currency "
                    "FROM oe_costs_item "
                    "WHERE is_active AND rate IS NOT NULL "
                    "AND (description ILIKE ANY(:pats) OR code ILIKE ANY(:pats)) "
                    "LIMIT 250"
                ),
                {"pats": pats},
            )
        ).mappings().all()
        # The corpus keeps merchant-twin cards under two codes (ОБЩ-/ЕЛ-) -
        # same text at the same price is one option. Keeping the LOWEST code
        # makes the survivor deterministic whatever order the recall returns.
        by_twin: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            score, flags, conflicts = _supply_card_score(
                qt, q_specs, description, qwork.object, q_exterior,
                unit, r["description"] or "", r["unit"],
            )
            if score <= 0.15:
                continue
            key = (normalize_text(r["description"] or ""), str(r["rate"]))
            prev = by_twin.get(key)
            if prev is not None and str(prev["code"]) <= str(r["code"]):
                continue
            by_twin[key] = {
                "cost_item_id": str(r["id"]),
                "code": r["code"],
                "description": r["description"],
                "unit": r["unit"],
                "rate": str(r["rate"]),
                "currency": r["currency"],
                "score": round(score, 4),
                "flags": flags,
                "spec_conflicts": conflicts,
            }
        candidates = list(by_twin.values())
        # Score desc, code asc: equal scores order deterministically.
        candidates.sort(key=lambda c: (-c["score"], c["code"]))

    main = candidates[:limit]
    main_ids = {c["cost_item_id"] for c in main}
    # Same-object goods cards that declare a CONFLICTING spec are a different
    # answer class, not just a lower rank: the 40W panel for a 10-29W line is
    # the near miss an operator may consciously accept. They live in their
    # own list so a deep clean-goods corpus never pushes them out of sight;
    # service rows never qualify - a composite row's conflict is double
    # counting, not a near miss.
    near_misses = [
        c for c in candidates
        if c["cost_item_id"] not in main_ids
        and c["spec_conflicts"]
        and "same_object" in c["flags"]
        and "service_row" not in c["flags"]
    ][:limit]

    countable = units_compatible(unit, "бр.") is True
    return {
        "declared": True,
        "object_phrase": head,
        "object": qwork.object,
        "quantity": "1",
        "quantity_assumed": not countable,
        "candidates": main,
        "near_misses": near_misses,
    }


async def explode_norm(
    session: AsyncSession,
    jifwr: str,
    to_unit: str | None = None,
    *,
    labor_rate: Decimal | str | None = None,
    labor_currency: str | None = None,
) -> dict[str, Any] | None:
    """One norm's recipe as priced-or-flagged components.

    Per recipe line: ``quantity`` is the per-unit consumption
    (``qty * koef``); ``rate`` is present only when the res->corpus map row
    is ``resolved`` or operator-picked. ``candidates`` carry the
    auto-mapper's shortlist for ambiguous/unresolved rows.

    ``labor_rate`` is the project's flat часова ставка (the Показатели
    layer): every awarded bid prices all labor at one rate, so group-0
    rows the map left unresolved price at the project rate, marked
    ``rate_source='project_rate'``. An operator or auto-mapped rate still
    wins - the project rate is the floor, not an override.

    ``to_unit`` rescales the recipe onto the position's unit: a norm
    written per ``10м2`` serving a ``м2`` line multiplies every quantity
    by ``unit_rate_factor`` (0.1). The raw norm quantity stays on the row
    as ``norm_quantity`` next to ``unit_factor`` so the conversion is
    auditable, never folded silently. Units that won't convert report
    ``unit_factor=None`` unscaled - the caller decides whether the
    mismatch is honest near-miss evidence or a rejection.
    """
    task = (
        await session.execute(
            text("SELECT jifwr, name, unit, book_id, group_id FROM oe_norm_task WHERE jifwr = :j"),
            {"j": jifwr},
        )
    ).mappings().first()
    if task is None:
        return None
    flat_labor = _dec(labor_rate)

    # Scale recipe quantities onto the bill line's unit. Known-convertible
    # pairs get their true factor; identical/blank units factor 1; units
    # with no honest conversion stay unscaled and flagged, not guessed.
    factor: Decimal = Decimal(1)
    factor_known = True
    if to_unit:
        f = unit_rate_factor(task["unit"], to_unit)
        if f is not None:
            factor = f
        elif (task["unit"] or "").strip():
            # Same dimension is not proof that a rate conversion exists:
            # a machine shift and a machine hour are both time, but without
            # a declared shift length their prices cannot be rescaled. The
            # same rule rejects an unrecognised norm unit instead of letting
            # it through with factor 1.
            factor_known = False

    rows = (
        await session.execute(
            text(
                """
                SELECT rr.ordinal, rr.group_id, rr.kod, rr.qty, rr.koef,
                       s.name AS res_name, s.unit AS res_unit,
                       s.price AS res_price, s.price_currency AS res_cur,
                       s.edited AS res_edited,
                       m.status AS map_status, m.method AS map_method,
                       m.costs_code, m.matched, m.candidates
                FROM oe_norm_resrec rr
                JOIN oe_norm_res s ON s.kod = rr.kod AND s.group_id = rr.group_id
                LEFT JOIN oe_norm_res_map m ON m.kod = rr.kod AND m.group_id = rr.group_id
                WHERE rr.jifwr = :j
                ORDER BY rr.ordinal
                """
            ),
            {"j": jifwr},
        )
    ).mappings().all()

    # kg-vs-м3 source defect: recipe rows inherit the resource card's unit,
    # but concrete/mortar-family recipes were entered in кг while the card
    # declares м3 ('пясък 645 "м3"' in a B20 batch). The per-row unit is lost
    # at source, so no honest conversion exists - the row is flagged
    # qty_suspect and withheld from the priced sum instead of minting a
    # fictional amount.
    norm_dim_mag = _unit_key(task["unit"])
    mass_sig = any(
        r["group_id"] == 1
        and _mass_sibling_row(r)
        for r in rows
    )

    components: list[dict[str, Any]] = []
    totals = {"labor": Decimal("0"), "material": Decimal("0"), "machinery": Decimal("0")}
    priced = 0
    dead_rows = 0
    suspect_rows = 0
    labor_hours = Decimal("0")
    labor_pool: list[dict[str, Any]] | None = None
    for r in rows:
        qty_raw = (r["qty"] or Decimal("0")) * (r["koef"] or Decimal("1"))
        if qty_raw <= 0:
            # Dead recipe row (the source keeps thousands) - it prices
            # nothing, so it counts toward honesty, not components.
            dead_rows += 1
            continue
        qty_suspect = (
            r["group_id"] == 1
            and _qty_suspect(qty_raw, r["res_unit"], norm_dim_mag, mass_sig)
        )
        if qty_suspect:
            suspect_rows += 1
        qty_eff = qty_raw * factor
        if r["group_id"] == 0:
            labor_hours += qty_eff
        status_ = r["map_status"] or "unresolved"
        rate = currency = costs_code = None
        rate_source = None
        is_labor = r["group_id"] == 0
        map_hit = status_ == "resolved" or r["map_method"] == "operator"
        operator_pick = r["map_method"] == "operator"
        # Labor precedence: an explicit OPERATOR pick wins; the project
        # flat ставка outranks a heuristic map row for labor (the crew
        # grades in a norm book - 'ЕЛ.МОНТЬОР' in the cable book's civil
        # section - are placeholders the project's rate replaces). An
        # operator-set price on the RESOURCE card itself (the norm hub
        # writes oe_norm_res.price) outranks everything but the map pick.
        if operator_pick:
            m = r["matched"] or {}
            rate = _dec(m.get("rate"))
            currency = m.get("currency")
            costs_code = r["costs_code"]
            rate_source = "map" if rate is not None else None
        elif r["res_price"] is not None and r["res_edited"]:
            # ``edited`` marks an operator-set price on the resource card
            # (norm hub edit). The unedited case is the Gaudy book's own
            # Ed_Cena list column - 6,757 of 6,829 rows carry the same
            # placeholder constant, so it cannot price the recipe: it
            # surfaces as ``book_rate`` (a hint the operator may overtype)
            # while the row stays unresolved.
            rate = _dec(r["res_price"])
            currency = r["res_cur"] or "EUR"
            rate_source = "resource_price"
        elif is_labor and flat_labor is not None:
            rate = flat_labor
            currency = labor_currency
            rate_source = "project_rate"
        elif map_hit:
            m = r["matched"] or {}
            rate = _dec(m.get("rate"))
            currency = m.get("currency")
            costs_code = r["costs_code"]
            rate_source = "map" if rate is not None else None
        amount = (qty_eff * rate) if rate is not None else None
        kind = _KIND_BY_GROUP.get(r["group_id"], "other")
        if qty_suspect:
            # The rate is real evidence (пясък does sell per м3) but the
            # quantity is wrong, so qty*rate is garbage - show the row and
            # its rate hint, never its amount.
            amount = None
        if amount is not None:
            totals[kind] = totals.get(kind, Decimal("0")) + amount
            priced += 1
        # The map stores candidate descriptions under ``desc``; the trade
        # bridge emits ``description`` - normalize so the UI reads one key.
        cands = [
            {**c, "description": c.get("description") or c.get("desc")}
            for c in (r["candidates"] or [])
        ]
        # Labor rows with no priced link get the trade bridge's suggestions
        # prepended - hints only, the fuzzy candidates (if any) stay after.
        if r["group_id"] == 0 and rate is None:
            if labor_pool is None:
                labor_pool = await _labor_pool(session)
            trade = _labor_suggestions(labor_pool, r["res_name"])
            seen = {c.get("code") for c in cands}
            cands = [t for t in trade if t["code"] not in seen] + cands
        components.append({
            "ordinal": r["ordinal"],
            "kod": r["kod"],
            "group_id": r["group_id"],
            "kind": kind,
            "name": r["res_name"],
            "unit": r["res_unit"],
            "quantity": str(qty_eff.normalize()),
            "norm_quantity": str(qty_raw.normalize()) if factor != 1 else None,
            "unit_factor": str(factor) if factor != 1 else None,
            "status": status_,
            "rate": str(rate) if rate is not None else None,
            # Unedited Ed_Cena list value - never a rate, only a hint the
            # operator can overtype (edited=true promotes it to a real
            # resource_price next pass).
            "book_rate": (
                str(_dec(r["res_price"]))
                if r["res_price"] is not None and not r["res_edited"] else None
            ),
            "book_currency": r["res_cur"] if r["res_price"] is not None and not r["res_edited"] else None,
            "rate_source": rate_source,
            "currency": currency,
            "costs_code": costs_code,
            "qty_suspect": qty_suspect or None,
            "amount": str(amount) if amount is not None else None,
            "candidates": cands if status_ != "resolved" else [],
        })

    return {
        "jifwr": task["jifwr"],
        "name": task["name"],
        "unit": task["unit"],
        "book_id": task["book_id"],
        "group_id": task["group_id"],
        "unit_factor": str(factor) if factor != 1 else None,
        "unit_factor_known": factor_known,
        # The book keeps ~1,065 reference shells - an empty explosion is a
        # missing recipe, not a free norm: say so instead of rendering a
        # blank sheet. ``dead_rows`` counts qty<=0 rows dropped.
        "recipe_missing": not rows,
        "dead_rows": dead_rows,
        "suspect_rows": suspect_rows,
        # Трудомощност per norm unit; the flag fires past a man-week -
        # industrial mega-norms (24846 чч/бр exist) deserve the note.
        "labor_hours": str(labor_hours.normalize()),
        "heavy_labor": labor_hours > Decimal("40"),
        "components": components,
        "totals": {
            "labor": str(totals["labor"]), "material": str(totals["material"]),
            "machinery": str(totals["machinery"]),
            "direct": str(sum(totals.values())),
            "priced": priced, "unpriced": len(components) - priced,
        },
    }


async def explode_allocations(
    session: AsyncSession,
    allocations: list[dict[str, Any]],
    to_unit: str | None = None,
    *,
    labor_rate: Decimal | str | None = None,
    labor_currency: str | None = None,
) -> dict[str, Any] | None:
    """Explode several norms into ONE merged component list.

    A compound bill line ('почистване; премахване; заравняване') takes one
    шифър per work element; the unit price is the sum over all of them.
    ``allocations`` is ``[{"element": <clause index or None>, "jifwr":
    str}]``; every component row keeps ``norm_jifwr`` and its ``element``
    so the audit trail can state which norm covered which clause.

    The same шифър assigned to several elements explodes ONCE - a
    compound-covering norm (the book's own 'разчистване на терена вкл.
    изсичане на храсти') prices all of them from one recipe; exploding it
    per element would multiply the work. Rows from a shared norm carry
    ``covers: [element indexes]`` instead of a single ``element``.

    Returns None when any шифър is unknown - a partial recipe dressed as
    complete is the failure mode this endpoint exists to prevent.
    """
    # Dedup by шифър, first-seen order: each distinct norm contributes
    # its recipe exactly once, tagged with every element it covers.
    groups: dict[str, list[int | None]] = {}
    for a in allocations:
        groups.setdefault(a["jifwr"], []).append(a.get("element"))

    merged: list[dict[str, Any]] = []
    explosions: list[dict[str, Any]] = []
    ordinal = 0
    for jifwr, els in groups.items():
        ex = await explode_norm(
            session, jifwr, to_unit=to_unit,
            labor_rate=labor_rate, labor_currency=labor_currency,
        )
        if ex is None:
            return None
        covers = [e for e in els if e is not None]
        ex["element"] = covers[0] if len(covers) == 1 else None
        explosions.append(ex)
        for c in ex["components"]:
            ordinal += 1
            row = {
                **c,
                "ordinal": ordinal,
                "norm_jifwr": ex["jifwr"],
                "element": ex["element"],
            }
            if len(covers) > 1:
                row["covers"] = covers
            merged.append(row)
    if not explosions:
        return None
    if len(explosions) == 1:
        # Single norm: same payload the one-norm path always returned,
        # with per-row norm_jifwr/element provenance now populated.
        return {**explosions[0], "components": merged}
    totals = {"labor": Decimal("0"), "material": Decimal("0"), "machinery": Decimal("0")}
    priced = 0
    for c in merged:
        if c["amount"] is not None:
            totals[c["kind"]] = totals.get(c["kind"], Decimal("0")) + Decimal(c["amount"])
            priced += 1
    return {
        "jifwr": explosions[0]["jifwr"],
        "jifwrs": [e["jifwr"] for e in explosions],
        "name": " / ".join(e["name"] for e in explosions),
        "unit": to_unit or explosions[0]["unit"],
        # A merged recipe is priced in the position's unit; the per-norm
        # factors ride on their component rows.
        "unit_factor": None,
        "unit_factor_known": all(e.get("unit_factor_known", True) for e in explosions),
        "recipe_missing": all(e.get("recipe_missing") for e in explosions),
        "dead_rows": sum(e.get("dead_rows") or 0 for e in explosions),
        "labor_hours": str(
            sum(Decimal(e.get("labor_hours") or "0") for e in explosions)
        ),
        "heavy_labor": any(e.get("heavy_labor") for e in explosions),
        "components": merged,
        "totals": {
            "labor": str(totals["labor"]), "material": str(totals["material"]),
            "machinery": str(totals["machinery"]),
            "direct": str(sum(totals.values())),
            "priced": priced, "unpriced": len(merged) - priced,
        },
    }


def _dec(v: Any) -> Decimal | None:
    try:
        return Decimal(str(v)) if v not in (None, "") else None
    except Exception:
        return None


# ── Показатели: the СЕК project-parameter sheet ────────────────────────
#
# Every real анализ prices the same way (SZR1193, 57914452, the sector's
# Показатели sheets): direct resources split труд/материали/механизация,
# then percentages on their OWN bases - ТСР% on materials (transport and
# storage of the delivered goods), ДРТ% on labor (the additional labor
# costs every bid declares 70-100%), ДРМ% on machinery, печалба% on the
# resulting себестойност. The generic overhead/risk/profit ladder in
# price_breakdown is a different formula; this is the legal one.
#
# The verified pricing chain (reproduced against BM21 act rows, exact):
#   row amount = RAZNOR x CENA x KOEF          (recipe qty x rate x koef)
#   CDOP  = CTRU·PDT + CMAT·PDM + CMEH·PDX + CCOM·PDC + CUSL·PDU
#   STOJ  = direct + CDOP                      (себестойност)
#   PECAL = STOJ·PP ;  CENA = STOJ + PECAL     (единична цена)
# PD* live per norm, per bill, and per row - a position may override the
# bill's declaration (KOLIC carries its own PD*/PP in the source model).
#
# Stored per bill as ``oe_boq_boq.metadata['sec_params']`` - all strings
# so Decimal precision never meets a JSON float: labor_rate (the flat
# часова ставка every bid declares), tsr_pct (PDM), drt_pct (PDT),
# drm_pct (PDX), pdu_pct (услуги), pdc_pct (комплекти/други), profit_pct.
SEC_PARAM_KEYS = (
    "labor_rate", "tsr_pct", "drt_pct", "drm_pct",
    "pdu_pct", "pdc_pct", "profit_pct",
)

# Median Показатели across the harvested won-tender анализи (000381
# gold.docx per-analysis footers: ДРТ 80 / ДРМ 20 / ТСР 4 / печалба 10;
# Самара + БУЛКОМ П1-П5: 8.50 €/час, 98, 35, 10, 10; анализи.xlsx
# block: 6.50, 98, 15, 14, 10; Каравелов offer: 99, 33, 9, 9). A bill
# that never declares inherits the market median rather than reading a
# legal sheet of zeros - stored sec_params (bill or position level)
# always override these.
SEC_PARAM_DEFAULTS: dict[str, str] = {
    "labor_rate": "8.50",
    "tsr_pct": "10",
    "drt_pct": "98",
    "drm_pct": "33",
    "profit_pct": "10",
}


def read_sec_params(metadata: dict[str, Any] | None) -> dict[str, str] | None:
    """The bill's Показатели from ``oe_boq_boq.metadata``, or None unset."""
    p = (metadata or {}).get("sec_params")
    if not isinstance(p, dict):
        return None
    out = {k: str(p[k]) for k in SEC_PARAM_KEYS if p.get(k) not in (None, "")}
    return out or None


def effective_sec_params(
    bill_meta: dict[str, Any] | None,
    pos_meta: dict[str, Any] | None,
) -> dict[str, str] | None:
    """Bill Показатели with the position's own ``metadata.sec_params``
    merged over them - the source model keeps PD*/PP per row (inherited
    from the object, overridable), so a line that declares its own
    percentages wins key-by-key over the bill's.
    """
    base = read_sec_params(bill_meta) or {}
    over = read_sec_params(pos_meta) or {}
    merged = {**base, **over}
    return merged or None


def sec_params_for_sheet(
    bill_meta: dict[str, Any] | None,
    pos_meta: dict[str, Any] | None,
) -> tuple[dict[str, str], bool]:
    """Показатели for the СЕК sheet: declared (bill+position merge) when
    present, else the won-tender median defaults. Returns (params,
    declared) - ``declared=False`` marks a sheet computed on defaults so
    the UI can label it 'медиана на спечелени анализи' rather than
    pretending the project declared them."""
    declared = effective_sec_params(bill_meta, pos_meta)
    if declared:
        return declared, True
    return dict(SEC_PARAM_DEFAULTS), False


def sec_breakdown(
    components: list[dict[str, Any]],
    params: dict[str, str] | None,
) -> dict[str, Any]:
    """The СЕК unit-price sheet for priced components; Decimal-exact.

    The verified model (reproduced against real act rows):
      CDOP  = CTRU·PDT% + CMAT·PDM% + CMEH·PDX% + CUSL·PDU% + CCOM·PDC%
      STOJ  = direct + CDOP            (себестойност)
      PECAL = STOJ·PP% ;  CENA = STOJ + PECAL
    Buckets: labor/material/machinery map to group 0/1/2; ``service``
    rows and the catch-all ``other`` feed the услуги bucket (PDU%),
    ``assembly`` rows feed комплекти (PDC%). ``components`` are
    explosion rows (``kind`` + ``amount`` + ``quantity``); unpriced rows
    contribute nothing - the caller reports them separately, a partial
    sheet states only what it can prove. Missing params compute as 0%:
    with only a labor rate set the sheet is direct costs plus a печалба
    of zero - the structure is always returned, the numbers are honest
    about which показатели the project declared.

    ``labor_hours`` is the line's total трудомощност - the Σ разходна
    норма over labor rows (чч), the manpower-planner's column.
    """
    p = params or {}
    tsr_pct = _dec(p.get("tsr_pct")) or Decimal("0")
    drt_pct = _dec(p.get("drt_pct")) or Decimal("0")
    drm_pct = _dec(p.get("drm_pct")) or Decimal("0")
    pdu_pct = _dec(p.get("pdu_pct")) or Decimal("0")
    pdc_pct = _dec(p.get("pdc_pct")) or Decimal("0")
    profit_pct = _dec(p.get("profit_pct")) or Decimal("0")

    totals = {"labor": Decimal("0"), "material": Decimal("0"),
              "machinery": Decimal("0"), "service": Decimal("0"),
              "assembly": Decimal("0"), "other": Decimal("0")}
    labor_hours = Decimal("0")
    for c in components:
        amt = _dec(c.get("amount"))
        kind = c["kind"] if c["kind"] in totals else "other"
        if amt is not None:
            totals[kind] += amt
        if c["kind"] == "labor":
            labor_hours += _dec(c.get("quantity")) or Decimal("0")

    labor, mats, mach = totals["labor"], totals["material"], totals["machinery"]
    usl = totals["service"] + totals["other"]
    com = totals["assembly"]
    tsr = mats * tsr_pct / Decimal("100")
    drt = labor * drt_pct / Decimal("100")
    drm = mach * drm_pct / Decimal("100")
    pdu = usl * pdu_pct / Decimal("100")
    pdc = com * pdc_pct / Decimal("100")
    cdop = tsr + drt + drm + pdu + pdc
    direct = labor + mats + mach + usl + com
    self_cost = direct + cdop
    profit = self_cost * profit_pct / Decimal("100")
    unit_rate = self_cost + profit
    return {
        "labor_total": str(labor),
        "materials_total": str(mats),
        "machinery_total": str(mach),
        "usl_total": str(usl),
        "com_total": str(com),
        "other_total": str(usl + com),
        "tsr_pct": str(tsr_pct), "tsr_amount": str(tsr),
        "drt_pct": str(drt_pct), "drt_amount": str(drt),
        "drm_pct": str(drm_pct), "drm_amount": str(drm),
        "pdu_pct": str(pdu_pct), "pdu_amount": str(pdu),
        "pdc_pct": str(pdc_pct), "pdc_amount": str(pdc),
        "cdop_amount": str(cdop),
        "labor_hours": str(labor_hours),
        "direct": str(direct),
        "self_cost": str(self_cost),
        "profit_pct": str(profit_pct), "profit_amount": str(profit),
        "unit_rate": str(unit_rate),
        "formula": "sec",
    }


# ── Authority-assigned шифър ────────────────────────────────────────────
#
# A tender КСС may carry the norm code the authority used (SZR1193's
# 'шифър' column: 8101101010). That code is the legal anchor for the
# line - when our edition holds it, matching is verification; when it
# doesn't (editions diverge only in the tail - 8101101010 vs our
# 8101101100), the shared 6-digit prefix names the same-work family and
# its members are the honest suggestions.
AUTHORITY_FAMILY_PREFIX = 6


async def authority_family_candidates(
    session: AsyncSession,
    jifwr: str,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Norms sharing the authority code's 6-digit section prefix.

    Returns ``[{jifwr, name, unit, book_id, book_name, group_id,
    authority_family}]`` ordered by шифър - NOT token-scored: the anchor
    is the code itself, and the family's members are the substitution
    options an operator verifies.
    """
    digits = re.sub(r"\D", "", jifwr or "")
    if len(digits) < AUTHORITY_FAMILY_PREFIX:
        return []
    rows = (
        await session.execute(
            text(
                "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
                "b.name AS book_name FROM oe_norm_task t "
                "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                "WHERE t.jifwr LIKE :pfx ORDER BY t.jifwr LIMIT :lim"
            ),
            {"pfx": digits[:AUTHORITY_FAMILY_PREFIX] + "%", "lim": limit},
        )
    ).mappings().all()
    return [
        {
            "jifwr": r["jifwr"], "name": r["name"], "unit": r["unit"],
            "book_id": r["book_id"], "group_id": r["group_id"],
            "book_name": r["book_name"], "authority_family": True,
        }
        for r in rows
    ]


async def norm_by_jifwr(session: AsyncSession, jifwr: str) -> dict[str, Any] | None:
    """One task row as a candidate dict, for pinning a chosen code."""
    r = (
        await session.execute(
            text(
                "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
                "b.name AS book_name FROM oe_norm_task t "
                "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                "WHERE t.jifwr = :j"
            ),
            {"j": jifwr},
        )
    ).mappings().first()
    if r is None:
        return None
    return {
        "jifwr": r["jifwr"], "name": r["name"], "unit": r["unit"],
        "book_id": r["book_id"], "group_id": r["group_id"],
        "book_name": r["book_name"],
    }


# oe_norm_book is 60 rows, rewritten only on norm-library reimport (which
# restarts the app) - a process-lifetime cache is correct like _idf_cache.
_book_catalog: list[dict[str, Any]] | None = None


async def book_catalog(session: AsyncSession) -> list[dict[str, Any]]:
    """All 60 norm books ``[{book_id, name}]``, cached per process."""
    global _book_catalog
    if _book_catalog is None:
        _book_catalog = list(
            (
                await session.execute(
                    text("SELECT book_id, name FROM oe_norm_book ORDER BY book_id")
                )
            ).mappings().all()
        )
    return _book_catalog


# The operator's own library browse: the matcher scored the line, but the
# person in front of the screen may know the шифър or the book's wording
# better than the bill does. ``norm_search`` answers THEIR text - the
# same token/gram/synonym machinery, just fed the typed query instead of
# the position description, plus a шифър-prefix path for code lookup.
async def _annotate_search_rows(
    session: AsyncSession,
    out: list[dict[str, Any]],
    line_text: str | None,
) -> list[dict[str, Any]]:
    """Same warnings a scored candidate would carry, on search hits.

    The hub's typed search ranks names; the line still decides what an
    answer must look like - a Ф50 norm on an F75 line gets
    ``spec_conflicts``, an install-only recipe on a 'доставка и монтаж'
    line gets ``supply_missing``. Flags only: search results are the
    operator's browse space, hiding rows would feel like data loss.
    """
    if not line_text or not out:
        return out
    specs = comparable_specs(line_text)
    composite = _is_composite_supply_line(line_text)
    covered: set[str] = set()
    if composite:
        covered = await _recipe_material_covers(
            session,
            [r["jifwr"] for r in out],
            _composite_line_stems(line_text),
        )
    demand = machinery_demand(line_text)
    rec_map: dict[str, Any] = {}
    if demand:
        rec_map, _ = await _ensure_resrec_cache(session)
    for r in out:
        r["spec_conflicts"] = (
            spec_conflicts(line_text, r["name"]) if specs else []
        )
        if composite:
            r["supply_missing"] = r["jifwr"] not in covered
        if demand:
            r["machinery_missing"] = not any(
                g == 2 for _k, g, _q in rec_map.get(r["jifwr"], ())
            )
    return out


async def norm_search(
    session: AsyncSession,
    query: str,
    unit: str | None = None,
    *,
    books: frozenset[int] | None = None,
    line_text: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Search or browse the norm library.

    Digit-leading queries are code prefixes ('8101' -> every 8101xxxx
    шифър); anything else goes through :func:`norm_candidates` so the
    same score/synonym rules apply. ``books`` scopes the search to the
    operator-picked book(s) - the 'Раздел → книги' override doubles as a
    library scope. An empty query inside a book is the browse mode: the
    hub lists the book's norms in шифър order, ``offset`` paging it.
    Returns the candidate dict shape the pickers already render,
    ``score`` null on code-prefix/browse rows.
    """
    q = (query or "").strip()
    if not q:
        # Browse mode is book-scoped only - listing the whole 67k library
        # unscoped is a dump, not a search.
        if not books:
            return []
        rows = (
            await session.execute(
                text(
                    "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
                    "b.name AS book_name FROM oe_norm_task t "
                    "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                    "WHERE t.book_id = ANY(:bids) "
                    "ORDER BY t.jifwr LIMIT :lim OFFSET :off"
                ),
                {"bids": sorted(books), "lim": limit, "off": offset},
            )
        ).mappings().all()
        return await _annotate_search_rows(
            session,
            [
                {
                    "jifwr": r["jifwr"], "name": r["name"], "unit": r["unit"],
                    "book_id": r["book_id"], "group_id": r["group_id"],
                    "book_name": r["book_name"], "score": None,
                    "unit_compatible": norm_unit_compatible(r["unit"], unit),
                }
                for r in rows
            ],
            line_text,
        )
    if re.fullmatch(r"[A-Za-z]?[0-9][0-9A-Za-z.-]*", q):
        sql = (
            "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
            "b.name AS book_name FROM oe_norm_task t "
            "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
            "WHERE t.jifwr LIKE :pfx"
        )
        args: dict[str, Any] = {"pfx": q.upper() + "%", "lim": limit, "off": offset}
        if books:
            sql += " AND t.book_id = ANY(:bids)"
            args["bids"] = sorted(books)
        rows = (
            await session.execute(
                text(sql + " ORDER BY t.jifwr LIMIT :lim OFFSET :off"), args
            )
        ).mappings().all()
        if not rows:
            # Zero-width drift: the bill prints 'G000001649' where the
            # library stores 'G00001649' - the code is the digits after
            # the alpha prefix, so re-pad the numeric tail across every
            # plausible width and match exactly (index lookup, no scan).
            m = re.fullmatch(r"([A-Za-z]+)0*([0-9]+)", q.upper())
            if m:
                alpha, digits = m.group(1), m.group(2)
                variants = [
                    f"{alpha}{'0' * w}{digits}" for w in range(0, 12)
                ]
                sql2 = (
                    "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
                    "b.name AS book_name FROM oe_norm_task t "
                    "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                    "WHERE upper(t.jifwr) = ANY(:v)"
                )
                args2: dict[str, Any] = {"v": variants, "lim": limit}
                if books:
                    sql2 += " AND t.book_id = ANY(:bids)"
                    args2["bids"] = sorted(books)
                rows = (
                    await session.execute(
                        text(sql2 + " ORDER BY t.jifwr LIMIT :lim"), args2
                    )
                ).mappings().all()
        return await _annotate_search_rows(
            session,
            [
                {
                    "jifwr": r["jifwr"], "name": r["name"], "unit": r["unit"],
                    "book_id": r["book_id"], "group_id": r["group_id"],
                    "book_name": r["book_name"], "score": None,
                    "unit_compatible": norm_unit_compatible(r["unit"], unit),
                }
                for r in rows
            ],
            line_text,
        )
    # Typed-text path: every folded word must appear in the folded norm
    # name (name_norm is the import-time fold, same vocabulary as the
    # query tokens). The scored norm_candidates path ranks a line's
    # candidates - over a bare search string it explodes recall through
    # synonym grams and scores tens of thousands of rows in Python,
    # which is the 7-second hang a search box cannot afford. Strict AND
    # is also the contract a person typing words actually means.
    toks = [t for t in _tokens(q) if len(t) >= _MIN_TOKEN_LEN]
    if not toks:
        return []
    clauses = " AND ".join(
        f"t.name_norm LIKE :t{i}" for i in range(len(toks))
    )
    args2: dict[str, Any] = {
        f"t{i}": f"%{t}%" for i, t in enumerate(toks)
    }
    args2["lim"] = limit
    args2["off"] = offset
    sql = (
        "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
        "b.name AS book_name FROM oe_norm_task t "
        "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
        f"WHERE {clauses}"
    )
    if books:
        sql += " AND t.book_id = ANY(:bids)"
        args2["bids"] = sorted(books)
    rows = (
        await session.execute(
            text(sql + " ORDER BY t.jifwr LIMIT :lim OFFSET :off"), args2
        )
    ).mappings().all()
    partial = False
    # Compound-phrase bridges fire on the TYPED tokens too - 'парна баня'
    # has no norm that says баня, but the implied register (влаж*/санитарн)
    # is searchable; and a lone token like 'баня' whose concept fires can
    # fall back even without a second token to OR against.
    concept_roots = sorted(_context_roots(toks))
    if not rows and (len(toks) >= 2 or concept_roots) and offset == 0:
        # A typed line mixes registers the norm names never carry
        # ('Дост.и монтаж…', 'замазка басейн' - site nouns the book does
        # not print). Strict AND then reports 'nothing' on a line that
        # plainly matches - so fall back to OR recall ranked by coverage:
        # the norm answering the MOST typed tokens leads, a full-AND hit
        # would have won above had one existed. Concept surfaces count at
        # half weight - implied evidence under literal words. Rows are
        # flagged ``partial`` so the panel can tell a coverage-ranked
        # answer apart from an every-token one.
        cov = " + ".join(
            [f"(t.name_norm LIKE :t{i})::int" for i in range(len(toks))]
            + [
                f"0.5*(t.name_norm LIKE :c{i})::int"
                for i in range(len(concept_roots))
            ]
        )
        args2.update(
            {f"c{i}": f"%{r}%" for i, r in enumerate(concept_roots)}
        )
        sql = (
            "SELECT t.jifwr, t.name, t.unit, t.book_id, t.group_id, "
            "b.name AS book_name, (" + cov + ") AS cov "
            "FROM oe_norm_task t "
            "LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
            "WHERE (" + " OR ".join(
                [f"t.name_norm LIKE :t{i}" for i in range(len(toks))]
                + [
                    f"t.name_norm LIKE :c{i}"
                    for i in range(len(concept_roots))
                ]
            ) + ")"
        )
        if books:
            sql += " AND t.book_id = ANY(:bids)"
        rows = (
            await session.execute(
                text(sql + " ORDER BY cov DESC, t.jifwr LIMIT :lim"), args2
            )
        ).mappings().all()
        # The line's unit arbitrates equal-coverage rows: a парна-typed
        # turbine is a truthful hit but 'бр.' can never price a м2
        # plaster line - compatible answers lead, flagged near-misses
        # stay browsable under them (same convention as the scored list).
        if unit is not None:
            rows = sorted(
                rows,
                key=lambda r: (
                    norm_unit_compatible(r["unit"], unit),
                    float(r["cov"]),
                    r["jifwr"],
                ),
                reverse=True,
            )
        partial = True
    annotated = await _annotate_search_rows(
        session,
        [
            {
                "jifwr": r["jifwr"], "name": r["name"], "unit": r["unit"],
                "book_id": r["book_id"], "group_id": r["group_id"],
                "book_name": r["book_name"],
                "score": (
                    min(round(float(r["cov"]) / max(len(toks), 1), 4), 1.0)
                    if partial else None
                ),
                "partial": partial,
                "unit_compatible": norm_unit_compatible(r["unit"], unit),
            }
            for r in rows
        ],
        line_text,
    )
    # Same-head variants flood the lane otherwise - six обвизовен-кофраж
    # tails matched 'кофраж' OR-fallback are one family, one row.
    # Browse/code-prefix paths keep raw rows: offset paging there counts
    # physical rows and collapsing would make pages overlap.
    return await _collapse_variant_families(
        session, annotated, frozenset(toks), limit
    )


# ── Precedent canon: a full priced recipe outranks the corpus ───────────
#
# oe_norm_precedent holds real анализи extracted from awarded offers.
# Corpus prices are observed echoes; a precedent is the actual recipe a
# real bid charged - when that recipe is complete and anchors to the
# line's шифър it IS the canonical себестойност, and the only legal
# mutations afterwards are the project's own начисления (СЕК ladder /
# breakdown markups). ``jifwr`` on a precedent is what the document
# printed; ``resolved_jifwr`` is what norm_candidates anchored it to -
# submitter phrasing varies ('монтаж на уличен стълб' vs 'направа на
# уличен стълб'), the anchor is the shared identity.

_RESOLVE_FLOOR = 0.30

# Cyrillic case-fold for SQL text search: the cluster's C locale leaves
# upper() / lower() blind to Bulgarian, so folded-token LIKE never saw a
# name stored in uppercase. translate() maps the alphabet by hand.
_CYR_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁЫЭ"
_CYR_LOWER = "абвгдежзийклмнопрстуфхцчшщъьюяёыэ"


# Work verbs the deverbal suffix / op-family checks miss: 'изтегляне'
# (-яне), 'инсталация' (Latin register), 'окабеляване'. Listed as roots,
# not suffixes - a broad '-ация' ending would admit objects like
# 'станция' and reopen the supply-only hole.
_WORK_VERB_EXTRA = re.compile(
    r"(инстал|изтегл|окабел|изкач|вгражд|вград|свързв|свърш|"
    r"мнтаж|изтгл)", re.IGNORECASE
)

# Contractor shorthands normalize to single-letter pairs: 'м-ж' ->
# 'м ж' (монтаж), 'д-м' -> 'д м' (демонтаж). At line head they are
# unambiguous - 'м'/'ж'/'д' are never standalone words there.
_WORK_VERB_PAIRS = frozenset({("м", "ж"), ("д", "м")})


def _names_work(text: str | None) -> bool:
    """Whether the text itself declares a work operation.

    'Доставка на тръби' names goods, not a job - a supply-only analysis
    must not anchor an install norm through shared object tokens (the
    recipe it would join prices work it never performed). 'Доставка и
    монтаж на тръби' does name work - the verb rides within the first
    tokens, not deep inside an object phrase ('материали за
    уплътняване' is still a delivery).
    """
    # The action zone ends at 'за' - 'материали ЗА полагане' names the
    # delivery's purpose, not work performed.
    zone = normalize_text(text or "").split()
    if "за" in zone:
        zone = zone[: zone.index("за")]
    zone_text = " ".join(zone)
    if _op_families(zone_text):
        return True
    for i, t in enumerate(zone):
        if _SUPPLY_DECLARE_RE.match(t):
            continue
        if (
            _WORK_NOUN_RE.match(t)
            or _WORK_VERB_EXTRA.match(t)
            or t in _BARE_WORK_HEADS
            or (
                i + 1 < len(zone)
                and (t, zone[i + 1]) in _WORK_VERB_PAIRS
            )
        ):
            return True
    return False


_ANCHOR_OBJ_CYR = re.compile(r"[а-яёіїєґ]")
# Terse lines can't always produce 2 shared stems ('демонтаж на радиатори'
# has exactly one object). A single-stem match on a terse line is still
# agreement when the anchor score is high - measured over 3547 stored
# anchors: this arm rescued 255 real anchors (балатум 0.92, парапет 0.61)
# while every observed junk lift stayed out (its line is rich: 4+ stems).
_ANCHOR_TERSE_FLOOR = 0.55


def _anchor_obj_ok(
    text: str, cand_name: str, score: float | None = None
) -> bool:
    """Object agreement between a text (line or анализ) and a norm name.

    Three arms, any of which is agreement:

    1. >=2 shared object stems - the rich-line case ('тръбни стойки за
       пътни знаци' vs the real norm shares стой/тръб/пътн/знац).
    2. The text's whole cyrillic object set is inside the norm's -
       terse lines whose one named object appears ('радиатори' ->
       'ДЕМОНТАЖ НА РАДИАТОРИ'), where >=2 is unreachable.
    3. Terse line (<=3 cyrillic object stems) + one shared cyrillic
       stem + anchor score >= _ANCHOR_TERSE_FLOOR - 'кофраж на
       фундамент' -> 'КОФРАЖ ЗА ФУНДАМЕНТИ' at 0.65. The score floor
       keeps modifier-collisions out: the junk lifts ('щуцери-на
       тръбата' for a стойки line) share 1 stem on a 4-stem line and
       never reach it.
    """
    from app.modules.costs.matcher import _object_stems

    objs = _object_stems(text)
    if not objs:
        return True
    cand = _object_stems(cand_name)
    shared = objs & cand
    if len(shared) >= 2:
        return True
    if not shared:
        return False
    cyr = frozenset(s for s in objs if _ANCHOR_OBJ_CYR.search(s))
    if cyr <= cand:
        return True
    return (
        score is not None
        and score >= _ANCHOR_TERSE_FLOOR
        and len(cyr) <= 3
        and any(_ANCHOR_OBJ_CYR.search(s) and len(s) >= 3 for s in shared)
    )


_ANCHOR_MEMO: dict[tuple[str, str, float], dict[str, Any] | None] = {}


async def resolve_norm_anchor(
    session: AsyncSession,
    name: str,
    unit: str | None = None,
    *,
    score_floor: float = _RESOLVE_FLOOR,
) -> dict[str, Any] | None:
    """Anchor free text onto the УСН library's best шифър.

    Runs the same norm_candidates machinery the position matcher uses -
    tokens, grams, synonym groups, op-family penalty, unit gate - so a
    resolution is the library's own verdict, not a second matcher. The
    top unit-compatible candidate must clear ``score_floor``; below it
    the text anchors nothing and stays evidence-only. A supply-only
    text anchors nothing either - delivery is not the recipe's work.

    Resolution is read-only over a static library, so answers memoize
    per process - bulk jobs repeat the same work names heavily.

    Returns ``{jifwr, name, score}`` or ``None``.
    """
    key = (name.strip().lower(), (unit or "").strip().lower(), score_floor)
    if key in _ANCHOR_MEMO:
        return _ANCHOR_MEMO[key]
    out: dict[str, Any] | None = None
    if not (declares_supply(name) and not _names_work(name)):
        cands = await norm_candidates(session, name, unit, limit=5)
        # A spec-conflicted шифър cannot anchor: a ф25 analysis must never
        # resolve onto the ф50 variant of the same work family. And a
        # score-floor pass alone let 'ТРЪБНИ СТОЙКИ' anchor 'НАПРАВА НА
        # ЩУЦЕРИ до 133мм' - modifier tokens (тръб/мм/ф) scored while the
        # objects disagreed. The anchor also needs object agreement
        # (_anchor_obj_ok) and must not name a different operation
        # family outright - the same veto lifted anchors get.
        txt_ops_raw = _op_families(name)
        txt_ops = txt_ops_raw if len(txt_ops_raw) == 1 else frozenset()
        top = next(
            (
                c
                for c in cands
                if c["unit_compatible"]
                and not c.get("spec_conflicts")
                and _anchor_obj_ok(name, c["name"], c.get("score"))
                and not (
                    txt_ops
                    and (nops := _op_families(c["name"]))
                    and nops.isdisjoint(txt_ops)
                )
                and not (
                    _verbless_claims_install(txt_ops_raw, None)
                    and "demolition" in _op_families(c["name"])
                )
            ),
            None,
        )
        if top is not None and top["score"] is not None and top["score"] >= score_floor:
            out = {"jifwr": top["jifwr"], "name": top["name"], "score": top["score"]}
    if len(_ANCHOR_MEMO) < 200_000:
        _ANCHOR_MEMO[key] = out
    return out


def precedent_unit_gate(
    precedent_unit: str | None, position_unit: str | None
) -> dict[str, Any]:
    """The one place a precedent unit is judged - picker and apply both
    consume this so a row can never display 'compatible' and then 422.

    An empty precedent unit is not a conflict: thousands of imported
    анализи never recorded one, and apply adopts the position's unit at
    factor 1 (``unit_assumed`` stamps the assumption on the audit). A
    non-empty precedent unit is convertible only when a real factor
    exists - same fold, or a magnitude-pinned pair. ``units_compatible``
    is deliberately NOT the test: same-dimension pairs with no declared
    scale (смяна↔машиночас) and unknown units ('КСС') look compatible but
    apply cannot price them.
    """
    src = (precedent_unit or "").strip()
    dst = (position_unit or "").strip()
    if not src:
        return {"factor": Decimal(1), "unit_factor_known": True,
                "unit_assumed": True}
    if not dst:
        # Apply cannot adopt or convert onto an unwritten position unit.
        return {"factor": None, "unit_factor_known": False,
                "unit_assumed": False}
    f = unit_rate_factor(src, dst)
    return {"factor": f, "unit_factor_known": f is not None,
            "unit_assumed": False}


def precedent_row_koef(
    koef: Decimal | None,
    qty: Decimal,
    rate: Decimal | None,
    stated_amount: Decimal | None,
) -> tuple[Decimal, str | None]:
    """Decide whether a precedent row's koef cell is a coefficient or a
    leaked money value.

    Some imported анализи put the row's price or computed amount into the
    coefficient slot - qty*koef*rate then mints price². The leak signatures
    are exact: koef equals the rate, the stated amount, or qty*rate (the
    amount the row would compute). Those restore to koef=1 and flag
    'koef_carried_price'. A koef above 10 matching no signature is still
    unreadable - coefficients in analysis sheets are waste factors ~1; with
    no stated amount there is no honest row total, so the row is flagged
    'koef_unreadable' and its rate withheld instead of minting a number.
    """
    k = koef if koef is not None else Decimal("1")
    if k <= Decimal("10"):
        return k, None
    leaked = (
        (rate is not None and abs(k - rate) <= rate * Decimal("0.01"))
        or (
            stated_amount is not None
            and abs(k - stated_amount) <= stated_amount * Decimal("0.01")
        )
        or (
            rate is not None
            and qty > 0
            and abs(k - qty * rate) <= qty * rate * Decimal("0.01")
        )
    )
    if leaked:
        return Decimal("1"), "koef_carried_price"
    if stated_amount is None:
        return Decimal("1"), "koef_unreadable"
    return k, None


def norm_unit_compatible(
    norm_unit: str | None, position_unit: str | None
) -> bool:
    """Mirror of the explode/apply factor gate for a norm candidate.

    A blank position unit never reaches the factor block - the norm's own
    unit carries the row, so every candidate applies. A blank norm unit
    adopts the position's unit at factor 1 (the same adoption the explode
    path performs). Anything else is compatible exactly when a real rate
    factor exists - ``units_compatible`` is deliberately NOT the test, the
    same way it is not the precedent test: unknown units ('КСС', an
    unlisted 'тона') and same-dimension pairs without a declared scale
    (смяна↔машиночас) look compatible but apply 422s on them.
    """
    dst = (position_unit or "").strip()
    src = (norm_unit or "").strip()
    if not dst or not src:
        return True
    return unit_rate_factor(src, dst) is not None


def _precedent_row(rec: dict[str, Any], unit: str | None) -> dict[str, Any]:
    """One precedent row in the shape the analysis panel renders."""
    rate_ok = sum(
        1 for b in (rec.get("bill_refs") or []) if b.get("rate_ok")
    )
    gate = precedent_unit_gate(rec["unit"], unit)
    compat = gate["unit_factor_known"]
    return {
        "id": str(rec["id"]),
        "anchor": rec["jifwr"] or rec["resolved_jifwr"],
        "jifwr": rec["jifwr"],
        "resolved_jifwr": rec["resolved_jifwr"],
        "resolve_score": (
            str(rec["resolve_score"])
            if rec.get("resolve_score") is not None
            else None
        ),
        "name": rec["name"],
        "unit": rec["unit"],
        "unit_compatible": compat,
        "unit_factor_known": gate["unit_factor_known"],
        "unit_assumed": gate["unit_assumed"],
        "unit_factor": (str(gate["factor"]) if gate["factor"] is not None else None),
        "recipe_complete": recipe_complete(rec),
        "resource_count": len(rec.get("resources") or []),
        "direct_total": (
            str(rec["direct_total"]) if rec["direct_total"] is not None else None
        ),
        "total": str(rec["total"]) if rec["total"] is not None else None,
        "observed_rate": str(rec["total"]) if rec["total"] is not None else None,
        # The recipe's own recomputed sum (stored rows verbatim). The card
        # shows ``total`` — the bill's declared ОБЩО ЕВРО — while apply
        # derives this sum; when they diverge beyond 2x the apply gates.
        "recipe_total": str(
            sum(
                (
                    _dec(r.get("total")) or Decimal("0")
                    for r in (rec.get("resources") or [])
                ),
                Decimal("0"),
            )
        ),
        "divergent": (
            (_dec(rec.get("total")) or Decimal("0")) > 0
            and not (
                (_dec(rec.get("total")) or Decimal("0")) * Decimal("0.5")
                <= sum(
                    (
                        _dec(r.get("total")) or Decimal("0")
                        for r in (rec.get("resources") or [])
                    ),
                    Decimal("0"),
                )
                <= (_dec(rec.get("total")) or Decimal("0")) * Decimal("2")
            )
        ),
        "instance_count": rec["instance_count"],
        "bill_refs_ok": rate_ok,
        "source_doc": rec["source_doc"],
        # Provenance display law: the label is the tender's public id or
        # nothing - the raw filename stays in source_doc for tooltips.
        "source_label": extract_tender_id(
            rec.get("tender_id"), rec["source_doc"], rec.get("source_obj")
        ),
        "source_obj": rec["source_obj"],
        # Date of source: when this analysis was (re)priced - updated_at -
        # else when it was minted. Callers whose SELECT lacks the columns
        # emit None rather than fail.
        "date": str(
            (rec.get("updated_at") or rec.get("created_at") or "")
        )[:10] or None,
    }


async def precedent_search(
    session: AsyncSession,
    query: str,
    unit: str | None = None,
    *,
    line_text: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Browse the awarded-анализи library by typed text or шифър.

    The анализи hold their own identity independent of the book norms -
    digit queries prefix-match declared and resolved шифъри; word queries
    require every folded token in the analysis name. Returns the same row
    shape as :func:`precedent_candidates`, minus ``canon`` (no line is
    chosen yet).
    """
    q = (query or "").strip()
    if not q:
        return []
    cols = (
        "id, jifwr, resolved_jifwr, resolve_score, name, unit, resources, "
        "charges, direct_total, total, source_doc, source_obj, "
        "instance_count, bill_refs"
    )
    if re.fullmatch(r"[A-Za-z]?[0-9][0-9A-Za-z.-]*", q):
        rows = (
            await session.execute(
                text(
                    f"SELECT {cols} FROM oe_norm_precedent "
                    "WHERE jifwr LIKE :p OR resolved_jifwr LIKE :p "
                    "ORDER BY (total IS NOT NULL AND total > 0) DESC, "
                    "         instance_count DESC LIMIT :lim"
                ),
                {"p": q.upper() + "%", "lim": limit},
            )
        ).mappings().all()
    else:
        toks = [t for t in normalize_text(q).split() if len(t) >= 3][:6]
        if not toks:
            return []
        # lower() does not fold Cyrillic under this cluster's C locale -
        # 'ДЕМОНТАЖ' stayed 'ДЕМОНТАЖ', so every uppercase-typed анализ
        # was invisible to lowercase-token search. The fold used to run
        # inline as translate(name, :cyru, :cyrl) — ~95% of the scan
        # (0.18s vs 0.01s measured) was that per-row fold; the v61
        # generated column `name_fold` stores the same expression once
        # per row, so these LIKEs keep identical semantics at ~1/10 the
        # cost.
        clauses = " AND ".join(
            f"name_fold LIKE :t{i}" for i in range(len(toks))
        )
        args = {f"t{i}": f"%{t}%" for i, t in enumerate(toks)}
        args["lim"] = limit
        rows = (
            await session.execute(
                text(
                    f"SELECT {cols} FROM oe_norm_precedent WHERE {clauses} "
                    "ORDER BY (total IS NOT NULL AND total > 0) DESC, "
                    "         instance_count DESC LIMIT :lim"
                ),
                args,
            )
        ).mappings().all()
        concept_roots = sorted(_context_roots(toks))
        if not rows and (len(toks) >= 2 or concept_roots):
            # Same register gap as norm_search: site vocabulary the
            # анализи never print ('басейн') zeroes a strict AND - fall
            # back to OR recall ranked by typed-token coverage, with
            # compound-phrase surfaces ('парна баня' -> влаг*/санитарн)
            # counting at half weight under the literal words.
            cov = " + ".join(
                [
                    f"(name_fold LIKE :t{i})::int"
                    for i in range(len(toks))
                ]
                + [
                    f"0.5*(name_fold LIKE :c{i})::int"
                    for i in range(len(concept_roots))
                ]
            )
            args.update(
                {f"c{i}": f"%{r}%" for i, r in enumerate(concept_roots)}
            )
            rows = (
                await session.execute(
                    text(
                        f"SELECT {cols}, ({cov}) AS cov "
                        "FROM oe_norm_precedent WHERE ("
                        + " OR ".join(
                            [
                                f"name_fold LIKE :t{i}"
                                for i in range(len(toks))
                            ]
                            + [
                                f"name_fold LIKE :c{i}"
                                for i in range(len(concept_roots))
                            ]
                        )
                        + ") ORDER BY cov DESC, "
                        "(total IS NOT NULL AND total > 0) DESC, "
                        "         instance_count DESC LIMIT :lim"
                    ),
                    args,
                )
            ).mappings().all()
            # Equal-coverage rows defer to the line's unit - a truthful
            # 'бр.' precedent cannot price a м2 finish line.
            if unit is not None and rows:
                rows = sorted(
                    rows,
                    key=lambda r: (
                        precedent_unit_gate(
                            r["unit"], unit
                        )["unit_factor_known"],
                        float(r["cov"]),
                        bool(r["total"] and r["total"] > 0),
                        r["instance_count"] or 0,
                    ),
                    reverse=True,
                )
    # Typed/browse hits carry the same line warnings the scored block
    # does - a spec-off or install-only анализ stays browsable but is
    # never presented as clean evidence for the line it landed under.
    line_specs = comparable_specs(line_text) if line_text else {}
    composite = _is_composite_supply_line(line_text)
    stems = _composite_line_stems(line_text) if composite else frozenset()
    line_demand = machinery_demand(line_text)
    out: list[dict[str, Any]] = []
    seen_nm: set[str] = set()
    for r in rows:
        rec = dict(r)
        # One row per folded NAME signature - the same анализ printed by
        # three bidders (or re-printed under a twin doc) is one piece of
        # evidence, not three rows. Rows arrive ordered, so the first
        # occurrence of each signature is the keeper. Same rule as
        # precedent_suggestions' dedupe.
        key = _fold_yi(
            " ".join(
                sorted(
                    t
                    for t in _tokens(rec.get("name") or "")
                    if len(t) >= _MIN_TOKEN_LEN
                )
            )
        )
        if key and key in seen_nm:
            continue
        seen_nm.add(key)
        p = _precedent_row(rec, unit)
        if line_specs:
            p["spec_conflicts"] = spec_conflicts(line_text, p["name"])
        if composite:
            p["supply_missing"] = bool(
                not declares_supply(p["name"])
                and not _prec_covers_object(rec, stems)
            )
        if line_demand:
            p["machinery_missing"] = not precedent_has_machinery(rec.get("resources"))
        out.append(p)
    return out


_PRECEDENT_KIND = {
    "materials": "material",
    "material": "material",
    "labor": "labor",
    "machinery": "machinery",
    "services": "service",
    "service": "service",
    "transport": "transport",
    "assembly": "assembly",
    "other": "other",
}


def recipe_complete(rec: dict[str, Any]) -> bool:
    """The canon gate: a FULL properly-priced recipe, nothing missing.

    Complete means: at least one resource row; every row carries a
    quantity > 0 and a price (rate, or an amount it divides out of); and
    the analysis states a positive total. Anything less is observed
    evidence - it may still inform an operator, but it may never
    silently become the line's price.
    """
    res = rec.get("resources") or []
    total = _dec(rec.get("total"))
    if not res or total is None or total <= 0:
        return False
    for r in res:
        qty = _dec(r.get("qty") if r.get("qty") is not None else r.get("quantity"))
        rate = _dec(r.get("rate"))
        amt = _dec(r.get("amount"))
        if qty is None or qty <= 0:
            return False
        if (rate is None or rate <= 0) and (amt is None or amt <= 0):
            return False
    return True


_PRECEDENT_CLS_BG = {
    "labor": "ТРУД",
    "machinery": "МЕХАНИЗАЦИЯ",
    "materials": "МАТЕРИАЛИ",
    "services": "УСЛУГИ",
    "transport": "ТРАНСПОРТ",
    "assembly": "КОМПЛЕКТИ",
    "other": "ДРУГИ",
}


def precedent_ladder_rows(
    class_amounts: dict[str, Decimal],
    direct: Decimal,
    charges: dict[str, Any] | None,
    *,
    factor: Decimal,
    currency: str,
    precedent_id: str | None = None,
    stated_total: Decimal | str | float | None = None,
) -> list[dict[str, Any]]:
    """Rebuild the observed анализ's own charge ladder as resource rows."""
    rows: list[dict[str, Any]] = []
    if not charges:
        return rows
    # Normalize any raw Bulgarian keys ("труда" -> "labor") in charges
    _NORM_CLS_KEY = {
        "труд": "labor", "труда": "labor", "labor": "labor",
        "материали": "materials", "материалите": "materials", "материал": "materials", "materials": "materials",
        "механизация": "machinery", "механизацията": "machinery", "machinery": "machinery",
    }
    norm_charges: dict[str, Any] = {}
    for k, v in charges.items():
        nk = _NORM_CLS_KEY.get(str(k).strip().lower(), k)
        if nk in norm_charges and isinstance(norm_charges[nk], dict) and isinstance(v, dict):
            norm_charges[nk] = {**norm_charges[nk], **v}
        else:
            norm_charges[nk] = v

    # Normalize .docx schema: charges["overheads"] = [{"label": "труд", "amount": 17.52, "pct_median": 100.0}, ...]
    # and charges["profit"] = {"pct": 10.0, "amount": 3.6}
    if isinstance(norm_charges.get("overheads"), list):
        for oh_item in norm_charges["overheads"]:
            if not isinstance(oh_item, dict):
                continue
            lbl = str(oh_item.get("label") or "").strip().lower()
            if "доп.р-ди" in lbl or "общо" in lbl:
                if oh_item.get("amount") is not None and "stated_overhead_total" not in norm_charges:
                    norm_charges["stated_overhead_total"] = oh_item.get("amount")
                continue
            mapped_cls = None
            for kw, target_cls in _NORM_CLS_KEY.items():
                if kw in lbl:
                    mapped_cls = target_cls
                    break
            if mapped_cls and mapped_cls not in norm_charges:
                norm_charges[mapped_cls] = {
                    "overhead_amt": oh_item.get("amount"),
                    "overhead_pct": oh_item.get("pct") or oh_item.get("overhead_pct"),
                }
    if isinstance(norm_charges.get("profit"), dict):
        p_dict = norm_charges["profit"]
        if p_dict.get("pct") is not None and "profit_pct" not in norm_charges:
            norm_charges["profit_pct"] = p_dict.get("pct")
        if p_dict.get("amount") is not None and "profit_amt" not in norm_charges:
            norm_charges["profit_amt"] = p_dict.get("amount")
    if norm_charges.get("profit_amount") is not None and "profit_amt" not in norm_charges:
        norm_charges["profit_amt"] = norm_charges.get("profit_amount")

    # Recover missing labor overhead_pct when stated_total + profit_pct + other overheads
    # prove the exact ДРТ % (e.g. "върху труда 100%" on 85.06 direct -> 120.00 stated_total)
    st_tot = _dec(stated_total) if stated_total is not None else _dec(norm_charges.get("stated_total"))
    prof_pct = _dec(norm_charges.get("profit_pct"))
    labor_base = class_amounts.get("labor", Decimal("0"))
    if (
        "labor" not in norm_charges
        and labor_base > 0
        and st_tot is not None
        and st_tot > 0
        and prof_pct is not None
    ):
        known_oh = Decimal("0")
        for ck, cent in norm_charges.items():
            if ck.startswith("stated_") or ck.startswith("profit") or not isinstance(cent, dict):
                continue
            cpct = _dec(cent.get("overhead_pct"))
            camt = _dec(cent.get("overhead_amt"))
            cbase = class_amounts.get(ck, Decimal("0"))
            if camt is not None:
                known_oh += camt * factor
            elif cpct is not None:
                known_oh += cbase * cpct / Decimal("100")
        target_self_cost = (st_tot * factor) / (Decimal("1") + prof_pct / Decimal("100"))
        missing_oh = target_self_cost - (direct + known_oh)
        if missing_oh > Decimal("0.05"):
            inferred_pct = (missing_oh / labor_base * Decimal("100")).quantize(Decimal("1"))
            recomputed_oh = labor_base * inferred_pct / Decimal("100")
            if Decimal("10") <= inferred_pct <= Decimal("200") and abs(recomputed_oh - missing_oh) <= Decimal("0.05"):
                norm_charges["labor"] = {"overhead_pct": float(inferred_pct)}

    overhead_total = Decimal("0")
    ladder_base = direct
    # Emit in canonical Bulgarian СЕК order: labor (ТРУД), machinery (МЕХАНИЗАЦИЯ), materials (МАТЕРИАЛИ)
    ordered_keys = [
        k for k in ("labor", "machinery", "materials", "services", "transport") if k in norm_charges
    ] + [
        k for k in norm_charges if k not in ("labor", "machinery", "materials", "services", "transport")
    ]
    for cls in ordered_keys:
        ent = norm_charges[cls]
        if cls.startswith("stated_") or cls.startswith("profit") or cls in ("overheads", "median_params", "norm_ref", "sector_ref") or not isinstance(ent, dict):
            continue
        pct = _dec(ent.get("overhead_pct") if ent.get("overhead_pct") is not None else ent.get("pct"))
        amt = _dec(ent.get("overhead_amt") if ent.get("overhead_amt") is not None else ent.get("amount"))
        base = class_amounts.get(cls, Decimal("0"))
        if pct is None and amt is not None and base > 0:
            pct = (amt / base * Decimal("100")).quantize(Decimal("0.1"))
        amount = (amt * factor) if amt is not None else (
            (base * pct / Decimal("100")) if pct is not None else None
        )
        if amount is None:
            continue
        overhead_total += amount
        rows.append(
            {
                "type": "overhead",
                "name": f"ДОП.Р.{_PRECEDENT_CLS_BG.get(cls, cls.upper())} (%)",
                "unit": "%",
                "quantity": 1,
                "unit_rate": str(round(amount, 4)),
                "total": str(round(amount, 4)),
                "pct": str(pct) if pct is not None else None,
                "base": str(round(base, 2)),
                "currency": currency,
                "source": "precedent_recipe",
                "kod": f"ДОП.Р.{cls.upper()}",
                **({"precedent_id": precedent_id} if precedent_id else {}),
            }
        )
    stated_overhead = _dec(norm_charges.get("stated_overhead_total"))
    if stated_overhead is not None:
        overhead_total = stated_overhead * factor
    profit_pct = _dec(norm_charges.get("profit_pct"))
    profit_amt = _dec(norm_charges.get("profit_amt"))
    stated_subtotal = _dec(norm_charges.get("stated_subtotal"))
    profit_base = (
        stated_subtotal * factor
        if stated_subtotal is not None
        else ladder_base + overhead_total
    )
    profit_amount = (
        (profit_amt * factor)
        if profit_amt is not None
        else (
            (profit_base * profit_pct / Decimal("100"))
            if profit_pct is not None
            else None
        )
    )
    if profit_amount is not None:
        rows.append(
            {
                "type": "profit",
                "name": "ПЕЧАЛБА",
                "unit": "%",
                "quantity": 1,
                "unit_rate": str(round(profit_amount, 4)),
                "total": str(round(profit_amount, 4)),
                "pct": str(profit_pct) if profit_pct is not None else None,
                "base": str(round(profit_base, 2)),
                "currency": currency,
                "source": "precedent_recipe",
                "kod": "ПЕЧАЛБА",
                **({"precedent_id": precedent_id} if precedent_id else {}),
            }
        )
    return rows


async def precedent_candidates(
    session: AsyncSession,
    jifwrs: Sequence[str],
    *,
    unit: str | None = None,
    line_text: str | None = None,
) -> list[dict[str, Any]]:
    """All precedents anchored to any of ``jifwrs``, canon-first.

    A precedent joins the block when its declared ``jifwr`` OR its
    resolved anchor equals one of the line's шифъри. Each row reports
    ``recipe_complete`` (the canon gate) and ``unit_compatible`` against
    the position unit; ``line_text`` adds ``spec_conflicts`` - an анализ
    for ф25 тръби is evidence on a ф63 line, never its canon. The list is
    ordered complete+compatible+spec-clean first, then instance_count
    desc, so ``[0].canon`` marks the recipe the corpus should bow to.
    Nothing here fabricates a price - canon is only ever a flag on an
    observed recipe.
    """
    js = sorted({j for j in jifwrs if j})
    if not js:
        return []
    rows = (
        await session.execute(
            text(
                "SELECT id, jifwr, resolved_jifwr, resolve_score, name, unit, "
                "resources, charges, direct_total, total, source_doc, "
                "source_obj, instance_count, bill_refs "
                "FROM oe_norm_precedent "
                "WHERE jifwr = ANY(:js) OR resolved_jifwr = ANY(:js)"
            ),
            {"js": js},
        )
    ).mappings().all()
    return _shape_precedents(rows, unit, line_text)


def _shape_precedents(
    rows: Iterable[Any],
    unit: str | None,
    line_text: str | None,
) -> list[dict[str, Any]]:
    """Shared precedent-lane shaping: spec/supply flags, canon-first
    ordering, one row per folded name (a re-printed twin must never take
    [0].canon beside its own original)."""
    line_specs = comparable_specs(line_text) if line_text else {}
    # A composite 'доставка и монтаж' line cannot be canon-priced by an
    # анализ that covers only the install - the item's price is absent.
    # Same recipe test as the norm gate: the анализ's own material rows
    # must name the object; a name carrying 'доставка' declares it too.
    composite = _is_composite_supply_line(line_text)
    obj_stems: frozenset[str] = (
        _composite_line_stems(line_text) if composite else frozenset()
    )
    line_demand = machinery_demand(line_text)
    out: list[dict[str, Any]] = []
    for r in rows:
        rec = dict(r)
        p = _precedent_row(rec, unit)
        p["spec_conflicts"] = (
            spec_conflicts(line_text, p["name"]) if line_specs else []
        )
        p["supply_missing"] = bool(
            composite
            and not declares_supply(p["name"])
            and not _prec_covers_object(rec, obj_stems)
        )
        # flag only - the anchored set's canon order is not touched
        if line_demand:
            p["machinery_missing"] = not precedent_has_machinery(rec.get("resources"))
        out.append(p)
    out.sort(
        key=lambda p: (
            p["recipe_complete"]
            and p["unit_compatible"]
            and not p["spec_conflicts"]
            and not p.get("supply_missing"),
            p["recipe_complete"] and p["unit_compatible"],
            p["bill_refs_ok"],
            p["instance_count"],
            float(p["resolve_score"] or 0),
        ),
        reverse=True,
    )
    seen_nm: set[tuple[str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for p in out:
        name_key = _fold_yi(
            " ".join(
                sorted(
                    t
                    for t in _tokens(p.get("name") or "")
                    if len(t) >= _MIN_TOKEN_LEN
                )
            )
        )
        rate_key = str(round(float(p.get("observed_rate") or 0), 2))
        key = (name_key, rate_key)
        if name_key and key in seen_nm:
            continue
        if name_key:
            seen_nm.add(key)
        deduped.append(p)
    out = deduped
    for i, p in enumerate(out):
        p["canon"] = bool(
            i == 0
            and p["recipe_complete"]
            and p["unit_compatible"]
            and not p["spec_conflicts"]
            and not p.get("supply_missing")
        )
    return out


async def precedents_by_bill_code(
    session: AsyncSession,
    code: str,
    *,
    unit: str | None = None,
    line_text: str | None = None,
) -> list[dict[str, Any]]:
    """Precedents whose КСС bill row carried exactly this шифър.

    A '*'-marked or non-УСН code can never anchor a book norm, but the
    анализ billed under it is the line's declared evidence - exact
    recall, no name matching. Codes compare case-folded through
    translate() (the C-locale cluster cannot lower() Cyrillic 'СЕК');
    the bill's own spelling is what reconcile() stored verbatim.
    """
    c = (code or "").strip()
    if not c:
        return []
    variants = sorted({v for v in {c.lower(), c.lstrip("*").strip().lower()} if v})
    rows = (
        await session.execute(
            text(
                "SELECT id, jifwr, resolved_jifwr, resolve_score, name, unit, "
                "resources, charges, direct_total, total, source_doc, "
                "source_obj, instance_count, bill_refs "
                "FROM oe_norm_precedent p "
                f"WHERE translate(p.jifwr, '{_CYR_UPPER}', '{_CYR_LOWER}') = ANY(:c) "
                "OR EXISTS ("
                "  SELECT 1 FROM jsonb_array_elements(p.bill_refs) r "
                f"  WHERE translate(r->>'code', '{_CYR_UPPER}', '{_CYR_LOWER}') = ANY(:c)"
                ")"
            ),
            {"c": variants},
        )
    ).mappings().all()
    out = _shape_precedents(rows, unit, line_text)
    for p in out:
        # The declared code is why it surfaced - mark it so the drawer
        # can say 'billed under this exact шифър', not 'reads alike'.
        p["code_match"] = True
    return out


def _prec_covers_object(rec: dict[str, Any], stems: frozenset[str]) -> bool:
    """Whether the анализ's recipe carries a material row naming the object."""
    if not stems:
        return False
    for res in rec.get("resources") or []:
        cls = str(res.get("cls") or res.get("kind") or "").lower()
        if _PRECEDENT_KIND.get(cls) != "material":
            continue
        name = normalize_text(res.get("name") or "")
        if any(s in name for s in stems):
            return True
    return False


# ---------------------------------------------------------------------------
# Precedent recall arm - the second corpus joins the drawer.
#
# precedent_candidates is anchor-only: an анализ surfaces when the picked
# norm already resolved it. But the анализи hold the vocabulary the book
# never printed ('улей', 'басейн', 'соларен кабел', 'RJ45') - and every
# bill_ref name is a WON-tender phrasing of the same work, so an analysis
# inherits the vocabulary of every line a winner priced with it
# ('натискови плочи' -> 'пробни ядки'). The index memoizes per process:
# precedent imports are batch ops, and _token_idf sets the same contract.

_PREC_SURVIVOR_MIN = 50
_PREC_ANCHOR_WORDS = 3
_PREC_LIMIT = 10

_prec_cache: dict[str, Any] | None = None
_prec_checked_at: float = 0.0


async def _prec_index(session: AsyncSession) -> dict[str, Any]:
    """token -> precedent-ids postings over name + citing-line names.

    Light index only (id, name, unit, instance_count, tokens): the full
    recipe rows are re-fetched for the scored survivors.
    """
    global _prec_cache, _prec_checked_at
    now_mono = time.monotonic()
    if _prec_cache is not None and (now_mono - _prec_checked_at) < 300.0:
        return _prec_cache
    # O(1) catalog staleness probe via pg_stat_user_tables (0.04ms vs 65MB full-table scan)
    try:
        sig = tuple(
            (
                await session.execute(
                    text(
                        "SELECT COALESCE(n_live_tup, 0), COALESCE(n_tup_ins + n_tup_upd + n_tup_del, 0) "
                        "FROM pg_stat_user_tables WHERE relname = 'oe_norm_precedent'"
                    )
                )
            ).one()
        )
    except Exception:
        sig = _prec_cache.get("sig") if _prec_cache else None
    _prec_checked_at = now_mono
    if _prec_cache is not None and sig == _prec_cache.get("sig"):
        return _prec_cache
    try:
        rows = (
            await session.execute(
                text(
                    "SELECT id, name, name_fold, unit, instance_count, "
                    # does the awarded analysis list any machine (2026-12-03):
                    # the machinery-demand gate must rank before the top-N cut,
                    # so the flag rides the light index, not the re-fetch.
                    "EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN "
                    "jsonb_typeof(resources) = 'array' THEN resources ELSE "
                    "'[]'::jsonb END) r WHERE r->>'cls' = 'machinery') AS has_mech "
                    "FROM oe_norm_precedent WHERE name IS NOT NULL ORDER BY id"
                )
            )
        ).mappings().all()
    except Exception:
        # Never cache a failed read (BUGHUNT F24, 2026-11-23): an empty index stored under
        # the table's real fingerprint was served until the table changed - one DB hiccup
        # silenced the анализ lane for hours. Keep the last good index, else retry next call.
        logger.exception("анализ index read failed - keeping the previous index, not caching")
        if _prec_cache is not None:
            return _prec_cache
        return {"post": {}, "meta": {}, "compact_map": {}, "fold": {}, "fold_sorted": [],
                "post_keys": frozenset(), "uidf": {}, "un": 1, "pmatched_memo": {}, "sig": None}

    def _build(rows_: Any) -> tuple[dict[str, set[str]], dict[str, dict[str, Any]], dict[str, set[str]]]:
        # item 1 / F11 (2026-11-23): index tokens come from the query's own tokenizer -
        # name_fold folds only Cyrillic, so the old lowercase-only regex dropped Latin spec
        # tokens (PN10, DN80, PVC, LED) and index/query disagreed on deabbreviation/homoglyphs.
        # Keys: ``compact`` = literal (lowercased, punctuation stripped; dedupe identity and the
        # word-for-word tier); ``ncompact``/``nunit``/``ncore`` = the query normalizer on the
        # full name / per-unit-tail-cut / guarded-core-cut name (equal-after-normalization tier).
        # Normalized keys never serve as dedupe identity: the normalizer is lossy ('"i"' and
        # '"Начало на ..."' both become 'надпис') and would collapse distinct names.
        post_: dict[str, set[str]] = {}
        meta_: dict[str, dict[str, Any]] = {}
        cmap: dict[str, set[str]] = {}
        for r in rows_:
            pid = str(r["id"])
            raw_name = r["name"] or ""
            folded_str = (r["name_fold"] or raw_name).lower()
            name_toks = frozenset(t for t in _tokens(raw_name) if len(t) >= _MIN_TOKEN_LEN)
            compact = "".join(re.findall(r"[0-9a-zа-я]+", folded_str))
            ncompact = _name_key(raw_name)
            nunit = _name_key(_UNIT_TAIL_RE.sub("", raw_name))
            ncore = _name_key(_UNIT_TAIL_RE.sub("", _core_cut(raw_name)))
            for k in {compact, ncompact, nunit, ncore} - {""}:
                cmap.setdefault(k, set()).add(pid)
            meta_[pid] = {
                "name": raw_name,
                "unit": r["unit"],
                "inst": r["instance_count"] or 1,
                "name_toks": name_toks,
                "tokens": name_toks,
                "compact": compact,
                "ncompact": ncompact,
                "nunit": nunit,
                "ncore": ncore,
                "mech": bool(r.get("has_mech")),
            }
            for t in name_toks:
                post_.setdefault(t, set()).add(pid)
        return post_, meta_, cmap

    # ~17s of pure Python on 57k rows - a worker thread keeps :7200 serving meanwhile.
    post, meta, compact_map = await asyncio.to_thread(_build, rows)
    fold: dict[str, set[str]] = {}
    for t in post:
        fold.setdefault(_fold_yi(t), set()).add(t)
    await _token_idf(session)
    udf: dict[str, int] = dict(_df_cache)
    for t, ids in post.items():
        udf[t] = udf.get(t, 0) + len(ids)
    un = _idf_n + len(meta)
    uidf = {t: math.log1p(un / d) for t, d in udf.items()}
    _prec_cache = {
        "post": post,
        "post_keys": frozenset(post),
        "fold": fold,
        "fold_sorted": sorted(fold),
        "meta": meta,
        "compact_map": compact_map,
        "uidf": uidf,
        "un": un,
        "pmatched_memo": {},
        "sig": sig or (len(rows), 0),
    }
    return _prec_cache


def _rival_material_conflicts(
    q_mats: frozenset[str], name: str
) -> list[str]:
    """Line materials an analysis contradicts - the rival law (operator, 2026-12-03).

    A conflict needs both sides to name a material the other does not
    account for: an XPS line against an EPS analysis, 'бетонни блокчета'
    against 'стъклени блокчета'. An analysis that names no material, or only
    materials the line also names ('ламаринена шапка' for 'шапка от поц.
    ламарина'), is silent on the rest - silence is never a conflict, as with
    specs. Coverage both ways: a compound covers its parts (вароцимент
    covers вар), so neither side's cover counts as a rival.
    """
    if not q_mats:
        return []
    c_mats = frozenset(_cached_canonical_work(name).materials or ())
    if not c_mats:
        return []
    uncovered = q_mats - material_covers(c_mats)
    if not uncovered:
        return []
    q_cover = material_covers(q_mats)
    if not any(
        m not in q_cover and not (material_covers(frozenset({m})) & q_mats)
        for m in c_mats
    ):
        return []
    return sorted(uncovered)


def _rank_precedent_survivors(
    idx: dict[str, Any],
    description: str,
    context: str | None,
    *,
    qtoks: frozenset[str],
    q_core: frozenset[str],
    q_compact: str,
    q_core_compact: str,
    q_raw: str,
    q_unit: str,
    q_gcore: str,
    ctx_toks: frozenset[str],
    evid: frozenset[str],
    uidf: dict[str, float] | None,
    un: int | None,
    df_base: Mapping[str, int],
    idf_n_base: int,
    limit: int,
) -> tuple[
    list[tuple[float, str]],
    dict[str, int],
    dict[str, list[str]],
    dict[str, list[str]],
    dict[str, list[str]],
    set[str],
]:
    """Pure-Python survivor selection, TF-IDF scoring, and conflict-nudged top-K cut.

    Runs off the asyncio event loop via ``asyncio.to_thread`` so batch
    auto-norming never stalls unrelated requests.
    """
    post, meta = idx["post"], idx["meta"]
    post_keys = idx.get("post_keys") or frozenset(post)
    pmatched_memo: dict[str, set[str]] = idx.setdefault("pmatched_memo", {})
    compact_map: dict[str, set[str]] = idx.get("compact_map") or {}

    def _pmatched(w: str) -> set[str]:
        cached = pmatched_memo.get(w)
        if cached is not None:
            return cached
        fw = _fold_yi(w)
        hits: set[str] = set()
        i = bisect_left(idx["fold_sorted"], fw)
        while i < len(idx["fold_sorted"]) and idx["fold_sorted"][i].startswith(fw):
            hits |= idx["fold"][idx["fold_sorted"][i]]
            i += 1
        for k in range(3, len(fw)):
            hits |= idx["fold"].get(fw[:k], set())
        res = hits & post_keys
        pmatched_memo[w] = res
        return res

    line_groups: dict[str, set[str]] = {t: set() for t in qtoks}
    for tok in sorted(qtoks):
        for g in _syn_groups(tok):
            line_groups[tok].update(
                r for r in _NORM_SYN_GROUPS[g] if len(r) >= 4 and r not in qtoks
            )

    def _ids(w: str) -> set[str]:
        pm = _pmatched(w)
        return set().union(*(post[t] for t in pm)) if pm else set()

    line_hits: list[tuple[int, str, set[str]]] = []
    for owner in sorted(line_groups):
        own_ids = _ids(owner)
        ids = set(own_ids)
        for r in sorted(line_groups[owner]):
            ids |= _ids(r)
        if ids:
            line_hits.append((len(own_ids) if own_ids else len(ids), owner, ids))
    ctx_hits: list[tuple[int, str, set[str]]] = []
    for w in sorted(ctx_toks):
        ids = _ids(w)
        if ids:
            ctx_hits.append((len(ids), w, ids))
    line_hits.sort(key=lambda wh: (wh[0], wh[1]))
    ctx_hits.sort(key=lambda wh: (wh[0], wh[1]))
    word_hits = [(w, ids) for _, w, ids in line_hits] + [(w, ids) for _, w, ids in ctx_hits]
    surv: set[str] = set()
    for _k in (q_raw, q_unit, q_gcore):
        if _k and _k in compact_map:
            surv |= compact_map[_k]
    if q_compact and q_compact in compact_map:
        surv |= compact_map[q_compact]
    if q_core_compact and q_core_compact in compact_map:
        surv |= compact_map[q_core_compact]

    k = 0
    while k < len(word_hits) and (
        k < _PREC_ANCHOR_WORDS or len(surv) < _PREC_SURVIVOR_MIN
    ):
        surv |= word_hits[k][1]
        k += 1
    if not surv:
        return [], {}, {}, {}, {}, set()

    seen_nm: dict[str, str] = {}
    for pid in surv:
        key = meta[pid].get("compact") or _fold_yi(" ".join(sorted(meta[pid]["name_toks"])))
        if key not in seen_nm or (meta[pid]["inst"], seen_nm[key]) > (meta[seen_nm[key]]["inst"], pid):
            seen_nm[key] = pid
    surv = set(seen_nm.values())

    if uidf is None or un is None:
        udf: dict[str, int] = dict(df_base)
        for t, ids in post.items():
            udf[t] = udf.get(t, 0) + len(ids)
        un = idf_n_base + len(meta)
        uidf = {t: math.log1p(un / d) for t, d in udf.items()}

    q_specs = comparable_specs(description)
    scored: list[tuple[float, str]] = []
    exact_tier: dict[str, int] = {}
    for pid in surv:
        m_ = meta[pid]
        if q_raw and m_.get("compact") == q_raw:
            exact_tier[pid] = 2
            scored.append((1.0, pid))
            continue
        if q_compact and (
            m_.get("ncompact") in (q_compact, q_core_compact)
            or (q_unit and m_.get("nunit") == q_unit)
            or (q_gcore and m_.get("ncore") == q_gcore)
        ):
            exact_tier[pid] = 1
            scored.append((1.0, pid))
            continue
        ct = meta[pid]["tokens"]
        s_full = _score(qtoks, ct, uidf, un, ctx=ctx_toks)
        s_core = _score(q_core, ct, uidf, un, ctx=ctx_toks) if q_core and q_core != qtoks else s_full
        s = max(s_full, s_core)
        if s <= 0:
            continue
        if _score(evid, ct, uidf, un) <= 0:
            continue
        scored.append((min(s, 0.99), pid))
    if not scored:
        return [], {}, {}, {}, {}, set()

    demand = machinery_demand(description)
    q_mats = frozenset(_cached_canonical_work(description).materials or ())
    spec_conf: dict[str, list[str]] = {}
    mat_conf: dict[str, list[str]] = {}
    work_conf: dict[str, list[str]] = {}

    def _base_s(s: float, pid: str) -> float:
        if demand and not meta[pid].get("mech"):
            return s * _MACHINERY_MISSING_PENALTY
        return s

    def _conflict_factor(pid: str) -> float:
        name = meta[pid].get("name") or ""
        spec_conf[pid] = spec_conflicts(description, name) if q_specs else []
        mat_conf[pid] = _rival_material_conflicts(q_mats, name)
        work_conf[pid] = work_conflicts(description, name, context)
        f = 1.0
        if spec_conf[pid]:
            f *= _SPEC_CONFLICT_PENALTY
        if mat_conf[pid]:
            f *= _SPEC_CONFLICT_PENALTY
        if work_conf[pid]:
            f *= _SPEC_CONFLICT_PENALTY
        return f

    def _rank_key(r: float, pid: str) -> tuple[float, int, str]:
        return (-r, -exact_tier.get(pid, 0), pid)

    keep = limit * 2
    raw_s = {pid: s for s, pid in scored}
    scored.sort(key=lambda x: _rank_key(_base_s(x[0], x[1]), x[1]))
    ranked_keys: list[tuple[float, int, str]] = []
    for s, pid in scored:
        b = _base_s(s, pid)
        if len(ranked_keys) >= keep and b < -ranked_keys[keep - 1][0]:
            break
        rk = _rank_key(b * _conflict_factor(pid), pid)
        if len(ranked_keys) < keep or rk < ranked_keys[-1]:
            insort(ranked_keys, rk)
            if len(ranked_keys) > keep:
                ranked_keys.pop()
    top = [(raw_s[pid], pid) for _neg_r, _neg_tier, pid in ranked_keys]
    return top, exact_tier, spec_conf, mat_conf, work_conf, demand


async def precedent_suggestions(
    session: AsyncSession,
    description: str,
    unit: str | None = None,
    *,
    context: str | None = None,
    limit: int = _PREC_LIMIT,
) -> list[dict[str, Any]]:
    """A line's closest анализи by vocabulary - independent of any anchor."""
    idx = await _prec_index(session)
    if not idx["post"]:
        return []
    qtoks = frozenset(
        t for t in _tokens(description) if len(t) >= _MIN_TOKEN_LEN
    )
    if not qtoks:
        return []
    q_core = _core_tokens(description)
    q_compact = re.sub(
        r"[^0-9a-zа-я]+", "", _fold_corrupt_chars(normalize_text(deabbreviate(description or "")))
    )
    q_core_compact = re.sub(
        r"[^0-9a-zа-я]+",
        "",
        _fold_corrupt_chars(normalize_text(deabbreviate(_KCC_TAIL_CUT_RE.sub("", description or "")))),
    )
    # Exact-name keys mirroring the index (item 1 / F11): literal, per-unit-tail-cut, guarded core.
    q_raw = "".join(re.findall(r"[0-9a-zа-я]+", (description or "").lower()))
    q_unit = _name_key(_UNIT_TAIL_RE.sub("", description or ""))
    q_gcore = _name_key(_UNIT_TAIL_RE.sub("", _core_cut(description or "")))
    ctx_toks = frozenset()
    if context:
        ctx_toks = frozenset(
            t
            for t in _tokens(context)
            if len(t) >= _MIN_TOKEN_LEN
            and t not in _ANCHOR_DROP
            and not _is_op_token(t)
        ) - qtoks
    evid = _evidence_tokens(qtoks) or qtoks

    uidf = idx.get("uidf")
    un = idx.get("un")
    if uidf is None or un is None:
        await _token_idf(session)

    top, exact_tier, spec_conf, mat_conf, work_conf, demand = await asyncio.to_thread(
        _rank_precedent_survivors,
        idx,
        description,
        context,
        qtoks=qtoks,
        q_core=q_core,
        q_compact=q_compact,
        q_core_compact=q_core_compact,
        q_raw=q_raw,
        q_unit=q_unit,
        q_gcore=q_gcore,
        ctx_toks=ctx_toks,
        evid=evid,
        uidf=uidf,
        un=un,
        df_base=_df_cache or {},
        idf_n_base=_idf_n,
        limit=limit,
    )
    if not top:
        return []

    _breath = _LoopBreath()
    composite = _is_composite_supply_line(description)
    stems = _composite_line_stems(description) if composite else frozenset()

    rows = (
        await session.execute(
            text(
                "SELECT id, jifwr, resolved_jifwr, resolve_score, name, "
                "unit, resources, charges, direct_total, total, "
                "source_doc, source_obj, instance_count, bill_refs, "
                "created_at, updated_at "
                "FROM oe_norm_precedent WHERE id = ANY(:ids)"
            ),
            {"ids": [pid for _, pid in top]},
        )
    ).mappings().all()
    by_id = {str(r["id"]): dict(r) for r in rows}
    out: list[dict[str, Any]] = []
    for s, pid in top:
        if _now() >= _breath.deadline:
            await _breath.tick()
        rec = by_id.get(pid)
        if rec is None:
            continue
        if s < 0.70 and not _anchor_obj_ok(description, str(rec.get("name") or ""), s):
            continue
        p = _precedent_row(rec, unit)
        p["score"] = round(s, 4)
        if not p["recipe_complete"]:
            # Incomplete/unpriced template analysis: never show as 100% confident
            p["score"] = round(min(p["score"], 0.65), 4)
        elif p["unit_compatible"] and s >= 0.65:
            p["score"] = round(min(0.99, max(s, 0.78 + 0.20 * s)), 4)
        p["recalled"] = True
        p["exact_tier"] = exact_tier.get(pid, 0)
        p["spec_conflicts"] = spec_conf[pid]
        if p["spec_conflicts"]:
            p["score"] = round(p["score"] * _SPEC_CONFLICT_PENALTY, 4)
        p["material_conflicts"] = mat_conf[pid]
        if p["material_conflicts"]:
            p["score"] = round(p["score"] * _SPEC_CONFLICT_PENALTY, 4)
        p["work_conflicts"] = work_conf[pid]
        if p["work_conflicts"]:
            p["score"] = round(p["score"] * _SPEC_CONFLICT_PENALTY, 4)
        p["supply_missing"] = bool(
            composite
            and not declares_supply(p["name"])
            and not _prec_covers_object(rec, stems)
        )
        p["machinery_demand"] = sorted(demand)
        p["machinery_missing"] = bool(demand) and not precedent_has_machinery(rec.get("resources"))
        if p["machinery_missing"]:
            p["score"] = round(p["score"] * _MACHINERY_MISSING_PENALTY, 4)
        out.append(p)
    # Operator decision 2026-11-23: an exact-name analysis ranks above recipe completeness -
    # an incomplete one still shows capped at 0.65, so the gap stays visible.
    out.sort(
        key=lambda p: (p["unit_compatible"], p["exact_tier"], p["recipe_complete"], p["score"]),
        reverse=True,
    )
    return out[:limit]


async def lift_resolved_norms(
    session: AsyncSession,
    candidates: list[dict[str, Any]],
    precedents: list[dict[str, Any]] | None,
    *,
    unit: str | None = None,
    line_text: str | None = None,
    context: str | None = None,
    max_inject: int = 3,
) -> list[dict[str, Any]]:
    """Hoist norms a recalled анализ resolved to, above same-token rivals.

    The candidate list is ranked by vocabulary evidence alone - shared
    tokens like 'изсичане'/'почистване' lift asphalt and earthworks norms
    over the right one. But a won-tender line phrased like this one
    already anchored a norm: ``resolved_jifwr`` is observed mapping
    evidence, stronger than any token overlap, and today it only rides
    inside the precedent rows while the norm it proves sits mid-list -
    or falls outside the limit and never shows at all.

    Resolved norms lead by the analysis's own ``resolve_score`` (how
    firmly it anchored - a 0.30 near-miss never outranks a 0.9 twin).
    Norms missing from the list entirely are fetched and injected, still
    under ``_RESOLVE_FLOOR`` so a weak anchor cannot mint a candidate.
    ``authority``-pinned rows stay ahead - the document's own шифър is
    the one anchor observed evidence does not get to outrank. Rows keep
    their honest ``score`` (injected rows carry ``None`` - they never
    scored on vocabulary); ``resolved_by_analysis`` flags the lift for
    the UI so the reorder is explained, not silent.

    ``resolve_score`` measures analysis↔norm agreement - it says nothing
    about the LINE. A loosely-recalled анализ ('доставка и монтаж на
    санитарно оборудване' inside a стойки drawer) used to inject whatever
    norm it happened to anchor ('НАПРАВА НА ПЛАНКА') straight to the top
    with no line-side evidence. ``_anchor_ok`` is the veto: the anchor
    must not contradict the line's operation family and must share at
    least two object stems with it - the same agreement canonization
    requires. Failing rows are not hidden: in-list ones keep their honest
    rank, inject candidates just never enter.
    """
    from app.modules.costs.matcher import _object_stems

    best: dict[str, float] = {}
    for p in precedents or []:
        j = p.get("resolved_jifwr")
        if not j:
            continue
        try:
            rs = float(p.get("resolve_score") or 0.0)
        except (TypeError, ValueError):
            rs = 0.0
        if rs > best.get(j, -1.0):
            best[j] = rs
    if not best:
        return candidates

    line_objs = _object_stems(line_text or "")
    line_ops = _op_families(line_text)
    line_ops = line_ops if len(line_ops) == 1 else frozenset()

    raw_line_ops = _op_families(line_text)

    def _anchor_ok(name: str | None, score: float | None = None) -> bool:
        if not line_text:
            return True
        nops = _op_families(name)
        if line_ops and nops and nops.isdisjoint(line_ops):
            return False
        if (
            _verbless_claims_install(raw_line_ops, context)
            and "demolition" in nops
        ):
            return False
        return _anchor_obj_ok(line_text, name or "", score)

    pinned = [c for c in candidates if c.get("authority")]
    have = {c.get("jifwr") for c in candidates}
    lifted: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for c in candidates:
        if c.get("authority"):
            continue
        rs = best.get(c.get("jifwr"))
        if rs and rs >= _RESOLVE_FLOOR and _anchor_ok(c.get("name"), rs):
            c = dict(c)
            c["resolved_by_analysis"] = True
            c["resolve_score"] = round(rs, 4)
            lifted.append(c)
        else:
            rest.append(c)

    # A resolved norm that never scored into the list is the 'right norm
    # is not included' case verbatim - inject it flagged, capped, floored,
    # and only when the anchor itself is plausible evidence for the line.
    missing = sorted(
        (j for j, rs in best.items() if j not in have and rs >= _RESOLVE_FLOOR),
        key=lambda j: -best[j],
    )
    injected = 0
    for j in missing:
        if injected >= max_inject:
            break
        row = await norm_by_jifwr(session, j)
        if row is None or not _anchor_ok(row.get("name"), best[j]):
            continue
        row["score"] = None
        row["unit_compatible"] = norm_unit_compatible(row["unit"], unit)
        row["resolved_by_analysis"] = True
        row["resolve_score"] = round(best[j], 4)
        lifted.append(row)
        injected += 1

    lifted.sort(key=lambda c: -c["resolve_score"])
    return pinned + lifted + rest


async def reconcile_anchored(session: AsyncSession, drafts, bills) -> int:
    """Second reconcile tier for the аналог importer.

    Byte/name matching already ran; what remains is submitter register -
    'Д-ка и м-ж' vs 'Доставка и монтаж', 'монтаж на уличен стълб' vs
    'направа на уличен стълб'. Both sides resolve through
    :func:`resolve_norm_anchor`, so the УСН library is the arbiter, not
    fuzzy text. Pairs sharing the anchor get a bill_ref marked
    ``match='anchor'`` (the pairing method stays auditable) and rate
    agreement is recorded exactly as for exact matches.
    """
    from app.modules.norm_expansion.precedents import _rate_kind

    cache: dict[tuple[str, str], tuple[str, float] | None] = {}

    async def anchor_of(name: str, unit: str) -> tuple[str, float] | None:
        key = (
            " ".join((name or "").lower().split()),
            (unit or "").strip().lower(),
        )
        if key not in cache:
            a = await resolve_norm_anchor(session, name or "", unit or None)
            cache[key] = (a["jifwr"], a["score"]) if a else None
        return cache[key]

    bill_anchors: list[tuple[object, str]] = []
    for b in bills:
        a = await anchor_of(getattr(b, "name", ""), getattr(b, "unit", ""))
        if a:
            bill_anchors.append((b, a[0]))

    added = 0
    for d in drafts:
        if d.bill_refs:
            continue
        a = await anchor_of(d.name, d.unit)
        if not a:
            continue
        for b, bj in bill_anchors:
            if bj != a[0]:
                continue
            kind = None
            if d.total is not None and b.rate is not None:
                kind = _rate_kind(d.total, b.rate)
            d.bill_refs.append(
                {
                    "no": b.no,
                    "name": b.name,
                    "qty": str(b.qty) if b.qty is not None else None,
                    "rate": str(b.rate) if b.rate is not None else None,
                    "unit": b.unit,
                    "match": "anchor",
                    "anchor": a[0],
                    "anchor_score": a[1],
                    "rate_ok": kind is not None,
                    "rate_kind": kind,
                }
            )
            added += 1
    return added
