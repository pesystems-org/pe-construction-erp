"""Regression tests for Slice 4: v62_costs_trgm _folded() alignment and LIMIT 1 relax probes."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import literal, or_, select
from sqlalchemy.dialects import postgresql

from app.modules.costs import matcher as costs_matcher
from app.modules.costs.models import CostItem
from app.modules.costs.repository import CostItemRepository, _folded


def test_load_candidates_sql_fallback_uses_folded_code_matching_v62_trgm():
    pg = postgresql.dialect()
    # Verify costs/matcher.py uses _folded(CostItem.code) in _load_candidates
    import inspect

    src = inspect.getsource(costs_matcher._load_candidates)
    assert "_folded(CostItem.code).ilike(pattern)" in src

    clause = or_(
        _folded(CostItem.description).ilike("%тръба%"),
        _folded(CostItem.code).ilike("%тръба%"),
    )
    compiled = str(clause.compile(dialect=pg))
    assert "translate(oe_costs_item.description" in compiled
    assert "translate(oe_costs_item.code" in compiled


def test_strict_q_tokens_relax_ladder_uses_limit_1_instead_of_count():
    async def _run() -> None:
        pg = postgresql.dialect()
        compiled_probes: list[str] = []
        call_no = 0

        async def fake_execute(stmt, *args, **kwargs):
            nonlocal call_no
            call_no += 1
            sql = str(stmt.compile(dialect=pg))
            res = MagicMock()
            if "AS anon_1" in sql and "LIMIT" in sql:
                compiled_probes.append(sql)
                # First 2 probes miss; 3rd probe hits
                res.first.return_value = (1,) if call_no >= 3 else None
            elif "count(" in sql.lower():
                res.scalar_one.return_value = 2
            else:
                res.scalars.return_value.all.return_value = []
            return res

        session = MagicMock()
        session.execute = AsyncMock(side_effect=fake_execute)
        repo = CostItemRepository(session)

        items, total, _has_more = await repo.search(
            q="тръба стоманена ф50 несъществуваща",
            fuzzy=False,
            strict_q_tokens=True,
            skip_count=True,
            limit=20,
        )
        assert items == []
        assert total is None
        assert len(compiled_probes) >= 2
        for p in compiled_probes:
            assert "count(" not in p.lower()
            assert "LIMIT" in p

    asyncio.run(_run())
