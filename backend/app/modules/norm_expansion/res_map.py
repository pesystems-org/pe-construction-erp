# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Resource → corpus rate map — the resolver behind explode_norm.

Single source of the scoring core: ``scripts/map_norm_resources.py`` runs
it over the whole ``oe_norm_res`` table; ``norm_admin._store_recipe`` calls
:func:`map_resources` at mint time so a freshly created оперNNN card is
priceable the moment its norm exists — a minted card with no map row
explodes 100% unpriced (real defect: the ~1,000 derived norms minted
before their cards were mapped showed every row 'без цена').

A row is ``resolved`` only past score+margin+spec gates; below the floor
it stays ``unresolved`` — no honest candidate is ever fabricated. Rows the
operator picked (``method='operator'``) are never overwritten.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import defaultdict
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RESOLVE_SCORE = 0.85
RESOLVE_MARGIN = 0.10
AMBIG_FLOOR = 0.55
TOP_K = 5

GROUP_SEED = {0: "labor", 1: "materials", 2: "machinery"}

_NS = uuid.uuid5(uuid.NAMESPACE_URL, "https://tenderops.io/gaudi-norm-map")


def map_uid(kod: str, group_id: int) -> str:
    return str(uuid.uuid5(_NS, f"{kod}:{group_id}"))


# GaudyResource names are DBISAM-era Bulgarian where glyph lookalikes leak
# into words (БЕН3ИН = БЕНЗИН, ДИ3ЕЛОВ = ДИЗЕЛОВ, КЕРАМ3ИТ = КЕРАМЗИТ). The
# fold fires only on a digit with a Cyrillic neighbour inside a token that
# holds >=3 letters, so real designations (К3, Ф110, МТ3) survive.
_DIGIT_LETTER = {"3": "З", "0": "О", "6": "Б"}
_CYR = "А-ЯЪЬЮа-яъью"


def _undigit(match: re.Match) -> str:
    tok = match.group(0)
    if len(re.findall(f"[{_CYR}]", tok)) < 3:
        return tok
    out = []
    for i, ch in enumerate(tok):
        nb = tok[i - 1] if i else ""
        na = tok[i + 1] if i + 1 < len(tok) else ""
        if ch in _DIGIT_LETTER and (re.match(f"[{_CYR}]", nb or " ") or re.match(f"[{_CYR}]", na or " ")):
            out.append(_DIGIT_LETTER[ch])
        else:
            out.append(ch)
    return "".join(out)


def gaudi_name(text: str) -> str:
    """Gaudi-side abbreviation/spelling alignment before tokenizing."""
    s = re.sub(rf"[{_CYR}0-9]+", _undigit, text or "")
    s = re.sub(r"(?i)\bел\.?\s*енергия\b", "ЕЛЕКТРИЧЕСКА ЕНЕРГИЯ", s)
    s = re.sub(r"(?i)\bр-р\b", "РАЗТВОР", s)
    s = re.sub(r"(?i)\bм-ра\b", "МАЗИЛКА", s)
    return s


# Gaudi unit spellings the matcher's unit map doesn't know.
_GAUDI_UNIT = {"квтч": "kwh", "гр.": "g", "гр": "g", "бр": "бр."}


def spec_tokens(toks: frozenset) -> frozenset:
    """Numeric/spec tokens — sizes, ratios, марка numbers. Spec equality is
    required for ``resolved``: 'ТАПА ПОЦИНКОВАНА 2"' may never auto-bind to
    a 1/2" card just because the rest of the name matches."""
    return frozenset(t for t in toks if any(c.isdigit() for c in t))


def res_tokens(text: str, *, gaudi: bool = False) -> frozenset:
    from app.modules.cost_match.bulgarian import deabbreviate
    from app.modules.cost_match.matcher import normalize_text

    if gaudi:
        text = gaudi_name(text)
    return frozenset(normalize_text(deabbreviate(text)).split())


def res_score(rt: frozenset, ct: frozenset) -> float:
    if not rt or not ct:
        return 0.0
    inter = len(rt & ct)
    if not inter:
        return 0.0
    jac = inter / len(rt | ct)
    ovl = inter / min(len(rt), len(ct))
    return 0.5 * jac + 0.5 * ovl


