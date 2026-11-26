"""The costs repository never arms the corpus write gate itself (BUGHUNT F23, 2026-11-24).

create / update_fields / bulk_create used to wrap their writes in ``corpus_write_armed``, so any
caller wrote the corpus without deciding to. Arming is the caller's decision (costs/service.py arms
first); a caller that forgets now fails loudly at the DB gate trigger - measured on perf_scratch:
"corpus write-freeze: oe_costs_item write rejected".
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app.modules.costs.models import CostItem
from app.modules.costs.repository import CostItemRepository


class _Session:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.identity_map: dict[Any, Any] = {}

    def add(self, _obj: Any) -> None:
        pass

    def add_all(self, _objs: Any) -> None:
        pass

    async def flush(self) -> None:
        pass

    async def execute(self, stmt: Any, *_a: Any, **_k: Any) -> None:
        self.statements.append(str(stmt))


def _item() -> CostItem:
    return CostItem(code=f"T-{uuid.uuid4().hex[:6]}", description="t", unit="м", rate="1", currency="EUR")


def test_repository_writes_issue_no_gate_arming() -> None:
    s = _Session()
    repo = CostItemRepository(s)  # type: ignore[arg-type]

    async def go() -> None:
        await repo.create(_item())
        await repo.bulk_create([_item(), _item()])
        await repo.update_fields(uuid.uuid4(), description="x")

    asyncio.run(go())
    assert not [st for st in s.statements if "corpus_write" in st]
    assert any(st.lstrip().upper().startswith("UPDATE") for st in s.statements)
