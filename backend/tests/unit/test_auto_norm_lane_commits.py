"""Авто-нормирай: every applied line is committed on its lane (BUGHUNT F30 root cause, 2026-11-24).

Lane sessions come from ``async_session_factory()``; neither ``apply_position_norm_analysis`` nor
``update_position`` commits, so lane work used to persist only when a later in-house line on the
same lane happened to commit. Each lane's tail was rolled back at close - 121-148 "applied" lines
lost per 2,787-line run, a different set every run. No database here: the lane session, the
search and the apply are fakes, so the test pins exactly the commit/rollback contract.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.modules.boq import router as R
from app.modules.boq.schemas import NormAutoApplyRequest


class _Result:
    def __init__(self, rows: list[dict[str, Any]], scalar_val: Any = None) -> None:
        self._rows = rows
        self._scalar = scalar_val

    def mappings(self) -> "_Result":
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows

    def scalar(self) -> Any:
        return self._scalar


class _RequestSession:
    def __init__(self, rows: list[dict[str, Any]], boq_meta: dict[str, Any] | None = None) -> None:
        self._rows = rows
        self._boq_meta = boq_meta if boq_meta is not None else {}
        self.restored: dict[str, dict[str, Any]] = {}

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None, **_k: Any) -> _Result:
        import json as _json

        sql = str(stmt)
        if "SELECT metadata FROM oe_boq_boq" in sql:
            return _Result([], dict(self._boq_meta))
        if "UPDATE oe_boq_boq SET metadata" in sql and params:
            self._boq_meta.clear()
            self._boq_meta.update(_json.loads(params["md"]))
            return _Result([])
        if "UPDATE oe_boq_position SET metadata" in sql and params:
            pid = str(params["id"])
            md = _json.loads(params["md"])
            self.restored[pid] = md
            for r in self._rows:
                if str(r["id"]) == pid:
                    r["metadata"] = md
            return _Result([])
        return _Result(self._rows)

    async def commit(self) -> None:
        return None


class _LaneSession:
    def __init__(self, log: list[tuple[str, int]]) -> None:
        self.log = log
        self.n = id(self)

    async def __aenter__(self) -> "_LaneSession":
        return self

    async def __aexit__(self, *_a: Any) -> None:
        self.log.append(("close", self.n))

    async def commit(self) -> None:
        self.log.append(("commit", self.n))

    async def rollback(self) -> None:
        self.log.append(("rollback", self.n))


def _rows(n: int) -> list[dict[str, Any]]:
    return [
        {
            "id": uuid.uuid4(), "parent_id": None, "ordinal": str(i + 1),
            "description": f"Изкоп ръчен в земни почви участък {i + 1}", "unit": "м3",
            "unit_rate": "10.00" if i % 5 else "0", "quantity": "1", "metadata": {},
        }
        for i in range(n)
    ]


@pytest.fixture()
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from app import database
    from app.modules.boq import tender_package
    from app.modules.norm_expansion import gaudi_analysis, norm_decision_cache

    log: list[tuple[str, int]] = []
    applied: list[str] = []

    async def _owner(*_a: Any, **_k: Any) -> None:
        return None

    async def _norms(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)  # let the lanes interleave like the real searches do
        return [{"jifwr": "8101402210", "score": 0.95, "name": "Изкоп", "unit_compatible": True}]

    async def _precs(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def _apply(position_id: uuid.UUID, *_a: Any, **_k: Any) -> dict[str, Any]:
        applied.append(str(position_id))
        return {"scaled_to_kcc": False}

    async def _miss(*_a: Any, **_k: Any) -> None:
        return None

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(R, "_verify_boq_owner", _owner)
    monkeypatch.setattr(R, "apply_position_norm_analysis", _apply)
    monkeypatch.setattr(R, "BOQService", lambda s: object())
    monkeypatch.setattr(database, "async_session_factory", lambda: _LaneSession(log))
    monkeypatch.setattr(gaudi_analysis, "norm_candidates", _norms)
    monkeypatch.setattr(gaudi_analysis, "precedent_suggestions", _precs)
    monkeypatch.setattr(gaudi_analysis, "split_work_clauses", lambda d: [d])
    monkeypatch.setattr(tender_package, "is_modern_non_sek_item", lambda d: False)
    monkeypatch.setattr(norm_decision_cache, "decision_key", lambda *a: "k")
    monkeypatch.setattr(norm_decision_cache, "lookup", _miss)
    monkeypatch.setattr(norm_decision_cache, "store", _noop)
    monkeypatch.setattr(norm_decision_cache, "flush_async", _noop)
    return {"log": log, "applied": applied}


def _run(rows: list[dict[str, Any]], processed_ids: list[str] | None = None) -> dict[str, Any]:
    req = NormAutoApplyRequest(
        confirm=True, scale_confirm=False, min_score=0.8, limit=500, processed_ids=processed_ids or []
    )
    return asyncio.run(
        R.auto_apply_norm_analysis(uuid.uuid4(), req, "u", {"role": "admin"}, _RequestSession(rows), object())
    )


def test_every_applied_line_is_committed_on_its_lane(fakes: dict[str, Any]) -> None:
    rows = _rows(40)  # 8 unpriced (skipped), 32 applied, spread over 6 lanes
    out = _run(rows)
    commits = [e for e in fakes["log"] if e[0] == "commit"]
    assert out["applied"] == 32 == len(fakes["applied"])
    assert len(commits) == out["applied"]
    # No lane closes with uncommitted applied work: after each lane's last apply-commit there is
    # nothing but skip rollbacks and the close.
    lanes = {n for _, n in fakes["log"]}
    assert len(lanes) == 6
    for n in lanes:
        events = [k for k, m in fakes["log"] if m == n]
        assert events[-1] == "close"


def test_skipped_lines_are_rolled_back_not_committed(fakes: dict[str, Any]) -> None:
    rows = _rows(10)  # rows 0 and 5 are unpriced -> skipped
    out = _run(rows)
    assert len(out["skipped"]) == 2
    assert sum(1 for e in fakes["log"] if e[0] == "rollback") == 2
    assert sum(1 for e in fakes["log"] if e[0] == "commit") == out["applied"] == 8


# ── Batch A W1 (2026-11-24): already-normed lines are never re-applied ───────────────────────


def test_already_normed_lines_are_not_requeued(fakes: dict[str, Any]) -> None:
    """Drive the endpoint like the dialog's loop: call again with processed_ids until remaining 0."""
    rows = _rows(10)
    normed_before = {str(r["id"]) for r in rows[:6]}
    for r in rows[:6]:
        r["metadata"] = {"norm_jifwr": "8101402210"}  # normed before this run (e.g. by the operator)
    seen: list[str] = []
    touched: set[str] = set()
    for _ in range(5):
        out = _run(rows, seen)
        seen += out["processed_ids"]
        touched |= set(out["processed_ids"])
        if out["processed"] == 0 or out["remaining"] <= 0:
            break
    assert touched.isdisjoint(normed_before)
    assert set(fakes["applied"]).isdisjoint(normed_before)


