"""Synthesize a DRAFT norm for a KCC line the library cannot answer.

The library covers ~67k УСН norms + operator-minted derivatives, but a
line still comes up the book never phrased (улей, тактилни, LED тела).
When ``norm_candidates`` finds nothing honest, this module composes a
draft norm instead of leaving the line unanswered - a recipe assembled
from real evidence, never an invented norm:

1. **Observed** — a won-tender анализ (``oe_norm_precedent``) whose name
   matches the line carries the bidder's real recipe; its rows transfer
   verbatim, tagged ``observed``.
2. **Adapted** — the nearest norm's recipe re-points the structure:
   quantities observed on a sibling work, tagged ``adapted:<jifwr>``.
3. **Bounded** — the СЕК норма-време ranges (``norm_time_sec_bg.json``)
   bound and sanity-check the labor rows: a synthesized labor qty
   outside the documented range is flagged, never silently kept.

The output is a DRAFT. Nothing here persists into ``oe_norm_task`` —
the operator reviews/edits, then ``POST .../norm-draft/confirm`` mints
the row (origin='synthesized'). An unsynthesizable line reports
``basis='insufficient'`` — an honest no-answer, not a fabricated norm.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import text as _sql
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.cost_match.matcher import normalize_text
from app.modules.norm_expansion import gaudi_analysis as ga

_NORM_TIME_JSON = Path(__file__).with_name("norm_time_sec_bg.json")

_GROUP_NAMES = {0: "Труд", 1: "Материали", 2: "Механизация"}

# ── Resource cleaning (shared with scripts/_gen_derived_norms.py) ─────────

_CLS_TO_GROUP = {
    "labor": 0, "труд": 0,
    "materials": 1, "material": 1, "материали": 1, "материал": 1,
    "services": 1, "service": 1, "assembly": 1,
    "machinery": 2, "механизация": 2, "мсм": 2, "transport": 2,
}
# Vague-cls rows must be inferred from the unit, else a worker billed
# in чч lands in the materials bucket (real case: 'Ел. Работник' filed
# under the analysis's materials section).
_LABOR_UNITS = {
    "ч.ч.", "ч.ч", "чч", "чч.", "ччас", "час", "човешки час", "чов.ч",
    "чов.-ч", "човч",
}
_MACH_UNITS = {
    "мсм", "мсм.", "маш-см", "маш.см", "маш.ч", "маш-см.", "маш-смена",
    "мч", "м.ч", "м.ч.", "машина-см",
}
_MACH_NAME = re.compile(
    r"(транспорт|самосвал|автовишка|вишка|багер|кран\b|товарен|"
    r"бетонпомпа|трамбовка|вибро|валяк|фреза|компресор|мотопомпа|"
    r"платформа|мотокар|телескоп|камион|влекач|ремишето)",
    re.IGNORECASE,
)
# Column-collapsed resource names: 'Работник ч.ч. 0,27 10,00' carries
# name|unit|qty|rate in one string - reconstruct all four.
_COLLAPSED = re.compile(
    r"^(?P<n>.*?)\s*(?P<u>ч\.ч\.?|чч|мсм\.?|маш[.-]см\.?|маш\.ч|мч|"
    r"компл\.?|к-т|бр\.?|м3|м2|кг|тн|т\.|м)\s+(?P<q>[\d.,]+)\s+"
    r"(?P<r>[\d.,]+)\s*$",
    re.IGNORECASE,
)

_TAIL_CUT = re.compile(
    r"\s+(съгласно|вкл\.|включително|по проект|по цс|по бдс|"
    r"бдс\s|по указания|считано от)\b.*$",
    re.IGNORECASE | re.DOTALL,
)
_REF_RE = re.compile(r"<<[^>]*>>|«[^»]*»")
_ANALYSIS_PFX = re.compile(
    r"^\s*анализ\s+[0-9A-Za-zА-Яа-я.-]+\s*[-–]?\s*", re.IGNORECASE
)
_FIRM_PFX = re.compile(r"^\s*(?:вфц|вфс|вфп|фирмена цена)\s+", re.IGNORECASE)
_SECTION_PFX = re.compile(
    r"^\s*(?:[iіІvVxX]+[.,]?|[0-9]+[.,])\s*"
    r"(?:[А-ЯІіA-Z .]*работи|[А-ЯІіA-Z .]*монтажни)?\s*[-–—:]?\s*",
    re.IGNORECASE,
)
_PAGE_REF = re.compile(r"\bстр\.?\s*\d+\s*(?:от\s*\d+)?\s*", re.IGNORECASE)
_POS_PFX = re.compile(r"^\s*[0-9]{1,3}\s+(?=[А-Яа-яA-Za-z])")


def res_group(row: dict) -> int:
    cls = str(row.get("cls") or "").strip().lower()
    if cls in ("labor", "труд"):
        return 0
    if cls in ("machinery", "механизация", "мсм", "transport"):
        return 2
    unit = str(row.get("unit") or "").strip().lower().rstrip(".")
    if unit in _LABOR_UNITS:
        return 0
    if unit in _MACH_UNITS or _MACH_NAME.search(
        str(row.get("name") or "")
    ):
        return 2
    return 1


def res_clean(row: dict) -> dict:
    """Return the resource row with column-collapsed names reconstructed
    ('Работник ч.ч. 0,27 10,00' -> name 'Работник', unit 'ч.ч.',
    qty 0.27). The stored qty on such rows is a parse default, the
    embedded tail is what the source document actually shows."""
    r = dict(row)
    m = _COLLAPSED.match(str(r.get("name") or "").strip())
    if m:
        nm, unit, qty = m.group("n").strip(), m.group("u"), m.group("q")
        try:
            q = float(qty.replace(",", "."))
        except ValueError:
            q = 0.0
        if not nm:
            nm = "Работник" if unit.lower().rstrip(".") in _LABOR_UNITS \
                else "Механизация"
        r["name"], r["unit"] = nm, unit.rstrip(".")
        if q > 0:
            r["qty"] = q
    return r


def clean_norm_name(name: str) -> str:
    """Strip document prose and section furniture into book-style caps."""
    n = _REF_RE.sub(" ", name or "")
    n = _ANALYSIS_PFX.sub("", n)
    n = _FIRM_PFX.sub("", n)
    n = _SECTION_PFX.sub("", n)
    n = _POS_PFX.sub("", n)
    n = _PAGE_REF.sub(" ", n)
    n = _TAIL_CUT.sub("", n)
    n = " ".join(n.split()).strip(" ,;:-")
    return n.upper()


# ── СЕК норма-време knowledge ──────────────────────────────────────────────

_norm_time_cache: dict[str, Any] | None = None


def _norm_time_data() -> dict[str, Any]:
    global _norm_time_cache
    if _norm_time_cache is None:
        _norm_time_cache = json.loads(
            _NORM_TIME_JSON.read_text(encoding="utf-8")
        )
    return _norm_time_cache


def reset_norm_time_cache() -> None:
    global _norm_time_cache
    _norm_time_cache = None


_UNIT_FOLD = {
    "м2": "м2", "м²": "м2", "кв.м": "м2", "кв. м": "м2", "квм": "м2",
    "m2": "м2", "sqm": "м2",
    "м3": "м3", "м³": "м3", "куб.м": "м3", "куб. м": "м3", "m3": "м3",
    "т": "т", "тн": "т", "тон": "т", "t": "т",
    "кг": "кг", "kg": "кг",
    "м": "м", "м.д.": "м", "м.д": "м", "л.м": "м",
    "бр": "бр", "бр.": "бр", "брой": "бр",
    "бр/к-т": "бр",
}


def _unit_fold(unit: str | None) -> str:
    u = (unit or "").strip().lower()
    return _UNIT_FOLD.get(u, u)


def _fold_hit(trigger: str, desc_toks: set[str], desc_norm: str) -> bool:
    """Folded-prefix hit: trigger token reaches a desc token by the same
    й→и folding norm recall uses; multi-word triggers substring-match
    the normalized line."""
    tr = trigger.strip().lower()
    if " " in tr:
        return ga._fold_yi(tr) in ga._fold_yi(desc_norm)
    tf = ga._fold_yi(tr)
    return any(t.startswith(tf) or tf.startswith(t) for t in
               (ga._fold_yi(t) for t in desc_toks))


def norm_time_lookup(
    description: str, unit: str | None
) -> dict[str, Any] | None:
    """The СЕК норма-време bound matching this line, if any.

    Every trigger group in ``all_of`` must hit the line (folded prefix);
    a class with declared ``units`` only fires when the line's unit folds
    into the same dimension. A matched ``variant`` refines the range.
    Corrections (височина>4м, крива, тесни помещения) attach their pct
    bumps - the draft carries them as an adjusted outer bound.
    """
    data = _norm_time_data()
    desc_norm = normalize_text(description or "")
    desc_toks = set(desc_norm.split())
    uf = _unit_fold(unit)

    best: dict[str, Any] | None = None
    best_groups = 0
    for cls in data.get("classes", []):
        units = cls.get("units") or []
        if units and uf and uf not in units:
            continue
        groups = cls.get("all_of") or []
        if not groups:
            continue
        if not all(
            any(_fold_hit(t, desc_toks, desc_norm) for t in g)
            for g in groups
        ):
            continue
        if len(groups) > best_groups:
            best, best_groups = cls, len(groups)

    if best is None:
        return None

    lo, hi = float(best["hh_lo"]), float(best["hh_hi"])
    note = best.get("note") or ""
    variant_hit = None
    for v in best.get("variants") or []:
        if any(
            _fold_hit(t, desc_toks, desc_norm)
            for t in v.get("triggers", [])
        ):
            lo, hi = float(v["hh_lo"]), float(v["hh_hi"])
            note = v.get("note") or note
            variant_hit = v
            break

    corrections: list[dict[str, Any]] = []
    adj_lo, adj_hi = lo, hi
    for c in data.get("corrections", []):
        if any(
            ga._fold_yi(t) in ga._fold_yi(desc_norm)
            for t in c.get("triggers", [])
        ):
            corrections.append(
                {"id": c["id"], "label": c["label"],
                 "pct_lo": c["pct_lo"], "pct_hi": c["pct_hi"]}
            )
            adj_lo = round(adj_lo * (1 + float(c["pct_lo"]) / 100), 3)
            adj_hi = round(adj_hi * (1 + float(c["pct_hi"]) / 100), 3)

    return {
        "class_id": best["id"],
        "label": best["label"],
        "hh_lo": lo,
        "hh_hi": hi,
        "adj_lo": adj_lo,
        "adj_hi": adj_hi,
        "note": note,
        "variant": variant_hit is not None,
        "corrections": corrections,
        "unit": uf or (best.get("units") or [""])[0],
        "source": data["meta"]["source"],
    }


# ── Book home ──────────────────────────────────────────────────────────────


async def resolve_book(
    session: AsyncSession,
    name: str,
    unit: str | None,
    *,
    resolved_jifwr: str | None = None,
) -> int | None:
    """Honest home for a synthesized norm, in order of evidence."""
    if resolved_jifwr:
        b = (
            await session.execute(
                _sql("SELECT book_id FROM oe_norm_task WHERE jifwr=:j"),
                {"j": resolved_jifwr},
            )
        ).scalar()
        if b is not None:
            return int(b)
    anchored = ga.anchor_books([name], await ga.book_catalog(session))
    if anchored:
        return int(anchored[0]["book_id"])
    cands = await ga.norm_candidates(session, name, unit, limit=1)
    if cands:
        return int(cands[0]["book_id"])
    return None


async def _lib_res_index(
    session: AsyncSession,
) -> dict[tuple[int, str, str], str]:
    """(group, normalized name, folded unit) -> kod across oe_norm_res."""
    out: dict[tuple[int, str, str], str] = {}
    rows = (
        await session.execute(
            _sql("SELECT kod, group_id, name, unit FROM oe_norm_res")
        )
    ).mappings().all()
    for r in rows:
        out[(
            r["group_id"],
            normalize_text(r["name"] or ""),
            _unit_fold(r["unit"]),
        )] = r["kod"]
    return out


async def _norm_recipe(
    session: AsyncSession, jifwr: str
) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            _sql(
                "SELECT r.kod, r.group_id, r.ordinal, r.qty, r.koef, "
                "       s.name, s.unit "
                "FROM oe_norm_resrec r "
                "JOIN oe_norm_res s ON s.kod=r.kod "
                "  AND s.group_id=r.group_id "
                "WHERE r.jifwr=:j ORDER BY r.ordinal"
            ),
            {"j": jifwr},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def _precedent_full(
    session: AsyncSession, prec_id: str
) -> dict[str, Any] | None:
    row = (
        await session.execute(
            _sql(
                "SELECT id, jifwr, resolved_jifwr, name, unit, "
                "       resources, source_doc, instance_count "
                "FROM oe_norm_precedent WHERE id = :p"
            ),
            {"p": prec_id},
        )
    ).mappings().first()
    return dict(row) if row else None


# ── The draft ──────────────────────────────────────────────────────────────


async def synthesize_norm(
    session: AsyncSession,
    description: str,
    unit: str | None = None,
    *,
    context: str | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Compose a reviewable draft norm from the closest real evidence.

    Evidence ladder: observed precedent recipe > adapted nearest-norm
    recipe > honest no-answer. Every row carries its basis tag; the
    СЕК labor bound annotates group-0 totals against the documented
    range. Never writes - confirm is a separate, operator-only step.
    """
    desc = (description or "").strip()
    draft: dict[str, Any] = {
        "draft": True,
        "status": "draft",
        "origin": "synthesized",
        "name": clean_norm_name(desc),
        "unit": (unit or "").strip() or None,
        "basis": "insufficient",
        "basis_ref": None,
        "book_id": None,
        "book_name": None,
        "resources": [],
        "labor_bound": None,
        "evidence": {"candidates": [], "precedents": []},
    }
    if not desc:
        draft["reason"] = "empty description"
        return draft

    cands = await ga.norm_candidates(
        session, desc, unit, context=context, limit=limit
    )
    precs = await ga.precedent_suggestions(
        session, desc, unit, context=context, limit=limit
    )
    draft["evidence"]["candidates"] = [
        {
            "jifwr": c["jifwr"], "name": c["name"], "unit": c["unit"],
            "score": c["score"], "unit_compatible": c["unit_compatible"],
        }
        for c in cands[:3]
    ]
    draft["evidence"]["precedents"] = [
        {
            "id": p["id"], "name": p["name"], "unit": p["unit"],
            "score": p["score"], "unit_compatible": p["unit_compatible"],
        }
        for p in precs[:3]
    ]

    lib = await _lib_res_index(session)
    resources: list[dict[str, Any]] = []
    basis = "insufficient"
    basis_ref: str | None = None
    resolved_anchor: str | None = None

    # 1. Observed: the best unit-compatible precedent carrying a recipe.
    prec_hit = next(
        (p for p in precs if p["unit_compatible"]), precs[0] if precs else None
    )
    if prec_hit is not None:
        full = await _precedent_full(session, prec_hit["id"])
        if full and full.get("resources"):
            resolved_anchor = full.get("resolved_jifwr")
            for r in full["resources"]:
                r = res_clean(r)
                g = res_group(r)
                qty = r.get("qty") or 0
                try:
                    q = float(qty)
                except (TypeError, ValueError):
                    q = 0.0
                if q <= 0:
                    continue
                row: dict[str, Any] = {
                    "name": (r.get("name") or "")[:255],
                    "unit": (r.get("unit") or "")[:32],
                    "qty": q,
                    "koef": float(r.get("koef") or 1),
                    "group_id": g,
                    "group_name": _GROUP_NAMES[g],
                    "basis": "observed",
                    "basis_ref": prec_hit["id"],
                }
                if r.get("rate"):
                    row["observed_rate"] = r["rate"]
                key = (
                    g,
                    normalize_text(row["name"]),
                    _unit_fold(row["unit"]),
                )
                if key in lib:
                    row["kod"] = lib[key]
                resources.append(row)
            if resources:
                basis, basis_ref = "observed_precedent", prec_hit["id"]

    # 2. Adapted: the nearest recipe-BEARING norm lends its structure -
    # a higher-ranked norm with an empty recipe cannot draft anything and
    # falls through to the next candidate, never to a fabricated recipe.
    if not resources and cands:
        ordered = sorted(
            cands, key=lambda c: not c["unit_compatible"]
        )
        for top in ordered:
            rows = await _norm_recipe(session, top["jifwr"])
            if not rows:
                continue
            for r in rows:
                resources.append(
                    {
                        "name": r["name"], "unit": r["unit"],
                        "qty": float(r["qty"]), "koef": float(r["koef"]),
                        "group_id": r["group_id"],
                        "group_name": _GROUP_NAMES.get(
                            r["group_id"], str(r["group_id"])
                        ),
                        "kod": r["kod"],
                        "basis": "adapted",
                        "basis_ref": top["jifwr"],
                    }
                )
            basis, basis_ref = "adapted_norm", top["jifwr"]
            break

    draft["basis"], draft["basis_ref"] = basis, basis_ref
    draft["resources"] = resources
    if draft["unit"] is None and prec_hit is not None:
        draft["unit"] = prec_hit["unit"]
    if draft["unit"] is None and cands:
        draft["unit"] = cands[0]["unit"]

    # Book home: the analysis's own anchor outranks vocabulary anchors.
    book_id = await resolve_book(
        session, draft["name"], draft["unit"],
        resolved_jifwr=resolved_anchor,
    )
    draft["book_id"] = book_id
    if book_id is not None:
        for b in await ga.book_catalog(session):
            if b["book_id"] == book_id:
                draft["book_name"] = b.get("name")
                break

    # 3. Bounded: the СЕК норма-време range checks the labor rows.
    bound = norm_time_lookup(desc, draft["unit"])
    if bound is not None:
        labor_total = sum(
            r["qty"] * r["koef"]
            for r in resources if r["group_id"] == 0
        )
        bound = dict(bound)
        bound["labor_total"] = round(labor_total, 4)
        bound["within_bound"] = (
            labor_total == 0
            or bound["adj_lo"] <= labor_total <= bound["adj_hi"]
        )
        draft["labor_bound"] = bound

    return draft


def draft_to_recipe_args(draft: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``create_norm`` resources argument from a stored draft: rows
    carrying a real ``kod`` pass through as catalog picks, the rest mint
    оперNNN custom resources."""
    out: list[dict[str, Any]] = []
    for r in draft.get("resources") or []:
        qty = r.get("qty")
        try:
            q = float(qty)
        except (TypeError, ValueError):
            q = 0.0
        if q <= 0:
            continue
        if r.get("kod"):
            out.append(
                {
                    "kod": str(r["kod"]),
                    "group_id": int(r["group_id"]),
                    "qty": q,
                    "koef": float(r.get("koef") or 1),
                }
            )
        else:
            out.append(
                {
                    "custom": {
                        "name": (r.get("name") or "")[:255],
                        "unit": (r.get("unit") or "")[:32],
                        "group_id": int(r["group_id"]),
                    },
                    "qty": q,
                    "koef": float(r.get("koef") or 1),
                }
            )
    return out
