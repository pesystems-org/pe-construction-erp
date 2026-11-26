# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Confirmed prices stay in the account (operator ruling 2026-11-26).

"Потвърди" confirms a price for the account, never for the shared price base.
The shared corpus (``oe_costs_item.catalog_id IS NULL``) is market truth,
readable by every account and written only through the sanctioned lanes and
a platform admin's explicit promotion. Anything an account confirms, learns
or types lands in that account's own catalog and is read back by that account
alone.

Two halves, both general:

* :func:`account_price_catalog_id` - the account's "Потвърдени цени" catalog
  (get-or-create; one per account; stamped with the account's ``tenant_id``).
  The learn-on-ruling and promotion lanes mint into it unless the caller is a
  platform admin promoting to the shared base.
* :func:`visible_cost_item_predicate` / :func:`allowed_catalog_keys` - the read
  side: SQL candidate queries add ``catalog_id IS NULL OR catalog_id IN (my
  account's catalogs)``; the v2 signature index carries ``catalog_id`` in its
  row meta and filters voters with the same rule before any median is taken.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.accounts.scope import TENANT_COLUMN, current_scope

logger = logging.getLogger(__name__)

ACCOUNT_CATALOG_NAME = "Потвърдени цени"
ACCOUNT_CATALOG_SOURCE = "account_confirmed"


def _catalog_model():
    from app.modules.costs.models import CostCatalog

    return CostCatalog


async def account_catalog_ids(session: AsyncSession, account_id: uuid.UUID) -> list[uuid.UUID]:
    CostCatalog = _catalog_model()
    col = getattr(CostCatalog, TENANT_COLUMN, None)
    if col is None:
        return []
    rows = (await session.execute(select(CostCatalog.id).where(col == account_id))).scalars().all()
    return [uuid.UUID(str(r)) for r in rows]


async def allowed_catalog_keys(session: AsyncSession) -> frozenset[str] | None:
    """Catalog ids the current request may read, as strings; ``None`` = unrestricted.

    Unrestricted for background work (no scope) and for a platform admin. An
    anonymous request gets the empty set: shared rows only.
    """
    scope = current_scope()
    if scope is None or scope.is_platform_admin:
        return None
    if scope.account_id is None:
        return frozenset()
    return frozenset(str(c) for c in await account_catalog_ids(session, scope.account_id))


def visible_cost_item_predicate(cost_item_cls, allowed: frozenset[str] | None):
    """SQL form of the same rule for ``CostItem`` queries; ``None`` -> no clause."""
    if allowed is None:
        return None
    col = cost_item_cls.catalog_id
    if not allowed:
        return col.is_(None)
    return or_(col.is_(None), col.in_([uuid.UUID(a) for a in allowed]))


def visible_cost_item_clause(cost_item_cls):
    """Synchronous form for query builders: the same rule as
    :func:`visible_cost_item_predicate`, with the account's catalogs as a
    correlated subquery instead of a fetched list. ``None`` -> no clause
    (background work, platform admin)."""
    scope = current_scope()
    if scope is None or scope.is_platform_admin:
        return None
    col = cost_item_cls.catalog_id
    if scope.account_id is None:
        return col.is_(None)
    CostCatalog = _catalog_model()
    tenant_col = getattr(CostCatalog, TENANT_COLUMN, None)
    if tenant_col is None:
        return None
    mine = select(CostCatalog.id).where(tenant_col == scope.account_id)
    return or_(col.is_(None), col.in_(mine))


async def account_price_catalog_id(session: AsyncSession, *, currency: str = "EUR") -> uuid.UUID | None:
    """The current account's confirmed-prices catalog, created on first use.

    ``None`` when no account is bound (background work) - callers then write
    where they always did, which the corpus write-gate still governs.
    """
    scope = current_scope()
    if scope is None or scope.account_id is None:
        return None
    CostCatalog = _catalog_model()
    col = getattr(CostCatalog, TENANT_COLUMN, None)
    if col is None:
        return None
    existing = (
        await session.execute(
            select(CostCatalog.id).where(col == scope.account_id, CostCatalog.source == ACCOUNT_CATALOG_SOURCE)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return uuid.UUID(str(existing))
    catalog = CostCatalog(name=ACCOUNT_CATALOG_NAME, currency=currency, source=ACCOUNT_CATALOG_SOURCE)
    setattr(catalog, TENANT_COLUMN, scope.account_id)
    session.add(catalog)
    await session.flush()
    logger.info("account %s: confirmed-prices catalog created %s", scope.account_id, catalog.id)
    return catalog.id
