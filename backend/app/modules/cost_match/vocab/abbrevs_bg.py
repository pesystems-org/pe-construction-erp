"""Abbreviation vocabulary - abbrev -> concept reading, context-guarded.

A reading is a CONCEPT label, not a text rewrite: ``СК`` in a water
context records the reading ``спирателен_кран`` in the signature's
``readings`` field while the raw text stays untouched. Unguarded
expansions from the old deabbrev table are flagged poison when they mint
facts the text never stated - the guard column is the fix, not a rewrite.

Guards: ``VIK`` water-supply context, ``ELEKTRO`` electrical context,
``DIA`` only before a diameter spec, ``None`` unguarded.
"""

from __future__ import annotations

import re
from functools import lru_cache

# (abbrev, reading, guard). Readings are concept terms (underscored).
ABBREV_READINGS: tuple[tuple[str, str, str | None], ...] = (
    ("ск", "спирателен_кран", "VIK"),
    ("вик", "водопровод_канализация", None),
    ("овк", "отопление_вентилация_климатизация", None),
    ("ел", "електрически", "ELEKTRO"),
    ("пвц", "pvc", None),
    ("ппа", "pp", None),
    ("пе", "pe", "DIA"),
    ("пп", "pp", "DIA"),
    ("бдс", "стандарт_бдс", None),
    ("тр", "тръба", "DIA"),
    ("компл", "комплект", None),
    ("бр", "брой", None),
    ("чч", "човекочас", None),
    ("рд", "работен_ден", None),
    ("ка", "квадратен_метър", None),
    ("куб", "кубичен_метър", None),
    ("лм", "линеен_метър", None),
    ("мт", "метър", None),
    ("м-т", "метър", None),
    ("дост", "доставка", None),
    ("монт", "монтаж", None),
    ("демонт", "демонтаж", None),
    ("ф", "diameter", "DIA"),
    ("сн", "sn_class", "DIA"),
    ("дн", "dn", None),
    ("pn", "pn_class", "DIA"),
    ("sdr", "sdr_class", "DIA"),
    ("ип", "ip_class", None),
    ("ip", "ip_class", "DIA"),
    ("дш", "дървена_шунка", None),
    ("osb", "осб", None),
    ("гк", "гипскартон", None),
    ("гф", "гипсфазер", None),
    ("мдф", "мдф", None),
    ("хдф", "хдф", None),
    ("ев", "евро", None),
)


@lru_cache(maxsize=1)
def _ABBREV_RE() -> re.Pattern[str]:
    """Match whole abbrev tokens - Cyrillic and Latin, longest first."""
    forms = sorted({a for a, _, _ in ABBREV_READINGS}, key=len, reverse=True)
    return re.compile(
        r"(?<!\w)(" + "|".join(re.escape(f) for f in forms) + r")(?!\w)",
        re.I,
    )


def _guarded_pairs(text: str, chapter: str | None) -> list[tuple[str, str]]:
    """``(source_token, reading)`` pairs whose guards passed."""
    out: list[tuple[str, str]] = []
    low = text.lower()
    has_dia = bool(re.search(r"[фø∅]\s*\d|\bdn\s*\d|\bдиамет", low))
    vik = chapter == "VIK" or re.search(
        r"\bвик\b|\bводопровод\w*|\bканализац\w*|\bтръб\w*|\bкран\w*|\bсифон\w*",
        low,
    )
    elektro = chapter == "ELEKTRO" or re.search(
        r"\bелектро\w*|\bкабел\w*|\bосветлен\w*|\bпревключвател\w*|\bконтакт\w*",
        low,
    )
    for match in _ABBREV_RE().finditer(text):
        token = match.group(1).lower()
        for abbrev, reading, guard in ABBREV_READINGS:
            if token != abbrev:
                continue
            if guard == "VIK" and not vik:
                continue
            if guard == "ELEKTRO" and not elektro:
                continue
            if guard == "DIA" and not has_dia:
                continue
            out.append((match.group(1), reading))
            break
    return out


def reading_sources(text: str, chapter: str | None = None) -> tuple[str, ...]:
    """The surface tokens that produced readings - placed evidence."""
    return tuple(tok for tok, _ in _guarded_pairs(text, chapter))


def readings_in(text: str, chapter: str | None = None) -> tuple[str, ...]:
    """The abbreviation readings the text carries, ``abbrev→reading``.

    Guard evaluation is minimal and honest: ``VIK``/``ELEKTRO`` read the
    chapter hint (or the text's own chapter words when no hint is passed);
    ``DIA`` requires a diameter marker within the same line. Anything a
    guard rejects is not a reading - and gets no concept claim.
    """
    out: list[str] = []
    for token, reading in _guarded_pairs(text, chapter):
        entry = f"{token.lower()}→{reading}"
        if entry not in out:
            out.append(entry)
    return tuple(out)
