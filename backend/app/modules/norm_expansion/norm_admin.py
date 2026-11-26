# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Operator norm authoring — the hub's write side.

``create_norm`` allocates the next шифър INSIDE the chosen book (the
operator picks the book, never the number — the hub's job is to keep the
series contiguous), writes the task + recipe + gram shingles, and the
row is recallable by ``norm_candidates`` immediately. ``origin='operator'``
marks every authored row so ``import_norms_gaudi`` preserves it across
library reloads; operator edits of library rows set ``edited`` and the
importer's overwrite-then-restore keeps the correction authoritative.

Library rows cannot be deleted (they are source evidence — correct them
by editing); operator rows delete freely.
"""

from __future__ import annotations

import functools
import re
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.cost_match.matcher import normalize_text
from app.modules.costs.corpus_gate import corpus_write_armed
from app.modules.costs.repository import _CYR_LOWER, _CYR_UPPER
from app.modules.norm_expansion.gaudi_analysis import _fold_corrupt_chars

_NS = uuid.uuid5(uuid.NAMESPACE_URL, "https://tenderops.io/gaudi-norms")


def _armed_norm_write(fn):
    """Admin norm editor = a sanctioned writer of the norm library (v68 gate; BUGHUNT F16/F18,
    2026-11-23). Callers are admin-only routes (norms.admin). The gate opens for exactly this
    call and is restored afterwards, so write authority never leaks into the caller's
    transaction. (Also fixes delete_norm, whose gram delete hit the v67-gated
    oe_norm_task_gram unarmed.)"""
    @functools.wraps(fn)
    async def wrapper(session, *args, **kwargs):
        async with corpus_write_armed(session):
            return await fn(session, *args, **kwargs)
    return wrapper


def _uid(table: str, key: str) -> str:
    return str(uuid.uuid5(_NS, f"{table}:{key}"))


_RES_KIND = {0: "труд", 1: "материали", 2: "механизация"}


async def _write_grams(session: AsyncSession, jifwr: str, name_norm: str) -> None:
    # Legacy oe_norm_task_gram shingle table is superseded by in-memory
    # _task_tok_postings in gaudi_analysis.py; keep table empty.
    _ = (session, jifwr, name_norm)


async def alloc_jifwr(session: AsyncSession, book_id: int) -> str:
    """Next available numeric шифър in the book's own series — max+1
    zero-padded to the max's width. Books whose norms are all
    non-numeric (G-codes) start a fresh 12-digit series keyed on the
    book id. Serialized on the book row so concurrent saves can't
    collide."""
    row = (
        await session.execute(
            text(
                "SELECT book_id FROM oe_norm_book WHERE book_id=:b "
                "FOR UPDATE"
            ),
            {"b": book_id},
        )
    ).first()
    if row is None:
        raise LookupError(f"book {book_id} not found")
    j = (
        await session.execute(
            text(
                "SELECT jifwr FROM oe_norm_task "
                "WHERE book_id=:b AND jifwr ~ '^[0-9]+$' "
                "ORDER BY jifwr::numeric DESC LIMIT 1"
            ),
            {"b": book_id},
        )
    ).scalar()
    if j:
        return str(int(j) + 1).zfill(len(j))
    return f"{book_id}" + "0" * (11 - len(str(book_id))) + "1"


async def search_resources(
    session: AsyncSession,
    q: str,
    group_id: int | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Recipe-editor resource picker: name substring or код prefix over
    oe_norm_res, optionally scoped to a bucket (0 труд / 1 материали /
    2 механизация)."""
    conds, params = ["1=1"], {"lim": limit}
    qq = normalize_text(q or "").strip()
    if qq:
        toks = qq.split()
        # C-locale cluster: lower() does not fold Cyrillic - translate()
        # is the codebase's collation-free fold (costs.repository._folded).
        name_all = " AND ".join(
            f"translate(name, :up, :lo) LIKE :t{i}"
            for i in range(len(toks))
        )
        for i, t in enumerate(toks):
            params[f"t{i}"] = f"%{t}%"
        params["up"], params["lo"] = _CYR_UPPER, _CYR_LOWER
        conds.append(f"(({name_all}) OR kod LIKE :kq)")
        params["kq"] = f"{qq}%"
    if group_id is not None:
        conds.append("group_id=:g")
        params["g"] = group_id
    where = " AND ".join(conds)
    rows = (
        await session.execute(
            text(
                "SELECT kod, group_id, name, unit, price, price_currency "
                f"FROM oe_norm_res WHERE {where} "
                "ORDER BY group_id, kod LIMIT :lim"
            ),
            params,
        )
    ).all()
    return [
        {
            "kod": r[0],
            "group_id": r[1],
            "kind": _RES_KIND.get(r[1], "друго"),
            "name": r[2],
            "unit": r[3],
            "price": float(r[4]) if r[4] is not None else None,
            "price_currency": r[5],
        }
        for r in rows
    ]