def test_fully_normed_bill_is_a_no_op(fakes: dict[str, Any]) -> None:
    rows = _rows(8)
    for r in rows:
        r["metadata"] = {"norm_analysis": {"jifwr": "8101402210"}}
    out = _run(rows)
    assert out["candidates"] == out["processed"] == out["applied"] == 0
    assert out["remaining"] == 0 and fakes["applied"] == []


# ── Batch A W3 (2026-11-24): Авто-нормирай refuses while another bulk pass holds the bill ─────


def test_auto_norm_gets_409_while_a_match_holds_the_bill(fakes: dict[str, Any]) -> None:
    from fastapi import HTTPException

    from app.modules.boq import bulk_lock

    rows = _rows(4)
    boq = uuid.uuid4()
    token = bulk_lock.acquire(boq, "match")
    req = NormAutoApplyRequest(confirm=True, scale_confirm=False, min_score=0.8, limit=500)
    try:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(R.auto_apply_norm_analysis(boq, req, "u", {"role": "admin"}, _RequestSession(rows), object()))
        assert ei.value.status_code == 409 and ei.value.detail["bill_busy"] == "match"
        assert fakes["applied"] == []
    finally:
        bulk_lock.release(boq, token)
    out = asyncio.run(R.auto_apply_norm_analysis(boq, req, "u", {"role": "admin"}, _RequestSession(rows), object()))
    assert out["applied"] == 3 and bulk_lock.holder(boq) is None


# ── Batch A W4 (2026-11-24): Авто-нормирай as a background job ───────────────────────────────


