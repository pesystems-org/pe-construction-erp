# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""kcc_import — admission pipeline from :mod:`kcc_universal` parses into
catalog-scoped evidence rows.

Corpus law preserved end-to-end:

  * everything extracted lands in a catalog (per tender id) as
    ``is_active=False`` evidence — the row exists, is provenance-stamped,
    and NEVER votes in the corpus signature index or the median;
  * duplicates inside one file/catalog reuse deterministic codes
    ``kcc:{tender}:{sha8}:{sheet}:{pos}`` — a re-run is an ON CONFLICT
    no-op, not a second copy;
  * the same tender file seen under two catalogs yields different codes
    only if the file bytes differ (evidence stays per-tender either way);
  * promotion into the live corpus is a separate, explicit action that
    emits a ``costdb_seed_*.json`` file — seeds remain the only lawful
    path INTO active corpus rows, exactly as the operator decree states.

Nothing here fabricates: blank-offer/template rows (no positive
submitted price) are rejected at the gate — only real priced
observations ever become evidence. The declared currency is recorded
as-declared, and every row carries the file/sheet/row provenance
triplet.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.modules.cost_match.retrieval_bg import signature_for_text
from app.modules.costs.corpus_gate import corpus_write_armed
from app.modules.costs.kcc_universal import ParsedFile, ParsedItem
from app.modules.costs.models import CostCatalog, CostItem

SOURCE_TAG = "kcc_import"
MAX_CODE = 100

# Tender measure numbering ("есм в1:", "есм-01", "2.0 есм-01") is the
# bill's own line numbering, not work text. Stripped only from derived
# projections (fold/search); the stored description keeps it verbatim.
_MEASURE_REF_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)*\s+)?(?:есм|см)\.?\s*[-–]?\s*[вv]?\s*\d+(?:\.\d+)?\s*[-–:.]?\s+",
    re.IGNORECASE,
)


def _strip_measure_ref(text: str) -> str:
    return _MEASURE_REF_RE.sub("", text, count=1)


@dataclass
class ImportSummary:
    catalog_id: str | None = None
    catalog_name: str | None = None
    tender_id: str | None = None
    file: str = ""
    rows_seen: int = 0
    inserted: int = 0
    skipped_dupes: int = 0
    skipped_blank: int = 0
    priced: int = 0
    currency: str | None = None
    analyses: int = 0
    resources: int = 0
    errors: list[str] = field(default_factory=list)


def _file_sha8(path: Path, content: bytes | None) -> str:
    if content is None:
        try:
            content = path.read_bytes()
        except OSError:
            content = str(path).encode()
    return hashlib.sha256(content).hexdigest()[:8]


def _item_code(tender: str, sha8: str, sheet_idx: int, it: ParsedItem) -> str:
    base = f"kcc:{tender}:{sha8}:{sheet_idx}:{it.row}"
    return base[:MAX_CODE]


def _rate_str(v: Decimal | None) -> str:
    if v is None:
        return ""
    s = format(v.normalize(), "f")
    return s[:50]


# The one shared evidence catalog: every KCC import lands here (statute:
# ONE catalogue per import stream). Tender / chapter / file provenance
# lives on each row's metadata, not in catalog identity.
SHARED_CATALOG_NAME = "KCC corpus"


async def get_or_create_catalog(
    session: Any,
    name: str,
    currency: str,
    created_by: Any = None,
    description: str | None = None,
) -> CostCatalog:
    """Same name+creator reuses the existing catalog."""
    res = await session.execute(
        select(CostCatalog).where(
            CostCatalog.name == name,
            CostCatalog.created_by.is_(created_by) if created_by is None else CostCatalog.created_by == created_by,
        )
    )
    cat = res.scalars().first()
    if cat is not None:
        return cat
    cat = CostCatalog(
        name=name[:255],
        description=(description or "")[:2000] or None,
        currency=(currency or "EUR")[:3].upper(),
        source="import",
        created_by=created_by,
    )
    session.add(cat)
    await session.flush()
    return cat