async def norm_detail(
    session: AsyncSession, jifwr: str
) -> dict[str, Any] | None:
    t = (
        await session.execute(
            text(
                "SELECT jifwr, book_id, group_id, name, unit, origin, "
                "edited FROM oe_norm_task WHERE jifwr=:j"
            ),
            {"j": jifwr},
        )
    ).mappings().first()
    if t is None:
        return None
    rows = (
        await session.execute(
            text(
                "SELECT r.kod, r.group_id, r.ordinal, r.qty, r.koef, "
                "s.name AS res_name, s.unit AS res_unit, "
                "s.price AS res_price, s.price_currency AS res_cur, "
                "s.origin AS res_origin, s.edited AS res_edited "
                "FROM oe_norm_resrec r "
                "LEFT JOIN oe_norm_res s ON s.kod=r.kod "
                " AND s.group_id=r.group_id "
                "WHERE r.jifwr=:j ORDER BY r.ordinal"
            ),
            {"j": jifwr},
        )
    ).mappings().all()
    return {
        **dict(t),
        "resources": [
            {
                "kod": r["kod"],
                "group_id": r["group_id"],
                "kind": _RES_KIND.get(r["group_id"], "друго"),
                "ordinal": r["ordinal"],
                "qty": float(r["qty"]) if r["qty"] is not None else 0,
                "koef": float(r["koef"]) if r["koef"] is not None else 1,
                "res_name": r["res_name"],
                "res_unit": r["res_unit"],
                "res_price": (
                    float(r["res_price"])
                    if r["res_price"] is not None
                    else None
                ),
                "res_price_currency": r["res_cur"],
                "res_origin": r["res_origin"],
                "res_edited": bool(r["res_edited"])
                if r["res_edited"] is not None
                else None,
            }
            for r in rows
        ],
    }