class _JobSession(_LaneSession):
    """Lane + chunk session in one: the job's chunk session reads the bill, lanes commit lines."""

    rows: list[dict[str, Any]] = []
    boq_meta: dict[str, Any] = {}

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None, **_k: Any) -> _Result:
        import json as _json

        sql = str(stmt)
        if "SELECT metadata FROM oe_boq_boq" in sql:
            return _Result([], dict(self.boq_meta))
        if "UPDATE oe_boq_boq SET metadata" in sql and params:
            self.boq_meta.clear()
            self.boq_meta.update(_json.loads(params["md"]))
            return _Result([])
        if "UPDATE oe_boq_position SET metadata" in sql and params:
            pid = str(params["id"])
            md = _json.loads(params["md"])
            for r in self.rows:
                if str(r["id"]) == pid:
                    r["metadata"] = md
            return _Result([])
        return _Result(self.rows)


def _job_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: dict[str, Any],
    rows: list[dict[str, Any]],
    boq_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app import database

    meta = boq_meta if boq_meta is not None else {}
    _JobSession.rows = rows
    _JobSession.boq_meta = meta
    monkeypatch.setattr(database, "async_session_factory", lambda: _JobSession(fakes["log"]))
    return meta


def test_job_runs_every_chunk_holds_the_bill_and_releases_it(monkeypatch: pytest.MonkeyPatch, fakes: dict[str, Any]) -> None:
    from app.modules.boq import bulk_lock

    rows = _rows(450)  # 90 unpriced -> 360 applied over 3 chunks of 200
    _job_env(monkeypatch, fakes, rows)
    boq = uuid.uuid4()
    req = NormAutoApplyRequest(confirm=True, scale_confirm=False, min_score=0.8, limit=500)

    async def go() -> tuple[dict[str, Any], dict[str, Any], str | None]:
        out = await R.start_auto_norm_job(boq, req, "u", {"role": "admin"}, _RequestSession(rows))
        held = (bulk_lock.holder(boq) or {}).get("kind")
        again = await R.start_auto_norm_job(boq, req, "u", {"role": "admin"}, _RequestSession(rows))
        assert again["job_id"] == out["job_id"]  # a second click re-attaches, never stacks
        await asyncio.gather(*list(R._AUTO_NORM_TASKS))
        final = await R.get_auto_norm_job(boq, uuid.UUID(out["job_id"]), "u", {"role": "admin"}, _RequestSession(rows))
        return out, final, held

    out, final, held = asyncio.run(go())
    assert held == "auto_norm"
    assert final["status"] == "done", final["error"]
    assert final["applied"] == 360 == len(set(fakes["applied"]))
    assert final["skipped"] == 90 and final["items_total"] == 360
    assert bulk_lock.holder(boq) is None


def test_job_refuses_while_a_match_holds_the_bill(monkeypatch: pytest.MonkeyPatch, fakes: dict[str, Any]) -> None:
    from fastapi import HTTPException

    from app.modules.boq import bulk_lock

    rows = _rows(5)
    _job_env(monkeypatch, fakes, rows)
    boq = uuid.uuid4()
    token = bulk_lock.acquire(boq, "match")
    req = NormAutoApplyRequest(confirm=True, scale_confirm=False, min_score=0.8, limit=500)
    try:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(R.start_auto_norm_job(boq, req, "u", {"role": "admin"}, _RequestSession(rows)))
        assert ei.value.status_code == 409
    finally:
        bulk_lock.release(boq, token)


