"""The duplicate-content check uses a stamp-validated cached index and still finds every duplicate.

Perf 2026-11-23: ``_find_content_duplicate`` re-read and re-fingerprinted the whole bill on every
position write (quadratic over an Авто-нормирай batch). It now caches the bill's fingerprint index
per process and revalidates it with a DB-side content stamp on every call. These tests pin that
the warnings are exactly the full scan's: an unchanged-content write still flags a genuine twin
(the 429-warning case from the scratch A/B), and a content change elsewhere is seen at once.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio

import app.modules.boq.service as S
from app.modules.boq.schemas import PositionUpdate
from app.modules.boq.service import _DUPLICATE_WARNING_PREFIX, BOQService
from tests._pg import transactional_session

OWNER_ID = uuid.uuid4()


@pytest_asyncio.fixture
async def session():
    async with transactional_session() as s:
        from app.modules.users.models import User

        s.add(User(id=OWNER_ID, email=f"dc-{uuid.uuid4().hex[:6]}@test.io", hashed_password="x", full_name="D"))
        await s.flush()
        await s.commit()
        S._DUP_INDEX_CACHE.clear()
        yield s


async def _bill(session, rows: list[dict[str, Any]]):
    from app.modules.boq.models import BOQ, Position
    from app.modules.projects.models import Project

    project_id = uuid.uuid4()
    session.add(Project(id=project_id, name="P", owner_id=OWNER_ID, currency="EUR"))
    await session.flush()
    boq = BOQ(id=uuid.uuid4(), project_id=project_id, name="B")
    session.add(boq)
    await session.flush()
    out = []
    for i, r in enumerate(rows):
        pos = Position(
            id=uuid.uuid4(), boq_id=boq.id, ordinal=f"{(i + 1) * 10:04d}", description=r["d"], unit="m3",
            quantity=r["q"], unit_rate=r["r"], total=str(Decimal(r["q"]) * Decimal(r["r"])),
            source="manual", metadata_={}, sort_order=(i + 1) * 10,
        )
        session.add(pos)
        out.append(pos)
    await session.commit()
    return BOQService(session), boq, out


def _flagged(md: dict[str, Any] | None) -> bool:
    return any(str(w).startswith(_DUPLICATE_WARNING_PREFIX) for w in (md or {}).get("boq_quality_warnings") or [])


@pytest.mark.asyncio
async def test_unchanged_content_write_still_flags_a_genuine_twin(session) -> None:
    service, boq, (a, b) = await _bill(session, [
        {"d": "Изкоп  ръчен", "q": "10", "r": "5"},
        {"d": "изкоп ръчен", "q": "10.0000", "r": "5"},  # same after case/space/4dp folding
    ])
    updated = await service.update_position(b.id, PositionUpdate(unit_rate=5, metadata={"norm_jifwr": "123456"}), actor_id=OWNER_ID)
    assert _flagged(updated.metadata_), "an unchanged-content write lost the duplicate warning"
    assert "'0010'" in str(updated.metadata_["boq_quality_warnings"])


@pytest.mark.asyncio
async def test_cache_sees_a_content_change_elsewhere(session) -> None:
    service, boq, (a, b, c) = await _bill(session, [
        {"d": "Бетон", "q": "1", "r": "100"},
        {"d": "Кофраж", "q": "1", "r": "20"},
        {"d": "Арматура", "q": "1", "r": "3"},
    ])
    first = await service.update_position(c.id, PositionUpdate(unit_rate=3), actor_id=OWNER_ID)
    assert not _flagged(first.metadata_)
    assert boq.id in S._DUP_INDEX_CACHE, "the index was not cached"
    # Another line becomes an exact twin of c: the stamp changes, the cache must not be trusted.
    await service.update_position(b.id, PositionUpdate(description="Арматура", unit_rate=3), actor_id=OWNER_ID)
    again = await service.update_position(c.id, PositionUpdate(unit_rate=3), actor_id=OWNER_ID)
    assert _flagged(again.metadata_), "a stale cached index hid a new duplicate"


@pytest.mark.asyncio
async def test_cached_answer_equals_the_full_scan(session) -> None:
    rows = [{"d": f"Ред {i % 7}", "q": str(i % 3), "r": "1"} for i in range(40)]
    service, boq, positions = await _bill(session, rows)
    keys = await service.position_repo.list_content_keys_for_boq(boq.id)
    for p in keys:
        cached = await service._find_content_duplicate(
            boq.id, description=p.description, unit=p.unit, quantity=p.quantity, unit_rate=p.unit_rate, exclude_id=p.id
        )
        target = S._content_fingerprint(p.description, p.unit, p.quantity, p.unit_rate)
        scan = next(
            (q.ordinal for q in keys if q.id != p.id
             and S._content_fingerprint(q.description, q.unit, q.quantity, q.unit_rate) == target),
            None,
        )
        assert cached == scan, (p.ordinal, cached, scan)