async def _store_recipe(
    session: AsyncSession, jifwr: str, resources: list[dict[str, Any]]
) -> None:
    """Replace a norm's recipe rows. ``resources`` entries are either
    {kod, group_id} picks from oe_norm_res or {custom:{name,unit,group}}
    rows that mint origin='operator' resources (kod auto-allocated
    оперNNN inside the bucket)."""
    await session.execute(
        text("DELETE FROM oe_norm_resrec WHERE jifwr=:j"), {"j": jifwr}
    )
    valid_groups = {
        row[0]
        for row in (
            await session.execute(
                text("SELECT group_id FROM oe_norm_resgroup")
            )
        ).all()
    }
    minted: list[dict[str, Any]] = []
    for i, r in enumerate(resources, start=1):
        custom = r.get("custom")
        if custom:
            g = int(custom.get("group_id", 1))
            if g not in valid_groups:
                raise LookupError(f"ресурсна група {g} не съществува")
            kod = await _alloc_res_kod(session, g)
            name = (custom.get("name") or "").strip()
            unit = (custom.get("unit") or "").strip()
            await session.execute(
                text(
                    "INSERT INTO oe_norm_res (id, kod, group_id, name, "
                    "unit, origin) VALUES (:id, :kod, :g, :name, :unit, "
                    "'operator') ON CONFLICT DO NOTHING"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "kod": kod,
                    "g": g,
                    "name": name,
                    "unit": unit,
                },
            )
            minted.append({"kod": kod, "group_id": g, "name": name,
                           "unit": unit})
        else:
            kod, g = str(r["kod"]), int(r["group_id"])
            exists = (
                await session.execute(
                    text(
                        "SELECT 1 FROM oe_norm_res WHERE kod=:k "
                        "AND group_id=:g"
                    ),
                    {"k": kod, "g": g},
                )
            ).scalar()
            if not exists:
                raise LookupError(f"ресурс {kod}/{g} не съществува")
        await session.execute(
            text(
                "INSERT INTO oe_norm_resrec (id, jifwr, group_id, kod, "
                "ordinal, qty, koef) VALUES (:id,:j,:g,:k,:o,:q,:kf)"
            ),
            {
                "id": _uid("resrec", f"{jifwr}:op:{i}"),
                "j": jifwr,
                "g": g,
                "k": kod,
                "o": i,
                "q": Decimal(str(r.get("qty") or 0)),
                "kf": Decimal(str(r.get("koef") or 1)),
            },
        )
    if minted:
        # A minted card with no res->corpus map row explodes 100%
        # unpriced - map it now (resolved/ambiguous/shortlist), same
        # scorer scripts/map_norm_resources.py runs over the whole table.
        from app.modules.norm_expansion import res_map

        await res_map.map_resources(session, minted)


async def _alloc_res_kod(session: AsyncSession, group_id: int) -> str:
    k = (
        await session.execute(
            text(
                "SELECT kod FROM oe_norm_res WHERE group_id=:g "
                "AND kod ~ '^опер[0-9]+$' "
                "ORDER BY length(kod) DESC, kod DESC LIMIT 1"
            ),
            {"g": group_id},
        )
    ).scalar()
    n = int(k[4:]) + 1 if k else 1
    return f"опер{n:03d}"


@_armed_norm_write
async def create_norm(
    session: AsyncSession,
    *,
    book_id: int,
    name: str,
    unit: str,
    resources: list[dict[str, Any]],
    origin: str = "operator",
) -> dict[str, Any]:
    jifwr = await alloc_jifwr(session, book_id)
    name_norm = _fold_corrupt_chars(normalize_text(name))
    await session.execute(
        text(
            "INSERT INTO oe_norm_task (id, jifwr, book_id, group_id, "
            "name, unit, name_norm, origin, edited) "
            "VALUES (:id,:j,:b,0,:n,:u,:nn,:origin,false)"
        ),
        {
            "id": _uid("task", jifwr),
            "j": jifwr,
            "b": book_id,
            "n": name.strip(),
            "u": unit.strip(),
            "nn": name_norm,
            "origin": origin,
        },
    )
    await _store_recipe(session, jifwr, resources)
    await _write_grams(session, jifwr, name_norm)
    return await norm_detail(session, jifwr)


