"""Regression tests for Slice 1: create_run session hygiene & lazy bill_queue."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.modules.cost_match.schemas import MatchLineInput, MatchRunCreate
from app.modules.cost_match.service import CostMatchService


def test_create_run_v2_resolves_catalog_and_currency_once_without_concurrent_db_calls():
    async def _run() -> None:
        calls = {"allowed": 0, "currency_sql": 0, "session_get": 0, "concurrent_db": 0}
        in_flight_pool = 0

        session = MagicMock()
        session.add = MagicMock()
        session.flush = AsyncMock()

        async def fake_execute(stmt, *args, **kwargs):
            nonlocal in_flight_pool
            if in_flight_pool > 0:
                calls["concurrent_db"] += 1
            sql = str(stmt)
            res = MagicMock()
            if "oe_projects_project" in sql or "currency" in sql:
                calls["currency_sql"] += 1
                res.scalar_one_or_none.return_value = "EUR"
            else:
                res.scalar_one_or_none.return_value = None
            res.all.return_value = []
            res.scalars.return_value.all.return_value = []
            res.first.return_value = None
            return res

        session.execute = AsyncMock(side_effect=fake_execute)

        async def fake_get(*args, **kwargs):
            calls["session_get"] += 1
            return None

        session.get = AsyncMock(side_effect=fake_get)

        svc = CostMatchService(session)
        lines = [
            MatchLineInput(
                description=f"Полагане на тръба ф{50 + i} мм",
                unit="m",
                quantity=Decimal("10"),
            )
            for i in range(100)
        ]
        data = MatchRunCreate(
            project_id=uuid.uuid4(), name="hygiene", cost_source="BG", lines=lines
        )

        prec_idx = {
            svc._precedent_sig_key(f"Полагане на тръба ф{50 + i} мм", "m"): [
                {
                    "rate": Decimal("10"),
                    "currency": "EUR",
                    "basis": "manual",
                    "position_id": uuid.uuid4(),
                    "boq_id": uuid.uuid4(),
                    "description": f"Полагане на тръба ф{50 + i} мм",
                    "unit": "m",
                }
            ]
            for i in range(100)
        }
        svc._precedent_indices[None] = prec_idx
        svc._precedent_index = prec_idx

        async def fake_allowed(sess):
            calls["allowed"] += 1
            return frozenset({"cat-1"})

        seen = {"n": 0}

        async def fake_propose(desc, unit, pin, allowed):
            nonlocal in_flight_pool
            assert allowed == frozenset({"cat-1"})
            in_flight_pool += 1
            try:
                await asyncio.sleep(0)
                seen["n"] += 1
                if seen["n"] <= 30:
                    return {
                        "tier": "unmatched",
                        "confidence": Decimal("0"),
                        "tie": False,
                        "hint_code": "no_match",
                        "reason_codes": [],
                        "factors": {},
                        "alternatives": [],
                        "suggested_cost_item_id": None,
                        "suggested_code": "",
                        "suggested_description": "",
                        "suggested_unit": "",
                        "suggested_rate": None,
                        "suggested_currency": "",
                    }
                return {
                    "tier": "exact",
                    "confidence": Decimal("0.95"),
                    "tie": False,
                    "hint_code": "exact",
                    "reason_codes": [],
                    "factors": {},
                    "alternatives": [],
                    "suggested_cost_item_id": uuid.uuid4(),
                    "suggested_code": "C1",
                    "suggested_description": desc,
                    "suggested_unit": "m",
                    "suggested_rate": Decimal("12.00"),
                    "suggested_currency": "EUR",
                }
            finally:
                in_flight_pool -= 1

        with (
            patch.dict("os.environ", {"OE_MATCHER_V2": "1"}),
            patch("app.modules.accounts.pricing.allowed_catalog_keys", side_effect=fake_allowed),
            patch("app.modules.cost_match.v2_pool.propose_pooled", side_effect=fake_propose),
        ):
            run = await svc.create_run(data, created_by=uuid.uuid4())

        assert calls["allowed"] == 1
        assert calls["currency_sql"] == 1
        assert calls["session_get"] == 0
        assert calls["concurrent_db"] == 0
        assert len(run._in_memory_results) == 100
        assert sum(1 for r in run._in_memory_results if r.suggested_rate == Decimal("10")) == 30

    asyncio.run(_run())


def test_bill_queue_skips_duplicate_groups_when_empty_and_hydrates_page_only():
    async def _run() -> None:
        svc = CostMatchService(MagicMock())
        boq_id = uuid.uuid4()
        boq = SimpleNamespace(name="Test BOQ")

        # Case 1: all priced -> duplicate_groups must not run
        priced_pos = {
            uuid.uuid4(): SimpleNamespace(
                reference_code="1",
                description="Line 1",
                unit="m",
                quantity="5",
                unit_rate="12.00",
                price_basis="manual",
            )
        }
        svc._bill_runs = AsyncMock(return_value=[])
        svc._bill_positions = AsyncMock(return_value=(boq, priced_pos, {}))
        svc.duplicate_groups = AsyncMock(return_value=[])
        resp_empty = await svc.bill_queue(boq_id, locale="bg", offset=0, limit=50)
        assert resp_empty.total == 0
        assert resp_empty.items == []
        svc.duplicate_groups.assert_not_awaited()

        # Case 2: 10 unpriced -> page offset=2, limit=3 calls result_response only 3 times
        unpriced = {}
        covered = {}
        run = SimpleNamespace(id=uuid.uuid4(), cost_source="BG", created_at=0)
        for i in range(10):
            pid = uuid.uuid4()
            unpriced[pid] = SimpleNamespace(
                reference_code=str(i),
                description=f"Line {i}",
                unit="m",
                quantity="1",
                unit_rate="0",
                price_basis=None,
            )
            res = SimpleNamespace(
                tier="needs_review",
                decision_state="pending",
                factors={},
                confidence=Decimal("0.6"),
                suggested_cost_item_id=None,
                suggested_rate=Decimal("1.0"),
            )
            covered[pid] = [(run, res)]

        svc._bill_positions = AsyncMock(return_value=(boq, unpriced, covered))
        svc.duplicate_groups = AsyncMock(return_value=[])
        rr_calls = 0

        def fake_result_response(pick, *, locale):
            nonlocal rr_calls
            rr_calls += 1
            return None

        svc.result_response = fake_result_response
        resp_page = await svc.bill_queue(boq_id, locale="bg", offset=2, limit=3)
        assert resp_page.total == 10
        assert len(resp_page.items) == 3
        assert rr_calls == 3
        svc.duplicate_groups.assert_awaited_once()

    asyncio.run(_run())


def test_create_run_v2_fires_on_line_done_after_operator_precedent_rescue():
    async def _run() -> None:
        session = MagicMock()
        session.add = MagicMock()
        session.flush = AsyncMock()

        async def fake_execute(stmt, *args, **kwargs):
            res = MagicMock()
            sql = str(stmt)
            res.scalar_one_or_none.return_value = "EUR" if "currency" in sql else None
            res.all.return_value = []
            res.scalars.return_value.all.return_value = []
            res.first.return_value = None
            return res

        session.execute = AsyncMock(side_effect=fake_execute)
        svc = CostMatchService(session)

        desc_unmatched = "Полагане на специална тръба ф999 мм"
        desc_exact = "Полагане на бетон C25/30"
        data = MatchRunCreate(
            project_id=uuid.uuid4(),
            name="on_line_done_order",
            cost_source="BG",
            lines=[
                MatchLineInput(description=desc_unmatched, unit="m", quantity=Decimal("2")),
                MatchLineInput(description=desc_exact, unit="m3", quantity=Decimal("3")),
            ],
        )

        prec_idx = {
            svc._precedent_sig_key(desc_unmatched, "m"): [
                {
                    "rate": Decimal("42.50"),
                    "currency": "EUR",
                    "basis": "manual",
                    "position_id": uuid.uuid4(),
                    "boq_id": uuid.uuid4(),
                    "description": desc_unmatched,
                    "unit": "m",
                }
            ]
        }
        svc._precedent_indices[None] = prec_idx
        svc._precedent_index = prec_idx

        async def fake_allowed(_sess):
            return frozenset({"cat-1"})

        async def fake_propose(desc, unit, pin, allowed):
            if desc == desc_unmatched:
                return {
                    "tier": "unmatched",
                    "confidence": Decimal("0"),
                    "tie": False,
                    "hint_code": "no_match",
                    "reason_codes": [],
                    "factors": {},
                    "alternatives": [],
                    "suggested_cost_item_id": None,
                    "suggested_code": "",
                    "suggested_description": "",
                    "suggested_unit": "",
                    "suggested_rate": None,
                    "suggested_currency": "",
                }
            return {
                "tier": "exact",
                "confidence": Decimal("0.97"),
                "tie": False,
                "hint_code": "exact",
                "reason_codes": [],
                "factors": {},
                "alternatives": [],
                "suggested_cost_item_id": uuid.uuid4(),
                "suggested_code": "C25",
                "suggested_description": desc,
                "suggested_unit": "m3",
                "suggested_rate": Decimal("99.00"),
                "suggested_currency": "EUR",
            }

        events: list[tuple[int, str, Decimal | None]] = []

        with (
            patch.dict("os.environ", {"OE_MATCHER_V2": "1"}),
            patch("app.modules.accounts.pricing.allowed_catalog_keys", side_effect=fake_allowed),
            patch("app.modules.cost_match.v2_pool.propose_pooled", side_effect=fake_propose),
        ):
            await svc.create_run(
                data,
                created_by=uuid.uuid4(),
                on_line_done=lambda n, scored: events.append(
                    (n, scored.get("tier"), scored.get("suggested_rate"))
                ),
            )

        line1_events = [ev for ev in events if ev[0] == 1]
        line2_events = [ev for ev in events if ev[0] == 2]
        assert line1_events, "Expected on_line_done callback for line 1"
        assert line2_events, "Expected on_line_done callback for line 2"
        # Line 1 must NEVER fire with premature unmatched/None before precedent rescue.
        assert all(rate == Decimal("42.50") and tier != "unmatched" for _, tier, rate in line1_events)
        assert all(rate == Decimal("99.00") and tier == "exact" for _, tier, rate in line2_events)

    asyncio.run(_run())
