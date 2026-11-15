# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Work categories derived from stored matcher signatures (2026-10-29).

The catalog ``classification.collection`` axis is empty on the harvested
Bulgarian corpus - those rows were never assigned to a CWICR collection.
But every corpus row carries the matcher's ``canonical_work`` signature,
and the signature's ``object`` family (``pipe``, ``cable``, ``earthwork``,
``flooring``...) IS the category a surveyor would file it under.

This module folds the ~160 object families into the trade domains the
matcher already knows (:data:`app.modules.cost_match.domains._DOMAIN_ANCHORS`
- земни, ВиК, ОВиК, електро, зидария, довършителни...) and exposes:

* :func:`list_work_categories` - the domain tree with live corpus counts,
  backing the ``/v1/costs/work-categories/`` endpoint (the ``/costs`` page
  category browser);
* :func:`domain_families` - the family set a domain resolves to, backing
  the ``work_domain`` search filter so a clicked category filters rows;
* :func:`list_popular_items` - the most frequent unique wordings inside a
  domain, ordered by corpus frequency, backing the ``/templates``
  chapter picker ("click СТЕНИ, get the next 20 most-used descriptions").

Everything here is READ-ONLY derivation from stored signatures - the
corpus itself is never touched (write-freeze doctrine), and no category
value is ever invented for a row that lacks one: unclassified rows land in
the honest "Други / некласифицирани" bucket.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.costs.models import CostItem


#: Bulgarian display labels for the trade domains - the names a surveyor
#: writes in a KCC chapter header.
DOMAIN_LABELS_BG: dict[str, str] = {
    "earthworks": "Земни работи",
    "roadworks": "Пътни работи",
    "structural": "Конструктивни работи",
    "masonry": "Зидария и стени",
    "finishes": "Довършителни работи",
    "roofing": "Покривни работи",
    "waterproofing": "Изолации",
    "plumbing": "ВиК",
    "hvac": "ОВиК",
    "electrical": "Електро",
    "elv": "Слаботокови",
    "metalworks": "Метални конструкции",
    "landscaping": "Озеленяване",
    "services": "Услуги и организационни дейности",
    "plant_transport": "Транспорт и механизация",
    "other": "Други / некласифицирани",
}

#: Deterministic display order - the order a KCC walks the site, not an
#: alphabetic one.
DOMAIN_ORDER: tuple[str, ...] = (
    "earthworks", "roadworks", "structural", "masonry", "waterproofing",
    "roofing", "plumbing", "hvac", "electrical", "elv", "metalworks",
    "finishes", "landscaping", "plant_transport", "services", "other",
)


def _family_to_domain() -> dict[str, str]:
    """Resolve every known family id through ``domain_of``.

    Family ids are the concept names the signer emits; ``domain_of`` reads
    exactly that vocabulary (its anchors are concept names + BG stems), so
    it is the honest resolver - whatever it cannot classify lands in
    ``other``, the same "unclassified is a real answer" doctrine the
    domain gate itself follows.
    """
    import json
    from pathlib import Path

    from app.modules.cost_match.domains import domain_of

    defs_path = (
        Path(__file__).resolve().parents[1]
        / "cost_match"
        / "work_definitions_bg.json"
    )
    try:
        families = json.loads(defs_path.read_text(encoding="utf-8"))["families"]
        ids = [f["id"] for f in families if isinstance(f, dict) and f.get("id")]
    except Exception:
        ids = []
    out: dict[str, str] = {}
    for fid in ids:
        out[fid] = domain_of(fid) or "other"
    return out


_FAMILY_DOMAIN = _family_to_domain()


def domain_of_family(family: str | None) -> str:
    """The trade domain a signature object family belongs to."""
    if not family:
        return "other"
    known = _FAMILY_DOMAIN.get(family)
    if known is not None:
        return known
    # A family id newer than the dictionary: still resolve live so a
    # dictionary bump does not strand the categories behind it.
    from app.modules.cost_match.domains import domain_of

    return domain_of(family) or "other"


def domain_families(domain: str) -> frozenset[str]:
    """Every family id resolving to ``domain`` (``other`` is empty: the
    unclassified bucket is queried as ``object IS NULL`` + unmapped ids)."""
    return frozenset(fid for fid, dom in _FAMILY_DOMAIN.items() if dom == domain)


def named_families() -> frozenset[str]:
    """Every family id resolving to a NAMED domain — the complement of
    ``other``. Raw-SQL callers (price-radar) need the set as a parameter;
    ``other`` = object IS NULL or object not in this set."""
    return frozenset(fid for fid, dom in _FAMILY_DOMAIN.items() if dom != "other")


def _object_expr() -> Any:
    """SQL expression for the stored signature's object family id."""
    return CostItem.metadata_["canonical_work"]["work"]["object"].as_string()