async def get_or_create_shared_catalog(
    session: Any,
    currency: str = "EUR",
    description: str | None = None,
) -> CostCatalog:
    """The single shared evidence catalog — owner-agnostic lookup so every
    import (any user, CLI, mass-run) lands in the same catalog. The catalog
    itself is created with ``created_by=None`` (system-owned shared
    resource)."""
    res = await session.execute(
        select(CostCatalog).where(CostCatalog.name == SHARED_CATALOG_NAME)
    )
    cat = res.scalars().first()
    if cat is not None:
        return cat
    return await get_or_create_catalog(
        session, SHARED_CATALOG_NAME, currency, None,
        description=description or "shared KCC evidence corpus",
    )


_BGN_PER_EUR = Decimal("1.95583")
_BGN_MARKUP = Decimal("1.3")


def _eur_rate(price: Decimal | None, declared_ccy: str | None) -> tuple[str, bool]:
    """Operator BGN→EUR law: ``EUR = BGN / 1.95583 * 1.3``.

    Evidence rows must compare across rival bids in one currency - the
    corpus is 100% EUR, so a BGN-declared rate is normalised at the feed.
    The declared figure stays in metadata (``rate_declared_bgn``);
    provenance is kept, never overwritten.
    """
    if price is None:
        return "", False
    if (declared_ccy or "").upper() == "BGN":
        return _rate_str(price / _BGN_PER_EUR * _BGN_MARKUP), True
    return _rate_str(price), False


def item_row(
    it: ParsedItem,
    *,
    code: str,
    catalog: CostCatalog,
    pf: ParsedFile,
    sheet_name: str,
    sheet_idx: int,
    region: str | None = None,
    price_as_of: Any = None,
) -> dict[str, Any]:
    """Build the CostItem insert mapping for one parsed row.

    ``is_active=False`` is the corpus-law barrier: the row is catalog
    evidence, visible to price-radar and the catalog UI, invisible to the
    signature index and the median until promoted through a seed."""
    # Measure-numbering prefix ("есм в1:", "есм-01", "2.0 есм-01") is the
    # tender's own position numbering, not work text: it must not enter
    # the search/group projection. The raw description still stores it
    # (provenance), so no information is lost.
    fold = _strip_measure_ref(" ".join(it.desc.split()).lower())[:2000]
    declared = (pf.currency or "")[:10].upper() or None
    rate_str, converted = _eur_rate(it.price, pf.currency)
    desc = it.desc[:2000]
    # Section headings ride as match-time parent context; the signature
    # must be computed over the same description string the row stores or
    # ``sql_current_signature`` will flag it stale at the first refresh.
    parents = [s for s in (it.section or "").split(" / ") if s] or None
    canonical = signature_for_text(desc, parents)
    return {
        "code": code,
        "description": desc,
        "descriptions": {},
        "unit": (it.unit or "-")[:20],
        "rate": rate_str,
        "currency": "EUR" if converted else (declared or (catalog.currency or "EUR")[:10].upper()),
        "source": SOURCE_TAG,
        "classification": {},
        "components": [],
        "tags": [],
        "region": region,
        "mass_per_unit": "",
        "mass_basis": "",
        "catalog_id": catalog.id,
        "is_active": False,
        "price_as_of": price_as_of,
        "metadata_": {
            "tender_id": pf.tender_id,
            "fold": fold,
            "kcc_file": Path(pf.path).name,
            "kcc_sheet": sheet_name,
            "kcc_row": it.row,
            "pos": it.pos,
            "section": it.section,
            "norm_code": it.code,
            "qty": str(it.qty) if it.qty is not None else None,
            "amount": str(it.amount) if it.amount is not None else None,
            "mat_price": str(it.mat_price) if it.mat_price is not None else None,
            "mat_amount": str(it.mat_amount) if it.mat_amount is not None else None,
            "checked": it.checked,
            "currency_declared": pf.currency,
            "rate_declared_bgn": str(it.price) if converted else None,
            "bgn_eur_converted": converted,
            "evidence": "kcc_extract",
            # The work-domain classifier reads canonical_work.work.object —
            # unsigned evidence can never fall into a category.
            "canonical_work": canonical,
            "work_context": parents,
        },
    }


async def insert_items(
    session: Any, rows: list[dict[str, Any]]
) -> tuple[int, int]:
    """Batched ON CONFLICT DO NOTHING insert. Returns (inserted, skipped)."""
    if not rows:
        return 0, 0
    stmt = (
        pg_insert(CostItem)
        .values(rows)
        .on_conflict_do_nothing(
            index_elements=["code"],
            # The arbiter predicate must stay LITERAL: bound as a parameter
            # it verifies only under custom plans and breaks on the generic
            # plan switch (measured: identical insert fails at execution #6
            # with InvalidColumnReferenceError once $1 becomes opaque).
            index_where=text(f"source = '{SOURCE_TAG}'"),
        )
        .returning(CostItem.id)
    )
    res = await session.execute(stmt)
    inserted = len(res.all())
    return inserted, len(rows) - inserted


