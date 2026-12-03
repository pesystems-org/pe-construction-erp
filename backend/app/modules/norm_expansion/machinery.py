"""Which machines a bill line's work needs, and whether a recipe carries any.

Operator finding 2026-12-03 (КСС1, street lighting): 67 of 73 price analyses
had no Механизация at all - a luminaire taken down from a 9 m pole priced
with two workers and nothing to reach it, a pole taken down with no crane,
a mechanized trench with no excavator. Nothing in the analysis choice asked
whether the work needs machines, and the in-house analysis (Фирмен анализ)
added a lift only when the line said прожектор/осветител/пилон.

This module is that question, asked one way for every path:

* :func:`machinery_demand` reads the line's own text and names the machine
  classes the work cannot be done without (``lift``, ``crane``,
  ``excavator``, ``truck``). Silence is the default: a line that names no
  such work demands nothing, so ordinary building lines are untouched.
* :func:`machine_class` sorts a recipe's machinery row by name into the
  same classes (used to measure the observed basis below).
* :func:`observed_machine_basis` measures, from the awarded analyses in
  ``oe_norm_precedent``, the median rate of each class per машиносмяна and
  the median quantity per unit of work. The in-house analysis takes its
  machine rows from these observations - never from a typed constant.

Read-only: nothing here writes any table.
"""

from __future__ import annotations

import re
import statistics
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MACHINE_CLASSES: tuple[str, ...] = ("lift", "crane", "excavator", "truck")

# Shown in the in-house analysis - the class's name as an estimator writes it.
MACHINE_LABELS: dict[str, str] = {
    "lift": "Автовишка",
    "crane": "Автокран",
    "excavator": "Багер",
    "truck": "Товарен автомобил / самосвал",
}

# A class is measured only when at least this many awarded analyses carry it
# for the unit - fewer observations are an anecdote, not a basis.
MIN_OBSERVATIONS = 5

# машиносмяна = 8 machine-hours: an hourly line done from a machine keeps the
# machine for the same hour (unit conversion, not an estimate).
_HOURLY_MSM = 0.125

_WS = re.compile(r"\s+")


def _norm(s: str | None) -> str:
    t = (s or "").lower().replace("ё", "е")
    t = re.sub(r"[\"'“”„()\[\],;:]", " ", t)
    return _WS.sub(" ", t).strip()


# ── what the work needs ───────────────────────────────────────────────

# Explicit machine named in the line ("... с автовишка до 15м").
_EXPLICIT = (
    ("lift", re.compile(r"\b(?:авто)?вишк\w*")),
    # 'кранове' alone is as often valves (спирателни кранове) as cranes.
    ("crane", re.compile(r"\bавтокран\w*|\bкранова\s+услуга")),
    ("excavator", re.compile(r"\bбагер\w*|\bекскаватор\w*|\bхидрочук\w*")),
    ("truck", re.compile(r"\bсамосвал\w*|\bкамион\w*")),
)

# Manual work says so - an explicit 'ръчно' cancels the earth-moving machine.
_MANUAL = re.compile(r"\bръчн\w*")

# Something fixed up a pole / mast or on an overhead line: the work is done
# from a lift. The pole may be named or implied by the street-lighting
# register (a street or park luminaire stands on a pole).
# стълбище / стълба / стълби (staircase, ladder) are not poles; the pole is
# стълб, стълбът, стълбове. рогатка is the luminaire bracket that only ever
# hangs on a pole.
_POLE = re.compile(r"\bстълб(?!ищ|а\b|и\b)\w*|\bмачт\w*|\bпилон\w*|\bрогатк\w*")
_HEIGHT_ITEM = re.compile(
    r"\bосветител\w*|\bосветително\s+тяло|\bтяло\b|\bтела\b|\bрогатк\w*|\bконзол\w*|"
    r"\bпрожектор\w*|\bукрас\w*|\bсветещ\w*|\bносач\w*|\bклем\w*|\bгирлянд\w*|"
    r"\bстринг\w*|\bлампичк\w*|\bзавес\w*|\bпроводник\w*"
)
_STREET_LUMINAIRE = re.compile(r"\b(?:улич|парков)\w*\s+(?:\S+\s+){0,2}?(?:осветител\w*|осветително\s+тяло|тяло)")
_OVERHEAD_LINE = re.compile(
    r"\bвъздушн\w*\s+(?:\S+\s+){0,1}?(?:линия|линии|кабел\w*|мрежа)|\bуип\b|\bусукан\w*\s+проводник\w*|\bal-?r\b|\bал-?р\b"
)
# Decorative / festive lighting is hung at height (poles, facades, wires).
_FESTIVE = re.compile(
    r"\bукрас\w*|\bсветещ\w*\s+(?:елемент|кабел|завес|фигур|маркуч)\w*|\bгирлянд\w*|\bстринг\w*|"
    r"\bлампичк\w*|\bсветеща\s+завеса"
)
# Work on a facade's lighting / electrical items.
_FACADE = re.compile(r"\bфасад\w*")
_FACADE_ELECTRIC = re.compile(r"\bкабел\w*|\bлампичк\w*|\bстринг\w*|\bосветл\w*|\bпрожектор\w*|\bукрас\w*|\bзавес\w*|\bсветещ\w*")
# Surface work (painting, cleaning) done on an existing pole or bracket.
_SURFACE_ON_POLE = re.compile(r"\b(?:боядисв|минизир|грундир|почистван|антикор)\w*")