def domain_filter_expr(domain: str) -> Any:
    """SQL condition restricting rows to a work domain.

    ``other`` matches rows whose signature carries no object or an object
    no domain anchors claim - the honest remainder bucket.
    """
    obj = _object_expr()
    if domain == "other":
        # Anything that does not resolve to a named domain - unsigned
        # rows, unmapped family ids, and families ``domain_of`` leaves
        # unclassified - is the honest remainder bucket.
        named = frozenset(
            fid for fid, dom in _FAMILY_DOMAIN.items() if dom != "other"
        )
        return (obj.is_(None)) | (~obj.in_(named))
    fams = domain_families(domain)
    if not fams:
        return obj.in_(fams)
    return obj.in_(fams)


async def list_work_categories(
    session: AsyncSession,
    *,
    region: str | None = None,
) -> list[dict[str, Any]]:
    """Live domain tree with corpus counts for the ``/costs`` browser."""
    from app.modules.costs.repository import region_scope_clause

    obj = _object_expr()
    stmt = (
        select(obj.label("family"), func.count().label("n"))
        .where(CostItem.is_active.is_(True))
        .group_by(obj)
        .order_by(func.count().desc())
    )
    if region:
        stmt = stmt.where(region_scope_clause(region))
    rows = (await session.execute(stmt)).all()

    domains: dict[str, dict[str, Any]] = {}
    for family, n in rows:
        dom = domain_of_family(family)
        bucket = domains.setdefault(dom, {"id": dom, "label": DOMAIN_LABELS_BG[dom], "count": 0, "families": []})
        bucket["count"] += int(n)
        if family:
            bucket["families"].append({"id": family, "count": int(n)})

    out = [domains[d] for d in DOMAIN_ORDER if d in domains]
    return out


async def list_popular_items(
    session: AsyncSession,
    *,
    domain: str,
    offset: int = 0,
    limit: int = 20,
    region: str | None = None,
) -> dict[str, Any]:
    """The most frequent unique wordings inside a work domain.

    "Most popular" per the operator means *most frequent wording*: group
    the corpus rows by their folded description + unit, order by row count
    descending, dedupe so each wording appears once, and attach the modal
    (most frequent) rate of that wording as price evidence - observed
    corpus data only, nothing invented.

    ``offset`` advances the window so a second click on the same chapter
    returns the NEXT ``limit`` wordings rather than repeating the first.
    """
    from app.modules.costs.repository import region_scope_clause

    folded = func.lower(func.trim(CostItem.description))
    domain_cond = domain_filter_expr(domain)
    where = [CostItem.is_active.is_(True), domain_cond]
    if region:
        where.append(region_scope_clause(region))

    # Rank wordings inside the domain by frequency; dedupe at (desc, unit)
    # so the same line in a different unit stands as its own wording.
    freq = (
        select(
            folded.label("fdesc"),
            CostItem.unit.label("unit"),
            func.count().label("n"),
        )
        .where(*where)
        .where(CostItem.description.isnot(None))
        .group_by(folded, CostItem.unit)
    ).subquery()

    total = await session.scalar(select(func.count()).select_from(freq))
    page_rows = (
        await session.execute(
            select(freq.c.fdesc, freq.c.unit, freq.c.n)
            .order_by(freq.c.n.desc(), freq.c.fdesc.asc())
            .offset(offset)
            .limit(limit)
        )
    ).all()

    items: list[dict[str, Any]] = []
    for fdesc, unit, n in page_rows:
        # Modal rate inside the wording - the price most often observed
        # for this exact wording+unit, real corpus evidence.
        rate_rows = (
            await session.execute(
                select(CostItem.rate, func.count().label("n"))
                .where(
                    CostItem.is_active.is_(True),
                    domain_cond,
                    func.lower(func.trim(CostItem.description)) == fdesc,
                    CostItem.unit == unit,
                )
                .group_by(CostItem.rate)
                .order_by(func.count().desc(), CostItem.rate.asc())
                .limit(1)
            )
        ).first()
        # A real source row to point at (first active row for the wording).
        sample = (
            await session.execute(
                select(CostItem.code, CostItem.description, CostItem.source)
                .where(
                    CostItem.is_active.is_(True),
                    domain_cond,
                    func.lower(func.trim(CostItem.description)) == fdesc,
                    CostItem.unit == unit,
                )
                .order_by(CostItem.code.asc())
                .limit(1)
            )
        ).first()
        items.append(
            {
                "description": (sample.description if sample else fdesc),
                "unit": unit,
                "frequency": int(n),
                "rate": (rate_rows[0] if rate_rows else None),
                "currency": "EUR",
                "code": (sample.code if sample else None),
                "source": (sample.source if sample else None),
            }
        )

    return {
        "domain": domain,
        "label": DOMAIN_LABELS_BG.get(domain, domain),
        "total_unique": int(total or 0),
        "offset": offset,
        "limit": limit,
        "items": items,
    }


def search_domain_clause(domain: str | None) -> Any | None:
    """Search filter: rows belonging to a work domain, or None."""
    if not domain:
        return None
    return domain_filter_expr(domain)