def test_cancel_stops_promptly_mid_chunk_and_supports_keep_discard_and_resume(
    monkeypatch: pytest.MonkeyPatch, fakes: dict[str, Any]
) -> None:
    """Clicking Stop halts lanes mid-chunk (< 200 lines), prompts Keep vs Discard,
    restores metadata on Discard, and resumes from the saved checkpoint on Keep."""
    from app.modules.boq import bulk_lock
    from app.modules.boq.schemas import NormAutoJobResolveRequest

    rows = _rows(1000)
    boq_meta = _job_env(monkeypatch, fakes, rows)
    boq = uuid.uuid4()
    req = NormAutoApplyRequest(confirm=True, scale_confirm=False, min_score=0.8, limit=500)

    # Mark applied rows in our fake rows table so subsequent resume sees them as normed.
    orig_apply = R.apply_position_norm_analysis

    async def _apply_mutating(position_id: uuid.UUID, *a: Any, **k: Any) -> dict[str, Any]:
        for r in rows:
            if str(r["id"]) == str(position_id):
                r["metadata"] = {"norm_jifwr": "8101402210", "orig": False}
        return await orig_apply(position_id, *a, **k)

    monkeypatch.setattr(R, "apply_position_norm_analysis", _apply_mutating)

    async def go_stop_and_keep() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        out = await R.start_auto_norm_job(boq, req, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        jid = uuid.UUID(out["job_id"])
        while R._AUTO_NORM_JOBS[jid]["applied"] < 15:
            await asyncio.sleep(0)
        await R.cancel_auto_norm_job(boq, jid, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        await asyncio.gather(*list(R._AUTO_NORM_TASKS))
        stopped = await R.get_auto_norm_job(boq, jid, "u", {"role": "admin"}, _RequestSession(rows, boq_meta), items_from=10)
        # Re-attaching while awaiting decision still surfaces the stopped job
        active = await R.get_active_auto_norm_job(boq, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        assert active["job_id"] == stopped["job_id"] and active["awaiting_decision"] is True
        kept = await R.resolve_auto_norm_job(
            boq, jid, NormAutoJobResolveRequest(action="keep"), "u", {"role": "admin"}, _RequestSession(rows, boq_meta)
        )
        cp = await R.get_auto_norm_checkpoint(boq, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        return stopped, kept, cp, active

    stopped, kept, cp, _ = asyncio.run(go_stop_and_keep())
    assert stopped["status"] == "cancelled"
    assert stopped["awaiting_decision"] is True
    assert 0 < stopped["processed"] < 200  # halted mid-chunk, never waited for 200 lines
    assert stopped["items_from"] == 10 and len(stopped["items"]) == stopped["items_total"] - 10
    assert bulk_lock.holder(boq) is None
    assert kept["resolution"] == "kept" and kept["awaiting_decision"] is False
    assert cp["has_checkpoint"] is True
    assert cp["skipped_count"] == stopped["skipped"]
    assert cp["remaining_resume"] == 1000 - stopped["applied"] - stopped["skipped"]

    # Now resume: skipped lines from the stopped pass are NOT re-processed!
    resumed_calls_before = len(fakes["applied"])

    async def go_resume() -> dict[str, Any]:
        out = await R.start_auto_norm_job(boq, req, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        jid = uuid.UUID(out["job_id"])
        await asyncio.gather(*list(R._AUTO_NORM_TASKS))
        return await R.get_auto_norm_job(boq, jid, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))

    resumed = asyncio.run(go_resume())
    assert resumed["status"] == "done"
    assert resumed["processed"] == cp["remaining_resume"]
    assert resumed["applied"] + stopped["applied"] == 800  # 1000 rows minus 200 unpriced
    assert len(fakes["applied"]) - resumed_calls_before == resumed["applied"]
    assert "auto_norm_checkpoint" not in boq_meta  # cleared after full completion


def test_cancel_and_discard_restores_prior_metadata_and_checkpoint(
    monkeypatch: pytest.MonkeyPatch, fakes: dict[str, Any]
) -> None:
    from app.modules.boq.schemas import NormAutoJobResolveRequest

    rows = _rows(120)
    for r in rows:
        r["metadata"] = {"pre_existing_key": f"keep-{r['ordinal']}"}
    boq_meta = _job_env(monkeypatch, fakes, rows)
    boq = uuid.uuid4()
    req = NormAutoApplyRequest(confirm=True, scale_confirm=False, min_score=0.8, limit=500)
    orig_apply = R.apply_position_norm_analysis

    async def _apply_mutating(position_id: uuid.UUID, *a: Any, **k: Any) -> dict[str, Any]:
        for r in rows:
            if str(r["id"]) == str(position_id):
                r["metadata"] = {**r["metadata"], "norm_jifwr": "8101402210"}
        return await orig_apply(position_id, *a, **k)

    monkeypatch.setattr(R, "apply_position_norm_analysis", _apply_mutating)

    async def go() -> tuple[dict[str, Any], dict[str, Any]]:
        out = await R.start_auto_norm_job(boq, req, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        jid = uuid.UUID(out["job_id"])
        while R._AUTO_NORM_JOBS[jid]["applied"] < 12:
            await asyncio.sleep(0)
        await R.cancel_auto_norm_job(boq, jid, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        await asyncio.gather(*list(R._AUTO_NORM_TASKS))
        stopped = await R.get_auto_norm_job(boq, jid, "u", {"role": "admin"}, _RequestSession(rows, boq_meta))
        disc = await R.resolve_auto_norm_job(
            boq, jid, NormAutoJobResolveRequest(action="discard"), "u", {"role": "admin"}, _RequestSession(rows, boq_meta)
        )
        return stopped, disc

    stopped, disc = asyncio.run(go())
    assert stopped["applied"] >= 12
    assert disc["resolution"] == "discarded" and disc["applied"] == 0 and disc["awaiting_decision"] is False
    assert all("norm_jifwr" not in r["metadata"] and r["metadata"]["pre_existing_key"].startswith("keep-") for r in rows)
    assert "auto_norm_checkpoint" not in boq_meta


# ── 2026-12-03: a size-conflicted analysis is never auto-applied ─────────────────────────────


def _analysis(pid: int, score: float, conflicts: list[str]) -> dict[str, Any]:
    return {"id": str(uuid.UUID(int=pid)), "name": f"анализ {pid}", "score": score,
            "recipe_complete": True, "unit_compatible": True, "spec_conflicts": conflicts,
            "machinery_missing": False}


def test_a_size_conflicted_analysis_is_never_auto_applied(
    fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch already refused a size-conflicted УСН norm; it took a size-conflicted analysis
    whenever it scored >= min_score ('RACK 15U' -> 'RACK 4U' at 0.82). The clean analysis below it
    is taken instead; with none, the line goes to the in-house analysis, never the wrong size."""
    from app.modules.boq import tender_package
    from app.modules.norm_expansion import gaudi_analysis

    picked: list[str] = []
    inhouse: list[str] = []
    offered: list[list[dict[str, Any]]] = [[_analysis(1, 0.95, ["diameter"]), _analysis(2, 0.85, [])]]

    async def _no_norms(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def _precs(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return offered[0]

    async def _apply(position_id: uuid.UUID, req: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
        picked.append(str(req.precedent_id))
        return {"scaled_to_kcc": False}

    async def _inhouse(_s: Any, position_id: str, *_a: Any, **_k: Any) -> dict[str, Any]:
        inhouse.append(position_id)
        return {"jifwr": "FA-1", "norm_name": "фирмен анализ"}

    monkeypatch.setattr(gaudi_analysis, "norm_candidates", _no_norms)
    monkeypatch.setattr(gaudi_analysis, "precedent_suggestions", _precs)
    monkeypatch.setattr(R, "apply_position_norm_analysis", _apply)
    monkeypatch.setattr(tender_package, "apply_inhouse_company_analysis_to_position", _inhouse)

    _run(_rows(2))  # row 0 is unpriced, row 1 is the line
    assert picked == [str(uuid.UUID(int=2))] and inhouse == []

    offered[0] = [_analysis(1, 0.95, ["diameter"])]
    picked.clear()
    _run(_rows(2))
    assert picked == [] and len(inhouse) == 1


def test_the_last_resort_never_takes_a_size_conflicted_norm(
    fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no clean norm and no clean analysis the batch fell back to ANY norm scoring >= min_score
    - size unchecked: 'ТОПЛОИЗОЛАЦИЯ НА ТРЪБИ ф 20' landed on 'ТОПЛОИЗОЛАЦИЯ Ø110'. The last resort
    now refuses a size conflict too; a clean one is still taken."""
    from app.modules.boq import tender_package
    from app.modules.norm_expansion import gaudi_analysis

    applied_norms: list[str] = []
    inhouse: list[str] = []
    norms: list[list[dict[str, Any]]] = [[
        {"jifwr": "9999000110", "score": 0.81, "name": "ТОПЛОИЗОЛАЦИЯ Ø110", "unit_compatible": True,
         "spec_conflicts": ["diameter"]},
    ]]

    async def _norms(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return norms[0]

    async def _precs(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [_analysis(1, 0.95, ["diameter"])]

    async def _apply(position_id: uuid.UUID, req: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
        applied_norms.append(str(req.jifwr))
        return {"scaled_to_kcc": False}

    async def _inhouse(_s: Any, position_id: str, *_a: Any, **_k: Any) -> dict[str, Any]:
        inhouse.append(position_id)
        return {"jifwr": "FA-1", "norm_name": "фирмен анализ"}

    monkeypatch.setattr(gaudi_analysis, "norm_candidates", _norms)
    monkeypatch.setattr(gaudi_analysis, "precedent_suggestions", _precs)
    monkeypatch.setattr(R, "apply_position_norm_analysis", _apply)
    monkeypatch.setattr(tender_package, "apply_inhouse_company_analysis_to_position", _inhouse)

    _run(_rows(2))
    assert applied_norms == [] and len(inhouse) == 1

    norms[0] = [{"jifwr": "9999000020", "score": 0.81, "name": "ТОПЛОИЗОЛАЦИЯ ф20",
                 "unit_compatible": True, "spec_conflicts": []}]
    inhouse.clear()
    _run(_rows(2))
    assert applied_norms == ["9999000020"] and inhouse == []


# ── 2026-12-03: a candidate naming another work or object is never auto-applied ──────────────


def test_a_work_conflicted_candidate_is_never_auto_applied(
    fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """'демонтаж на ел. табло' took 'Доставка и монтаж на DC ел. табло'; 'Спирателен кран' took
    the valve-chamber norm 'ГЪРНЕ НА СПИРАТЕЛЕН КРАН'. Rows carrying work_conflicts are skipped in
    all three filters - the norm pick, the analysis pick and the last resort - like size conflicts."""
    from app.modules.boq import tender_package
    from app.modules.norm_expansion import gaudi_analysis

    applied: list[tuple[str, str]] = []
    inhouse: list[str] = []
    norms: list[list[dict[str, Any]]] = [[
        {"jifwr": "9999000001", "score": 0.95, "name": "НАПРАВА И УКРЕПВАНЕ ГЪРНЕ НА СПИРАТЕЛЕН КРАН",
         "unit_compatible": True, "spec_conflicts": [], "work_conflicts": ["object:valve:complement_in_candidate"]},
        {"jifwr": "9999000002", "score": 0.86, "name": "ДОСТАВКА И МОНТАЖ НА СПИРАТЕЛЕН КРАН DN25",
         "unit_compatible": True, "spec_conflicts": [], "work_conflicts": []},
    ]]
    precs: list[list[dict[str, Any]]] = [[]]

    async def _norms(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return norms[0]

    async def _precs(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return precs[0]

    async def _apply(position_id: uuid.UUID, req: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
        applied.append(("norm", str(req.jifwr)) if req.jifwr else ("prec", str(req.precedent_id)))
        return {"scaled_to_kcc": False}

    async def _inhouse(_s: Any, position_id: str, *_a: Any, **_k: Any) -> dict[str, Any]:
        inhouse.append(position_id)
        return {"jifwr": "FA-1", "norm_name": "фирмен анализ"}

    monkeypatch.setattr(gaudi_analysis, "norm_candidates", _norms)
    monkeypatch.setattr(gaudi_analysis, "precedent_suggestions", _precs)
    monkeypatch.setattr(R, "apply_position_norm_analysis", _apply)
    monkeypatch.setattr(tender_package, "apply_inhouse_company_analysis_to_position", _inhouse)

    # 1. the norm pick skips the conflicted norm and takes the clean one below it
    _run(_rows(2))
    assert applied == [("norm", "9999000002")] and inhouse == []

    # 2. the analysis pick: a conflicted 0.95 analysis is skipped, the clean 0.93 one is taken
    norms[0] = []
    a = _analysis(1, 0.95, [])
    a["work_conflicts"] = ["operation:unmake:make"]
    precs[0] = [a, _analysis(2, 0.93, [])]
    applied.clear()
    _run(_rows(2))
    assert applied == [("prec", str(uuid.UUID(int=2)))] and inhouse == []

    # 3. the last resort: no clean norm >= 0.78 path, no clean analysis - a conflicted norm
    # is never the fallback either; the line goes to the in-house analysis
    norms[0] = [{"jifwr": "9999000003", "score": 0.81, "name": "ПЕРВАЗИ ДЪРВЕНИ", "unit_compatible": True,
                 "spec_conflicts": [], "work_conflicts": ["operation:unmake:make"]}]
    precs[0] = [a]
    applied.clear()
    _run(_rows(2))
    assert applied == [] and len(inhouse) == 1
