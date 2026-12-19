"""Regression tests for Slice 5a: sequential project_controls snapshot, EVM memo, and benchmark IDOR."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from app.modules.bi_dashboards import kpis as bi_kpis
from app.modules.project_controls.service import ProjectControlsService


def test_project_controls_snapshot_runs_sequentially_and_memoizes_evm():
    async def _run() -> None:
        in_flight = 0
        max_concurrent = 0
        evm_for_project_calls = 0
        evm_portfolio_calls = 0

        async def fake_for_project(session, project_id):
            nonlocal in_flight, max_concurrent, evm_for_project_calls
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            try:
                await asyncio.sleep(0.005)
                evm_for_project_calls += 1
                snap = bi_kpis.EVMSnapshot(
                    bac=Decimal("100"),
                    pv=Decimal("50"),
                    ev=Decimal("45"),
                    ac=Decimal("40"),
                    record_count=3,
                    currency="EUR",
                    breakdown={"currency": "EUR", "multi_currency": False},
                )
                return snap
            finally:
                in_flight -= 1

        async def fake_portfolio(session, allowed_project_ids=None):
            nonlocal in_flight, max_concurrent, evm_portfolio_calls
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            try:
                await asyncio.sleep(0.005)
                evm_portfolio_calls += 1
                return bi_kpis.EVMSnapshot(
                    bac=Decimal("100"),
                    pv=Decimal("50"),
                    ev=Decimal("45"),
                    ac=Decimal("40"),
                    record_count=3,
                    is_portfolio=True,
                    breakdown={"currency": "", "multi_currency": False},
                )
            finally:
                in_flight -= 1

        orig_compute = bi_kpis.compute

        async def wrapped_compute(code, session, **kwargs):
            if code in ("cpi", "cv", "eac", "vac", "spi", "sv"):
                return await orig_compute(code, session, **kwargs)
            return bi_kpis.KPIComputation(
                value=Decimal("0"),
                unit="count",
                source_record_count=0,
                breakdown={},
            )

        svc = ProjectControlsService(MagicMock())
        with (
            patch.object(bi_kpis, "_evm_snapshot_for_project", side_effect=fake_for_project),
            patch.object(bi_kpis, "_evm_snapshot_portfolio", side_effect=fake_portfolio),
            patch("app.modules.project_controls.service.kpi_registry.compute", side_effect=wrapped_compute),
        ):
            await svc.snapshot(project_id=uuid.uuid4())
            await svc.snapshot(project_id=None, allowed_project_ids={uuid.uuid4()})

        assert max_concurrent == 1
        assert evm_for_project_calls == 1
        assert evm_portfolio_calls == 1

    asyncio.run(_run())


def test_benchmark_scopes_allowed_project_ids_and_projects_id_only():
    async def _run() -> None:
        proj_a = uuid.uuid4()
        proj_b = uuid.uuid4()
        executed_sql: list[str] = []

        async def fake_execute(stmt, *args, **kwargs):
            executed_sql.append(str(stmt))
            res = MagicMock()
            res.scalars.return_value.all.return_value = [proj_a]
            return res

        session = MagicMock()
        session.execute = AsyncMock(side_effect=fake_execute)

        # Empty allowed set -> immediate {} without querying DB
        empty_res = await bi_kpis.benchmark(
            "cpi", session, project_id=proj_a, allowed_project_ids=set()
        )
        assert empty_res == {}
        assert session.execute.await_count == 0

        # Target project not in allowed set -> immediate {} without querying DB
        denied_res = await bi_kpis.benchmark(
            "cpi", session, project_id=proj_b, allowed_project_ids={proj_a}
        )
        assert denied_res == {}
        assert session.execute.await_count == 0

        # Allowed set -> queries Project.id only with IN filter
        seen_compute_pids: list[uuid.UUID] = []

        async def fake_compute(code, sess, *, project_id=None, **kw):
            seen_compute_pids.append(project_id)
            return bi_kpis.KPIComputation(
                value=Decimal("1.05"),
                unit="ratio",
                source_record_count=2,
                breakdown={},
            )

        with patch.object(bi_kpis, "compute", side_effect=fake_compute):
            out = await bi_kpis.benchmark(
                "cpi", session, project_id=proj_a, allowed_project_ids={proj_a}
            )
        assert seen_compute_pids == [proj_a]
        assert out["portfolio_size"] == 1
        assert out["value"] == "1.05"
        assert "oe_projects_project.id IN" in executed_sql[0]
        assert "gross_floor_area" not in executed_sql[0]

    asyncio.run(_run())