@_armed_norm_write
async def update_norm(
    session: AsyncSession,
    jifwr: str,
    *,
    name: str | None = None,
    unit: str | None = None,
    resources: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    t = await norm_detail(session, jifwr)
    if t is None:
        raise LookupError(f"шифър {jifwr} не съществува")
    if name is not None or unit is not None:
        new_name = (name if name is not None else t["name"]).strip()
        new_unit = (unit if unit is not None else t["unit"]).strip()
        nn = _fold_corrupt_chars(normalize_text(new_name))
        # A library row keeps its provenance but is marked edited so the
        # importer treats the operator version as authoritative.
        await session.execute(
            text(
                "UPDATE oe_norm_task SET name=:n, unit=:u, name_norm=:nn,"
                " edited=true, updated_at=now() WHERE jifwr=:j"
            ),
            {"n": new_name, "u": new_unit, "nn": nn, "j": jifwr},
        )
        await _write_grams(session, jifwr, nn)
    if resources is not None:
        await _store_recipe(session, jifwr, resources)
        await session.execute(
            text("UPDATE oe_norm_task SET edited=true, updated_at=now() "
                 "WHERE jifwr=:j AND origin='library'"),
            {"j": jifwr},
        )
    return await norm_detail(session, jifwr)


async def update_resource(
    session: AsyncSession,
    kod: str,
    group_id: int,
    *,
    name: str | None = None,
    unit: str | None = None,
    price: Decimal | None = None,
    price_currency: str | None = None,
    clear_price: bool = False,
) -> dict[str, Any]:
    """Edit a resource card in place - the shared catalog row every
    recipe joins on, so the change lands system-wide on the spot.
    Library rows keep their provenance and get marked ``edited`` (the
    importer preserves the operator version); operator rows just update.
    ``clear_price`` removes the stored price back to NULL."""
    row = (
        await session.execute(
            text(
                "SELECT kod, group_id, name, unit, price, price_currency, "
                "origin FROM oe_norm_res WHERE kod=:k AND group_id=:g"
            ),
            {"k": kod, "g": group_id},
        )
    ).mappings().first()
    if row is None:
        raise LookupError(f"ресурс {kod}/{group_id} не съществува")
    sets, params = ["edited=true", "updated_at=now()"], {"k": kod, "g": group_id}
    if name is not None:
        sets.append("name=:name")
        params["name"] = name.strip()
    if unit is not None:
        sets.append("unit=:unit")
        params["unit"] = unit.strip()
    if clear_price:
        sets.append("price=NULL")
        sets.append("price_currency=NULL")
    elif price is not None:
        sets.append("price=:price")
        sets.append("price_currency=:cur")
        params["price"] = price
        params["cur"] = (price_currency or "EUR").strip()
    if len(sets) == 2:
        return await search_resource_detail(session, kod, group_id)
    await session.execute(
        text(f"UPDATE oe_norm_res SET {', '.join(sets)} "
             "WHERE kod=:k AND group_id=:g"),
        params,
    )
    return await search_resource_detail(session, kod, group_id)


async def search_resource_detail(
    session: AsyncSession, kod: str, group_id: int
) -> dict[str, Any] | None:
    r = (
        await session.execute(
            text(
                "SELECT kod, group_id, name, unit, price, price_currency, "
                "origin, edited FROM oe_norm_res "
                "WHERE kod=:k AND group_id=:g"
            ),
            {"k": kod, "g": group_id},
        )
    ).mappings().first()
    if r is None:
        return None
    return {
        "kod": r["kod"],
        "group_id": r["group_id"],
        "kind": _RES_KIND.get(r["group_id"], "друго"),
        "name": r["name"],
        "unit": r["unit"],
        "price": float(r["price"]) if r["price"] is not None else None,
        "price_currency": r["price_currency"],
        "origin": r["origin"],
        "edited": r["edited"],
    }


@_armed_norm_write
async def delete_norm(session: AsyncSession, jifwr: str) -> None:
    t = await norm_detail(session, jifwr)
    if t is None:
        raise LookupError(f"шифър {jifwr} не съществува")
    if t["origin"] not in ("operator", "synthesized"):
        raise PermissionError(
            "библиотечна норма — редактирайте я, изтриването чупи "
            "следимостта на източника"
        )
    await session.execute(
        text("DELETE FROM oe_norm_resrec WHERE jifwr=:j"), {"j": jifwr}
    )
    await session.execute(
        text("DELETE FROM oe_norm_task_gram WHERE jifwr=:j"), {"j": jifwr}
    )
    await session.execute(
        text("DELETE FROM oe_norm_task WHERE jifwr=:j"), {"j": jifwr}
    )
