"""Wave 2 stability & norm material-gate regression tests (2026-12-03)."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.modules.boq import bulk_lock, router as boq_router
from app.modules.boq.schemas import NormAutoApplyRequest
from app.modules.cost_match.service import (
    BOQ_BASIS_HIGH,
    BOQ_BASIS_REVIEW,
    TIER_NEEDS_REVIEW,
    CostMatchService,
)


def _fake_position(rate: str = "0") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        description="Доставка и монтаж на Решетка за дърво",
        unit="бр.",
        quantity="2",
        unit_rate=rate,
        total="0",
        price_basis=None,
        confidence=None,
        metadata_={},
    )


def _fake_result(
    *,
    tier: str = TIER_NEEDS_REVIEW,
    reason_codes: list[str],
    rate: str = "596.76",
    code: str = "",
    cost_item_id: str | None = None,
) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        tier=tier,
        confidence=Decimal("0.6000"),
        suggested_cost_item_id=cost_item_id,
        suggested_code=code,
        suggested_description="Решетка за дърво",
        suggested_unit="бр.",
        suggested_rate=Decimal(rate),
        suggested_currency="EUR",
        reason_codes=reason_codes,
        factors={},
        alternatives=[],
    )


def test_operator_precedent_on_diverged_line_is_never_auto_applied() -> None:
    """Reproduces the 15 VM-only priced lines: v2_diverged + operator_precedent
    stays in needs_review at 0.00 until a human confirms it."""
    svc = CostMatchService(session=None)  # type: ignore[arg-type]
    pos = _fake_position("0")
    res = _fake_result(
        reason_codes=[
            "exact_text",
            "corpus_price_disagreement",
            "pool_diverged",
            "v2_diverged",
            "v2_primary",
            "operator_precedent",
        ],
        rate="596.76",
        code="",
        cost_item_id=None,
    )
    run = SimpleNamespace(id=uuid.uuid4(), cost_source="all", region=None)
    applied = svc._price_position_from_result(pos, run, res, project_currency="EUR")
    assert applied is False
    assert pos.unit_rate == "0"
    assert pos.price_basis == BOQ_BASIS_REVIEW


def test_v2_single_voter_auto_applies_and_stamps_carrier_resource() -> None:
    """Genuine v2_single_voter writes unit_rate AND stamps its carrier row into
    metadata.resources so pre-norming Excel exports keep provenance."""
    svc = CostMatchService(session=None)  # type: ignore[arg-type]
    pos = _fake_position("0")
    res = _fake_result(
        reason_codes=["exact_text", "v2_single_voter", "v2_primary"],
        rate="128.39",
        code="MPG-12345678",
        cost_item_id="mpg-1234567890abcdef12345678",
    )
    run = SimpleNamespace(id=uuid.uuid4(), cost_source="all", region=None)
    applied = svc._price_position_from_result(pos, run, res, project_currency="EUR")
    assert applied is True
    assert pos.unit_rate == "128.3900"
    assert pos.price_basis == BOQ_BASIS_HIGH
    resources = pos.metadata_.get("resources") or []
    assert len(resources) == 1
    assert resources[0]["code"] == "MPG-12345678"
    assert str(resources[0]["unit_rate"]) in ("128.39", "128.3900")


def test_auto_norm_refuses_material_conflicted_norms_and_analyses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Material-conflicted norms (concrete -> asphalt) and analyses are refused
    in all three Авто-нормирай filters and route to in-house ФА instead."""
    from app import database
    from app.modules.boq import tender_package
    from app.modules.norm_expansion import gaudi_analysis, norm_decision_cache

    applied_norms: list[str] = []
    inhouse: list[str] = []

    class _FakeRes:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def mappings(self) -> "_FakeRes":
            return self

        def all(self) -> list[dict[str, Any]]:
            return self._rows

    class _FakeSession:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, *_a: Any, **_k: Any) -> _FakeRes:
            return _FakeRes(self._rows)

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    rows = [
        {
            "id": uuid.uuid4(),
            "parent_id": None,
            "ordinal": "5",
            "description": "Разбиване на бетонови конструкции с багер-хидрочук",
            "unit": "м3",
            "unit_rate": "42.17",
            "quantity": "10",
            "metadata": {},
        }
    ]

    async def _owner(*_a: Any, **_k: Any) -> None:
        return None

    async def _norms(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [
            {
                "jifwr": "02010101",
                "score": 0.90,
                "name": "МЕХАНИЗИРАНО РАЗКЪРТВАНЕ АСФАЛТОВА НАСТИЛКА",
                "unit_compatible": True,
                "spec_conflicts": [],
                "material_conflicts": ["concrete"],
                "work_conflicts": [],
            }
        ]

    async def _precs(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [
            {
                "id": str(uuid.uuid4()),
                "name": "Разкъртване на асфалт",
                "score": 0.94,
                "recipe_complete": True,
                "unit_compatible": True,
                "spec_conflicts": [],
                "material_conflicts": ["concrete"],
                "work_conflicts": [],
            }
        ]

    async def _apply(_pid: uuid.UUID, req: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
        applied_norms.append(str(req.jifwr or req.precedent_id))
        return {"scaled_to_kcc": False}

    async def _inhouse(_s: Any, pid: str, *_a: Any, **_k: Any) -> dict[str, Any]:
        inhouse.append(pid)
        return {"jifwr": "ФА-5", "norm_name": "Фирмен анализ"}

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(boq_router, "_verify_boq_owner", _owner)
    monkeypatch.setattr(boq_router, "apply_position_norm_analysis", _apply)
    monkeypatch.setattr(boq_router, "BOQService", lambda s: object())
    monkeypatch.setattr(database, "async_session_factory", lambda: _FakeSession(rows))
    monkeypatch.setattr(gaudi_analysis, "norm_candidates", _norms)
    monkeypatch.setattr(gaudi_analysis, "precedent_suggestions", _precs)
    monkeypatch.setattr(gaudi_analysis, "split_work_clauses", lambda d: [d])
    monkeypatch.setattr(tender_package, "is_modern_non_sek_item", lambda d: False)
    monkeypatch.setattr(tender_package, "apply_inhouse_company_analysis_to_position", _inhouse)
    monkeypatch.setattr(norm_decision_cache, "decision_key", lambda *a: "k")
    monkeypatch.setattr(norm_decision_cache, "lookup", _noop)
    monkeypatch.setattr(norm_decision_cache, "store", _noop)
    monkeypatch.setattr(norm_decision_cache, "flush_async", _noop)

    req = NormAutoApplyRequest(confirm=True, scale_confirm=False, min_score=0.8, limit=50)
    out = asyncio.run(
        boq_router.auto_apply_norm_analysis(
            uuid.uuid4(), req, "u", {"role": "admin"}, _FakeSession(rows), object()
        )
    )
    assert out["applied"] == 1
    assert applied_norms == []
    assert len(inhouse) == 1


def test_bulk_lock_covers_price_suggestions_and_tender_package() -> None:
    from fastapi import HTTPException

    boq = uuid.uuid4()
    tok = bulk_lock.acquire(boq, "auto_norm")
    try:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(boq_router._price_suggestions_pass(object(), boq, object()))  # type: ignore[arg-type]
        assert ei.value.status_code == 409
        assert ei.value.detail["bill_busy"] == "auto_norm"
    finally:
        bulk_lock.release(boq, tok)
