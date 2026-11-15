# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Server-side blast-radius fixes for the /v1/costs/ 503 storm.

Nine concurrent ``GET /v1/costs/?q=…`` calls held pool connections for
80+ s each, exhausted the 24+10 pool, and every unrelated request then
503'd inside JWT re-hydration (``QueuePool ... connection timed out`` at
``session.get(User)``). These tests pin the three mitigations:

1. ``costs.router`` admits at most ``_SEARCH_SLOTS`` concurrent text
   searches; arrivals that out-wait the queue budget get an honest 503
   with ``Retry-After`` instead of a pool-timeout masquerading as auth
   failure.
2. Auth re-hydration runs on ``auth_session_factory`` — a separate,
   small engine/pool — so business-pool saturation cannot lock the auth
   boundary.
3. ``v62_costs_trgm`` installs pg_trgm + folded-expression GIN indexes
   inside exception-swallowing DO blocks, so the migration is a safe
   no-op on contrib-less embedded PostgreSQL and idempotent elsewhere.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.database import auth_engine, auth_session_factory, engine
from app.modules.costs import router as costs_router


class TestSearchAdmissionSemaphore:
    """``_acquire_search_slot`` bounds concurrent corpus text searches."""

    def test_saturated_slots_answer_503_with_retry_after(self) -> None:
        """All slots held + queue budget expired -> honest 503, not a hang."""
        original_budget = costs_router._SEARCH_QUEUE_SECONDS
        costs_router._SEARCH_QUEUE_SECONDS = 0.05

        async def scenario() -> HTTPException:
            # Drain every slot so the next acquire must queue.
            for _ in range(costs_router._SEARCH_SLOTS):
                await costs_router._search_slots.acquire()
            try:
                with pytest.raises(HTTPException) as exc_info:
                    await costs_router._acquire_search_slot()
                return exc_info.value
            finally:
                for _ in range(costs_router._SEARCH_SLOTS):
                    costs_router._search_slots.release()

        try:
            exc = asyncio.run(scenario())
        finally:
            costs_router._SEARCH_QUEUE_SECONDS = original_budget
        assert exc.status_code == 503
        assert exc.headers == {"Retry-After": "5"}

    def test_free_slot_acquires(self) -> None:
        asyncio.run(costs_router._acquire_search_slot())
        # Manual release mirrors the endpoint's finally-block.
        costs_router._search_slots.release()
        assert not costs_router._search_slots.locked()


class TestAuthEngineIsolation:
    """Token re-hydration must not share the business pool."""

    def test_auth_engine_is_a_separate_pool(self) -> None:
        assert auth_engine is not engine
        assert auth_session_factory.kw["bind"] is auth_engine

    def test_auth_pool_is_small(self) -> None:
        """4+2 connections - single-row PK lookups only."""
        pool = auth_engine.pool
        # NullPool in tests has no sizing attributes; only check sized pools.
        if hasattr(pool, "size"):
            assert pool.size() == 4
        if hasattr(pool, "_max_overflow"):
            assert pool._max_overflow == 2  # noqa: SLF001


class TestCostsTrgmMigration:
    """v62 DDL is guarded + idempotent on contrib-less clusters."""

    @staticmethod
    def _load_module():
        path = (
            Path(__file__).resolve().parents[3]
            / "alembic"
            / "versions"
            / "v62_costs_trgm.py"
        )
        spec = importlib.util.spec_from_file_location("v62_costs_trgm", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_upgrade_emits_guarded_extension_and_folded_indexes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = self._load_module()
        captured: list[str] = []

        class _FakeOp:
            @staticmethod
            def execute(clause) -> None:  # noqa: ANN001
                captured.append(str(clause))

        monkeypatch.setattr("alembic.op.execute", _FakeOp.execute, raising=False)
        # The migration does ``from alembic import op`` at module level —
        # patch the attribute on its own module object instead.
        monkeypatch.setattr(module.op, "execute", _FakeOp.execute, raising=False)

        module.upgrade()

        assert len(captured) == 3  # extension + desc index + code index
        joined = "\n".join(captured)
        # Every statement runs inside an exception-swallowing DO block.
        assert joined.count("EXCEPTION WHEN OTHERS THEN NULL") == 3
        assert "CREATE EXTENSION IF NOT EXISTS pg_trgm" in joined
        # Index expressions must fold exactly what repository._folded folds.
        assert "translate(description," in captured[1]
        assert "translate(code," in captured[2]
        assert "gin_trgm_ops" in joined
        assert "IF NOT EXISTS" in joined

    def test_downgrade_drops_only_the_indexes(self, monkeypatch) -> None:
        module = self._load_module()
        captured: list[str] = []
        monkeypatch.setattr(module.op, "execute", lambda c: captured.append(str(c)))
        module.downgrade()
        assert any("DROP INDEX IF EXISTS ix_oe_costs_item_desc_trgm" in s for s in captured)
        assert any("DROP INDEX IF EXISTS ix_oe_costs_item_code_trgm" in s for s in captured)
        # The extension is deliberately left installed.
        assert not any("DROP EXTENSION" in s for s in captured)