async def import_parsed_file(
    session: Any,
    pf: ParsedFile,
    *,
    catalog: CostCatalog | None = None,
    catalog_name: str | None = None,
    catalog_currency: str | None = None,
    created_by: Any = None,
    file_bytes: bytes | None = None,
    region: str | None = None,
    price_as_of: Any = None,
) -> ImportSummary:
    """Land one parsed workbook's items into a catalog as evidence rows.

    The catalog is created lazily: item codes are dedupe-checked first and
    ``get_or_create_catalog`` runs only when at least one row is new, so an
    all-duplicate upload — or a file that is not a bill at all (schedules,
    diagrams, evaluation sheets) — can never mint an empty catalog.

    The caller owns the transaction; this function arms corpus_write and
    flushes — it never commits on its own so batch importers control the
    boundary.
    """
    p = Path(pf.path)
    tender = pf.tender_id or "unknown"
    sha8 = _file_sha8(p, file_bytes)
    summ = ImportSummary(tender_id=pf.tender_id, file=p.name, currency=pf.currency)
    planned: list[tuple[str, ParsedItem, str, int]] = []
    for s_idx, sheet in enumerate(pf.sheets):
        for it in sheet.items:
            summ.rows_seen += 1
            # Evidence law: an item without a positive submitted price is
            # a template row, not an observation — it never enters the
            # corpus lane (blank cells and literal zeros alike).
            if it.price is not None and it.price > 0:
                summ.priced += 1
                planned.append((_item_code(tender, sha8, s_idx, it), it, sheet.name, s_idx))
            else:
                summ.skipped_blank += 1
        if sheet.analysis:
            summ.analyses += len(sheet.analysis.blocks)
            summ.resources += len(sheet.analysis.resources)
    if not planned:
        return summ
    async with corpus_write_armed(session):
        res = await session.execute(
            select(CostItem.code).where(
                CostItem.code.in_([c for c, *_ in planned]),
                CostItem.source == SOURCE_TAG,
            )
        )
        new_codes = {c for c, *_ in planned} - set(res.scalars().all())
        if not new_codes:
            summ.skipped_dupes = len(planned)
            return summ
        cat = catalog or (
            await get_or_create_catalog(
                session, catalog_name, catalog_currency or pf.currency or "EUR",
                created_by, description=f"auto-import {p.name}",
            ) if catalog_name
            else await get_or_create_shared_catalog(
                session, catalog_currency or pf.currency or "EUR",
                description=f"shared KCC evidence (auto-import {p.name})",
            )
        )
        summ.catalog_id = str(cat.id)
        summ.catalog_name = cat.name
        rows = [
            item_row(
                it, code=c, catalog=cat, pf=pf,
                sheet_name=sn, sheet_idx=s_idx,
                region=region, price_as_of=price_as_of,
            )
            for c, it, sn, s_idx in planned if c in new_codes
        ]
        for i in range(0, len(rows), 500):
            ins, _ = await insert_items(session, rows[i:i + 500])
            summ.inserted += ins
        summ.skipped_dupes = len(planned) - summ.inserted
    return summ


async def import_file(
    session: Any,
    path: str | Path,
    *,
    catalog_name: str | None = None,
    currency: str | None = None,
    created_by: Any = None,
    region: str | None = None,
    price_as_of: Any = None,
) -> ImportSummary:
    """End-to-end single-file import: parse -> catalog -> insert.

    The catalog is created lazily inside ``import_parsed_file`` — only when
    at least one row is genuinely new — so junk workbooks (schedules,
    diagrams) and all-duplicate uploads never mint an empty catalog.
    """
    from app.modules.costs.kcc_universal import parse_workbook

    p = Path(path)
    pf = parse_workbook(p)
    return await import_parsed_file(
        session, pf,
        catalog_name=catalog_name,  # None -> the one shared evidence catalog
        catalog_currency=currency or pf.currency or "EUR",
        created_by=created_by, file_bytes=None,
        region=region, price_as_of=price_as_of,
    )