# The pole ITSELF is the object of the operation (not where something hangs):
# taking down / putting up / hauling a pole needs a crane.
_POLE_OBJECT = re.compile(
    r"\b(?:монтаж|демонтаж|изправяне|подмяна|извозване|натоварване|преместване|доставка\s+и\s+монтаж)\w*"
    r"\s+(?:на\s+)?(?:(?!(?:от|на|по|върху|към|за|с|със)\b)\S+\s+){0,2}?(?:стълб(?!ищ|а\b|и\b)|мачт|пилон)\w*"
)

# Earth / pavement work done by machine.
_EARTH = re.compile(r"\bизкоп\w*|\bнасип\w*|\bизкопан\w*|\bтраше\w*|\bзасипк\w*")
_MECHANIZED = re.compile(r"\bмеханиз\w*|\bмашинн\w*")
_BREAK = re.compile(r"\b(?:разкърт|разбив|разваля|разруш)\w*")
_BREAK_OBJECT = re.compile(r"\bнастилк\w*|\bбетон\w*|\bасфалт\w*|\bфундамент\w*|\bплочи\b|\bпаваж\w*|\bунипаваж\w*|\bтротоар\w*")
# Indoor finishes, formwork and anything the line says is broken with a
# hand-held breaker are not excavator work.
_INDOOR = re.compile(
    r"\bзамазк\w*|\bподов\w*|\bмазил\w*|\bтеракот\w*|\bфаянс\w*|\bгранитогрес\w*|\bвътрешн\w*|\bстен\w*|"
    r"\bкофраж\w*|\bетаж\w*|\bфоайе\w*|\bел\.?\s*къртач\w*|\bелектрически\s+къртач\w*|\bръчен\s+къртач\w*"
)

# Hauling away.
_HAUL = re.compile(r"\b(?:извозв|транспортир|превоз|отвоз|депонир)\w*")


def machinery_demand(description: str | None) -> frozenset[str]:
    """Machine classes the line's work cannot be done without.

    Reads only the line's own text. Section headers are deliberately not
    read: a bill files excavation under 'Демонтажни работи' as readily as
    anywhere else, and a header names a chapter, not how each line is done.
    """
    d = _norm(description)
    if not d:
        return frozenset()
    need: set[str] = set()

    for cls, rx in _EXPLICIT:
        if rx.search(d):
            need.add(cls)

    on_pole = bool(_POLE.search(d))
    if (on_pole and _HEIGHT_ITEM.search(d)) or _STREET_LUMINAIRE.search(d):
        need.add("lift")
    if _OVERHEAD_LINE.search(d) or _FESTIVE.search(d):
        need.add("lift")
    if _FACADE.search(d) and _FACADE_ELECTRIC.search(d):
        need.add("lift")
    if (on_pole or re.search(r"\bконзол\w*", d)) and _SURFACE_ON_POLE.search(d):
        need.add("lift")

    if _POLE_OBJECT.search(d):
        need.add("crane")
        if re.search(r"\b(?:извоз|натовар|демонтаж|преместв)\w*", d):
            need.add("truck")

    manual = bool(_MANUAL.search(d))
    if not manual:
        if _EARTH.search(d) and _MECHANIZED.search(d):
            need.add("excavator")
        if _BREAK.search(d) and _BREAK_OBJECT.search(d) and not _INDOOR.search(d):
            need.add("excavator")
    if _HAUL.search(d):
        need.add("truck")
    return frozenset(need)


# ── what a recipe carries ─────────────────────────────────────────────

_CLASS_BY_NAME = (
    ("lift", re.compile(r"вишк")),
    ("crane", re.compile(r"автокран|кранов|манипулатор|с\s+кран|бордов\w*\s+(?:\S+\s+)?(?:с\s+)?кран")),
    ("excavator", re.compile(r"багер|екскаватор|хидрочук|къртач|товарач")),
    ("truck", re.compile(r"самосвал|товарен|камион|бордов")),
)


def machine_class(name: str | None) -> str | None:
    """The class a recipe's machinery row belongs to, by its name; None when
    it is none of the four (a hand tool, a generator, a roller...)."""
    n = _norm(name)
    for cls, rx in _CLASS_BY_NAME:
        if rx.search(n):
            return cls
    return None


