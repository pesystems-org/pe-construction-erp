"""The learned-echo fold contract.

CONF-/OPR- rows key on the position that birthed them; identical wording on
a second position would mint a sibling per position and the catalogue
floods with echoes. ``find_learned_echo`` locates the one active row that
already carries the same evidence so the learn paths fold instead of
stacking. A different rate is a *different claim* - it must never fold,
because the spread between same-wording rows is the disagreement evidence
the review tier reads.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.costs.models import CostItem
from app.modules.costs.repository import find_learned_echo
from tests._pg import transactional_session


def _row(code: str, **kw) -> CostItem:
    base = dict(
        id=uuid.uuid4(),
        code=code,
        description="Доставка и монтаж на врата МДФ 80х200",
        unit="бр.",
        rate="500.0000",
        currency="BGN",
        source="estimate_confirmed",
        classification={},
        components=[],
        tags=[],
        region=None,
        is_active=True,
        metadata_={},
    )
    base.update(kw)
    return CostItem(**base)


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with transactional_session() as s:
        yield s


async def test_same_evidence_folds_into_the_existing_row(session: AsyncSession) -> None:
    row = _row("CONF-aaa")
    session.add(row)
    # ASCII capitals must fold too - the Cyrillic-only translate in SQL
    # used to leave "RJ45" vs "rj45" unmatched.
    latin = _row("CONF-ascii", description="Cable UTP cat.6A RJ45")
    session.add(latin)
    await session.flush()
    twin = await find_learned_echo(
        session,
        source="estimate_confirmed",
        description="  доставка   и монтаж на ВРАТА мдф 80Х200  ",  # case + spacing
        unit="бр.",
        rate=Decimal("500"),
        currency="BGN",
    )
    assert twin is not None and twin.id == row.id
    twin = await find_learned_echo(
        session,
        source="estimate_confirmed",
        description="cable  utp CAT.6A rj45",
        unit="бр.",
        rate=Decimal("500"),
        currency="BGN",
    )
    assert twin is not None and twin.id == latin.id


async def test_a_different_rate_is_a_different_claim(session: AsyncSession) -> None:
    session.add(_row("CONF-bbb", rate="40.9000"))
    await session.flush()
    twin = await find_learned_echo(
        session,
        source="estimate_confirmed",
        description="Доставка и монтаж на врата МДФ 80х200",
        unit="бр.",
        rate=Decimal("500"),
        currency="BGN",
    )
    assert twin is None


async def test_a_deactivated_row_never_folds(session: AsyncSession) -> None:
    session.add(_row("CONF-ccc", is_active=False))
    await session.flush()
    twin = await find_learned_echo(
        session,
        source="estimate_confirmed",
        description="Доставка и монтаж на врата МДФ 80х200",
        unit="бр.",
        rate=Decimal("500"),
        currency="BGN",
    )
    assert twin is None


async def test_source_unit_and_currency_are_part_of_the_evidence(session: AsyncSession) -> None:
    session.add(_row("OPR-ddd", source="operator_pricelist"))
    session.add(_row("CONF-eee", unit="м2"))
    session.add(_row("CONF-fff", currency="EUR"))
    await session.flush()
    # OPR-ddd fails the source, CONF-eee the unit, CONF-fff the currency -
    # none of them is this evidence.
    assert (
        await find_learned_echo(
            session,
            source="estimate_confirmed",
            description="Доставка и монтаж на врата МДФ 80х200",
            unit="бр.",
            rate=Decimal("500"),
            currency="BGN",
        )
        is None
    )


async def test_none_rate_never_matches(session: AsyncSession) -> None:
    session.add(_row("CONF-ggg"))
    await session.flush()
    assert (
        await find_learned_echo(
            session,
            source="estimate_confirmed",
            description="Доставка и монтаж на врата МДФ 80х200",
            unit="бр.",
            rate=None,
            currency="BGN",
        )
        is None
    )
