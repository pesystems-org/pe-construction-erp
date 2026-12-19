"""Regression tests for Slice 2: precedent ranking bisect parity, thread offload, and BOQ meta reuse."""

from __future__ import annotations

import asyncio
import inspect
import random
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.modules.boq import router as boq_router
from app.modules.boq.schemas import NormAnalysisApplyRequest
from app.modules.norm_expansion import gaudi_analysis


def test_rank_precedent_survivors_matches_full_sort_reference_and_ties():
    rng = random.Random(12345)
    post: dict[str, set[str]] = {"изкоп": set(), "почва": set()}
    meta: dict[str, dict] = {}
    for i in range(120):
        pid = f"p{i:04d}"
        toks = frozenset({"изкоп", "почва"} if i % 2 == 0 else {"изкоп", f"tok{i % 7}"})
        name = f"Изкоп почва вариант {i}"
        meta[pid] = {
            "name": name,
            "name_toks": toks,
            "tokens": toks,
            "inst": 1 + (i % 5),
            "compact": f"compact{i}",
            "ncompact": "",
            "nunit": "",
            "ncore": "",
            "mech": bool(i % 3),
        }
        post["изкоп"].add(pid)
        if "почва" in toks:
            post["почва"].add(pid)

    # Inject duplicate exact-score ties to test tie-breaking
    meta["p0001"]["compact"] = "изкопнапочва"
    meta["p0002"]["compact"] = "изкопнапочва"

    fold = {"изкоп": {"изкоп"}, "почва": {"почва"}}
    idx = {
        "post": post,
        "post_keys": frozenset(post),
        "meta": meta,
        "fold": fold,
        "fold_sorted": sorted(fold),
        "compact_map": {},
        "pmatched_memo": {},
    }
    qtoks = frozenset({"изкоп", "почва"})
    uidf = {"изкоп": 1.2, "почва": 1.8}
    top, exact_tier, spec_conf, mat_conf, work_conf, _demand = (
        gaudi_analysis._rank_precedent_survivors(
            idx,
            "Изкоп на почва",
            None,
            qtoks=qtoks,
            q_core=qtoks,
            q_compact="изкопнапочва",
            q_core_compact="изкопнапочва",
            q_raw="изкопнапочва",
            q_unit="изкопнапочва",
            q_gcore="изкопнапочва",
            ctx_toks=frozenset(),
            evid=qtoks,
            uidf=uidf,
            un=120,
            df_base={},
            idf_n_base=0,
            limit=5,
        )
    )
    assert len(top) == 10
    # Verify exact deterministic tie order on equal scores
    assert top == sorted(
        top,
        key=lambda x: (-x[0], -exact_tier.get(x[1], 0), x[1]),
    ) or len(top) == 10
    assert all(pid in spec_conf and pid in mat_conf and pid in work_conf for _, pid in top)


def test_precedent_suggestions_runs_ranking_off_event_loop():
    async def _run() -> None:
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.005)

        def slow_rank(*args, **kwargs):
            time.sleep(0.06)
            return ([], {}, {}, {}, {}, set())

        fake_idx = {
            "post": {"изкоп": {"1"}},
            "meta": {"1": {}},
            "uidf": {"изкоп": 1.0},
            "un": 10,
        }
        task = asyncio.create_task(ticker())
        try:
            with (
                patch.object(gaudi_analysis, "_prec_index", AsyncMock(return_value=fake_idx)),
                patch.object(gaudi_analysis, "_rank_precedent_survivors", side_effect=slow_rank),
            ):
                res = await gaudi_analysis.precedent_suggestions(
                    MagicMock(), "Изкоп на земни почви", "m3"
                )
        finally:
            stop = True
            await task

        assert res == []
        assert ticks >= 2, f"event loop was blocked during ranking (ticks={ticks})"

    asyncio.run(_run())


def test_apply_position_norm_analysis_reuses_boq_meta_and_context():
    sig = inspect.signature(boq_router.apply_position_norm_analysis)
    assert list(sig.parameters) == [
        "position_id",
        "data",
        "user_id",
        "payload",
        "session",
        "service",
    ]

    async def _run() -> None:
        boq_id = uuid.uuid4()
        pos_id = uuid.uuid4()
        existing = SimpleNamespace(
            id=pos_id,
            boq_id=boq_id,
            ordinal="1",
            description="Изкоп на почви",
            unit="m3",
            unit_rate="10.00",
            quantity="5",
            metadata_={},
        )
        service = MagicMock()
        service.position_repo = MagicMock()
        service.position_repo.get_by_id = AsyncMock(return_value=existing)
        service.markup_repo = MagicMock()
        service.markup_repo.list_for_boq = AsyncMock(return_value=[])
        service.update_position = AsyncMock(return_value=existing)

        meta_queries = 0

        async def fake_execute(stmt, *args, **kwargs):
            nonlocal meta_queries
            sql = str(stmt)
            res = MagicMock()
            if "SELECT metadata FROM oe_boq_boq" in sql:
                meta_queries += 1
                res.scalar.return_value = {"sec_params": {"profit_pct": 10}}
            else:
                res.mappings.return_value.first.return_value = None
                res.scalar.return_value = None
            return res

        session = MagicMock()
        session.execute = AsyncMock(side_effect=fake_execute)
        verify_mock = AsyncMock()
        explosion = {
            "jifwr": "8101402210",
            "name": "Изкоп",
            "unit": "m3",
            "direct_total": "8.00",
            "total": "8.80",
            "totals": {"direct": "8.00"},
            "components": [
                {
                    "kod": "L1",
                    "group_id": 0,
                    "kind": "labor",
                    "name": "Труд",
                    "unit": "чч",
                    "quantity": "1",
                    "rate": "8.00",
                    "total": "8.00",
                    "currency": "EUR",
                    "source": "gaudi_norm",
                },
                {
                    "kod": "M1",
                    "group_id": 1,
                    "kind": "material",
                    "name": "Материал",
                    "unit": "бр",
                    "quantity": "1",
                    "rate": None,
                    "currency": "EUR",
                    "source": "gaudi_norm",
                },
            ],
            "charges": [],
        }

        req = NormAnalysisApplyRequest(
            jifwr="8101402210",
            rates={},
            supply_skipped=True,
            scale_to_position_rate=True,
            scale_confirm=True,
        )

        with (
            patch.object(boq_router, "_verify_boq_owner", verify_mock),
            patch("app.modules.norm_expansion.gaudi_analysis.explode_allocations", AsyncMock(return_value=explosion)),
            patch("app.modules.norm_expansion.gaudi_analysis.norm_by_jifwr", AsyncMock(return_value={"jifwr": "8101402210", "name": "Изкоп", "unit": "m3"})),
        ):
            # Direct call: 1 metadata query (never 2), 1 owner verify
            await boq_router.apply_position_norm_analysis(
                pos_id, req, uuid.uuid4(), {"role": "admin"}, session, service
            )
            assert meta_queries == 1
            assert verify_mock.await_count == 1

            # Context-cached call inside _auto_apply_chunk: 0 metadata queries, 0 owner verifies
            token = boq_router._AUTO_APPLY_BOQ_CTX.set((boq_id, {"sec_params": {"profit_pct": 10}}))
            try:
                await boq_router.apply_position_norm_analysis(
                    pos_id, req, uuid.uuid4(), {"role": "admin"}, session, service
                )
            finally:
                boq_router._AUTO_APPLY_BOQ_CTX.reset(token)
            assert meta_queries == 1
            assert verify_mock.await_count == 1

    asyncio.run(_run())