def precedent_has_machinery(resources: Any) -> bool:
    """True when an awarded analysis lists at least one machinery row."""
    if not isinstance(resources, list):
        return False
    return any(
        isinstance(r, dict) and (r.get("cls") or r.get("kind") or r.get("type")) in ("machinery", "machine")
        for r in resources
    )


# ── the observed basis for in-house machine rows ──────────────────────

def unit_family(unit: str | None) -> str | None:
    """'бр' / 'м' / 'м2' / 'м3' / 'час' for the units a machine quantity is
    observed per; None for anything else."""
    u = (unit or "").lower().replace(".", "").replace(" ", "").replace("³", "3").replace("²", "2")
    if u in ("бр", "брой", "броя", "pcs", "pc"):
        return "бр"
    if u in ("м", "m", "м'", "мл", "лм", "линм"):
        return "м"
    if u in ("м2", "m2", "квм"):
        return "м2"
    if u in ("м3", "m3", "кубм"):
        return "м3"
    if u in ("чч", "час", "ч", "мч", "h", "чсм"):
        return "час"
    return None


_basis_cache: dict[str, Any] | None = None


async def observed_machine_basis(session: AsyncSession) -> dict[str, Any]:
    """Median rate per машиносмяна and median quantity per unit of work, per
    machine class, measured over every machinery row of the awarded
    analyses (``oe_norm_precedent``). Cached for the process - the library
    changes only through its ingest lanes, after which the app restarts.

    Returns ``{"rate": {cls: (median, n)}, "qty": {(cls, unit): (median, n)}}``.
    """
    global _basis_cache
    if _basis_cache is not None:
        return _basis_cache
    rates: dict[str, list[float]] = {c: [] for c in MACHINE_CLASSES}
    qtys: dict[tuple[str, str], list[float]] = {}
    try:
        rows = (
            await session.execute(
                text(
                    "SELECT p.unit, r->>'name', r->>'qty', r->>'rate', r->>'unit' "
                    "FROM oe_norm_precedent p, jsonb_array_elements("
                    "CASE WHEN jsonb_typeof(p.resources) = 'array' THEN p.resources "
                    "ELSE '[]'::jsonb END) r "
                    "WHERE r->>'cls' = 'machinery'"
                )
            )
        ).all()
    except Exception:  # noqa: BLE001 - no basis is an honest empty, never a guess
        rows = []
    for p_unit, name, q, r, m_unit in rows:
        cls = machine_class(name)
        if cls is None:
            continue
        if (m_unit or "").lower().replace(".", "").strip() != "мсм":
            continue
        try:
            qf, rf = float(q), float(r)
        except (TypeError, ValueError):
            continue
        if qf <= 0 or rf <= 0:
            continue
        rates[cls].append(rf)
        fam = unit_family(p_unit)
        if fam is not None and fam != "час":
            qtys.setdefault((cls, fam), []).append(qf)
    basis = {
        "rate": {c: (statistics.median(v), len(v)) for c, v in rates.items() if len(v) >= MIN_OBSERVATIONS},
        "qty": {k: (statistics.median(v), len(v)) for k, v in qtys.items() if len(v) >= MIN_OBSERVATIONS},
    }
    _basis_cache = basis
    return basis


def reset_basis_cache() -> None:
    global _basis_cache
    _basis_cache = None


def machine_rows_for(
    demand: frozenset[str],
    unit: str | None,
    basis: dict[str, Any],
    present: list[tuple[str, str, float, float]] | None = None,
) -> tuple[list[tuple[str, str, float, float]], list[str]]:
    """Machine rows ``(name, 'мсм', qty, rate)`` for the demanded classes the
    template does not already carry, from the observed basis.

    The lift keeps the in-house template's own row (Автовишка 0.04 мсм @ 160,
    the quantity the awarded analyses also show per бр.) on a per-piece line;
    on other units its quantity is the observed one. A class with no
    observation for the line's unit is returned in ``unobserved`` and gets no
    row - a missing basis stays visible, it is never filled with a guess.
    """
    have = {machine_class(r[0]) for r in (present or [])}
    if any("автовишка / автокран" in _norm(r[0]) for r in (present or [])):
        have |= {"lift", "crane"}
    fam = unit_family(unit)
    rows: list[tuple[str, str, float, float]] = []
    unobserved: list[str] = []
    for cls in MACHINE_CLASSES:
        if cls not in demand or cls in have:
            continue
        if cls == "lift" and fam == "бр":
            rows.append(("Автовишка / Автокран", "мсм", 0.04, 160.0))
            continue
        rate = (basis.get("rate") or {}).get(cls)
        if fam == "час":
            qty = (_HOURLY_MSM, 0)
        else:
            qty = (basis.get("qty") or {}).get((cls, fam)) if fam else None
        if rate is None or qty is None:
            unobserved.append(cls)
            continue
        rows.append((MACHINE_LABELS[cls], "мсм", float(qty[0]), float(rate[0])))
    return rows, unobserved