async def load_pools(
    session: AsyncSession,
) -> dict[int, list[tuple[str, str, str, Any, str, str | None, frozenset]]]:
    """The buildly rate cards each resource bucket maps against."""
    pools: dict[int, list] = {0: [], 1: [], 2: []}
    for g, seed in GROUP_SEED.items():
        rows = (
            await session.execute(
                text(
                    "SELECT code, description, unit, rate, currency, "
                    "       metadata->>'seed_file' AS seed_file "
                    "FROM oe_costs_item "
                    "WHERE source='buildly' AND is_active "
                    "  AND metadata->>'seed_file' LIKE :seed"
                ),
                {"seed": f"%{seed}%"},
            )
        ).mappings().all()
        pools[g] = [
            (r["code"], r["description"], r["unit"], r["rate"], r["currency"],
             r["seed_file"], res_tokens(r["description"]))
            for r in rows
        ]
    return pools


def score_one(
    res_name: str,
    res_unit: str | None,
    group_id: int,
    pool: list,
) -> tuple[str, float, float | None, dict | None, list[dict]]:
    """Score one resource against its bucket pool. Returns
    (status, best, margin, matched, candidates)."""
    from app.modules.cost_match.matcher import units_compatible

    rt = res_tokens(res_name, gaudi=True)
    rspec = spec_tokens(rt)
    unit = _GAUDI_UNIT.get((res_unit or "").strip().lower(), res_unit)
    ix: dict[str, list[int]] = defaultdict(list)
    for i, c in enumerate(pool):
        for t in c[6]:
            ix[t].append(i)
    cand_idx = sorted({i for t in rt for i in ix.get(t, [])})
    scored = []
    for i in cand_idx:
        code, desc, c_unit, rate, cur, seed, ct = pool[i]
        if units_compatible(unit, c_unit) is False:
            continue
        s = res_score(rt, ct)
        if s > 0:
            scored.append((s, code, desc, c_unit, rate, cur, seed,
                           rspec == spec_tokens(ct)))
    scored.sort(key=lambda x: -x[0])
    top = scored[:TOP_K]
    best = top[0][0] if top else 0.0
    spec_ok = top[0][7] if top else False
    margin = (top[0][0] - top[1][0]) if len(top) > 1 else 1.0
    if best >= RESOLVE_SCORE and margin >= RESOLVE_MARGIN and spec_ok:
        status = "resolved"
    elif best >= AMBIG_FLOOR:
        status = "ambiguous"
    else:
        status = "unresolved"
    display = sorted(top, key=lambda x: (x[7], x[0]), reverse=True)
    cands = [
        {"code": co, "desc": de, "unit": u, "rate": ra, "currency": cu,
         "score": round(s, 4), "spec_ok": sp}
        for s, co, de, u, ra, cu, _sd, sp in display
    ]
    matched = None
    if status == "resolved":
        b = top[0]
        matched = {"code": b[1], "desc": b[2], "unit": b[3], "rate": b[4],
                   "currency": b[5], "score": round(b[0], 4), "seed_file": b[6]}
    return (status, round(best, 4),
            round(margin, 4) if len(top) > 1 else None, matched, cands)


async def map_resources(
    session: AsyncSession,
    rows: list[dict[str, Any]],
) -> int:
    """Map freshly minted resource cards at create time.

    ``rows`` are ``{kod, group_id, name, unit}``. Upserts one
    ``oe_norm_res_map`` row per card (resolved / ambiguous / unresolved +
    shortlist) so ``explode_norm`` can price or hint them immediately;
    operator picks are never overwritten. Returns cards mapped."""
    if not rows:
        return 0
    pools = await load_pools(session)
    out = []
    for r in rows:
        g = int(r["group_id"])
        status, best, margin, matched, cands = score_one(
            str(r.get("name") or ""), r.get("unit"), g, pools.get(g, [])
        )
        out.append({
            "id": map_uid(str(r["kod"]), g),
            "k": str(r["kod"]),
            "g": g,
            "st": status,
            "m": "auto_v1",
            "cc": matched["code"] if matched else None,
            "sc": best,
            "mg": margin,
            "ma": json.dumps(matched, ensure_ascii=False) if matched else None,
            "ca": json.dumps(cands, ensure_ascii=False),
        })
    await session.execute(
        text(
            "INSERT INTO oe_norm_res_map "
            "(id, kod, group_id, status, method, costs_code, score, margin,"
            " matched, candidates) "
            "VALUES (:id,:k,:g,:st,:m,:cc,:sc,:mg,"
            " CAST(:ma AS json), CAST(:ca AS json)) "
            "ON CONFLICT (kod, group_id) DO UPDATE SET "
            "  status=EXCLUDED.status, method=EXCLUDED.method,"
            "  costs_code=EXCLUDED.costs_code, score=EXCLUDED.score,"
            "  margin=EXCLUDED.margin, matched=EXCLUDED.matched,"
            "  candidates=EXCLUDED.candidates, updated_at=now() "
            "WHERE oe_norm_res_map.method <> 'operator'"
        ),
        out,
    )
    return len(out)
