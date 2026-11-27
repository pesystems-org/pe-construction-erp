# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Cost-match API routes.

Mounted at ``/api/v1/cost-match/`` by the module loader.

Endpoint groups:
    /runs/                          - submit a batch, list a project's runs
    /runs/{id}                      - run header with aggregated counts
    /runs/{id}/results              - paged results of one run
    /runs/{id}/review-queue         - the lines still waiting for a person
    /runs/{id}/validate             - the ``cost_match`` rule set, whole run
    /results/{id}                   - one line with its evidence and rulings
    /results/{id}/decision          - confirm, override or reject the line
    /results/{id}/validate          - the ``cost_match`` rule set, one line

Tenant scoping follows the platform's IDOR posture: a request for an object
the caller cannot see returns **404, never 403**, so probing never leaks the
existence of a row.

One route here is deliberately odd. ``_health`` keeps its literal
``/cost-match/_health`` path, which combines with the loader's own
``/api/v1/cost-match`` prefix into a doubled URL. That doubled URL is where the
module-loader health roll-up already looks, and moving it would be a silent
break in an unrelated subsystem for a cosmetic gain. New routes are declared
without the redundant segment, so the business surface is clean.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.permissions import Role, permission_registry
from app.dependencies import CurrentUserId, RequirePermission, RequireRole, SessionDep, verify_project_access, RequirePlatformAdmin
from app.modules.cost_match.manifest import manifest
from app.modules.cost_match.models import (
    DECISION_STATES,
    TIERS,
    MatchResult,
    MatchRun,
)
from app.modules.cost_match.schemas import (
    BidderOption,
    BillQueueResponse,
    BillSummary,
    BoqConfirmJobResponse,
    BoqConfirmRequest,
    BoqConfirmResponse,
    BoqMatchJobResponse,
    BoqMatchRunCreate,
    BoqMatchRunResponse,
    CostMatchValidationReport,
    CriteriaSearchRequest,
    CriteriaSearchResponse,
    DuplicateGroup,
    MatchDecisionCreate,
    MatchDecisionResponse,
    MatchResultPage,
    MatchResultResponse,
    MatchRunCreate,
    MatchRunResponse,
    MatchRunUpdate,
    ReviewEventCreate,
    ReviewEventResponse,
    WebVerifyJobResponse,
    WebVerifyRequest,
    WebVerifyResult,
)
from app.modules.cost_match.service import (
    BidderPinError,
    BoqLockedError,
    CostMatchService,
    DecisionPayloadError,
    NoSuggestionToConfirmError,
    RunClosedError,
    bidder_pin,
)
from app.modules.cost_match.webverify import estimate_signature

router = APIRouter(tags=["Cost Match"])

logger = logging.getLogger(__name__)

# ── Async whole-BOQ match jobs ───────────────────────────────────────────
#
# ``POST /boq/{id}/run`` scores the whole bill inside the request - minutes
# on a large BOQ, well past every proxy and browser timeout on the way, so
# the UI could only ever report failure while the server kept working.
# ``/run-async`` instead spawns the same pipeline as a task and returns a
# job handle the caller polls.  State lives in process memory: the runs and
# position write-back are durable rows either way, only the *handle* is
# volatile - a restart mid-run shows up as a lost job, never as lost data.
#
# ``_ACTIVE_BOQ_JOBS`` pins one running job per BOQ, so a retry (the very
# thing a client does after its request timed out) returns the existing
# job instead of stacking a second match on the same positions.
_BOQ_JOBS: dict[uuid.UUID, dict] = {}
_ACTIVE_BOQ_JOBS: dict[uuid.UUID, uuid.UUID] = {}
_JOB_TASKS: set[asyncio.Task] = set()
_JOB_TTL = timedelta(hours=1)


def _job_response(job: dict) -> BoqMatchJobResponse:
    return BoqMatchJobResponse(
        job_id=job["job_id"],
        boq_id=job["boq_id"],
        status=job["status"],
        started_at=job["started_at"],
        finished_at=job["finished_at"],
        lines_done=job.get("lines_done"),
        lines_total=job.get("lines_total"),
        result=job["result"],
        error=job["error"],
    )


def _prune_jobs() -> None:
    cutoff = datetime.now(UTC) - _JOB_TTL
    for job_id in [
        j
        for j, job in _BOQ_JOBS.items()
        if job["status"] != "running" and job["started_at"] < cutoff
    ]:
        job = _BOQ_JOBS.pop(job_id, None)
        if job and _ACTIVE_BOQ_JOBS.get(job["boq_id"]) == job_id:
            _ACTIVE_BOQ_JOBS.pop(job["boq_id"], None)


def _job_progress(job: dict):
    """Return the service's on_progress callback bound to this job dict."""

    def _update(done: int, total: int) -> None:
        job["lines_done"] = done
        job["lines_total"] = total

    return _update


async def _run_boq_match_job(
    job: dict,
    data: BoqMatchRunCreate,
    created_by: uuid.UUID | None,
) -> None:
    """Run the ordinary match pipeline on its own session, then commit.

    Same service, same runs, same write-back as the sync endpoint - the only
    difference is the session: request sessions are committed by their
    dependency after the response, a task has no request so it commits its
    own.
    """
    from app.database import async_session_factory
    from app.core.job_run import JobRun

    try:
        async with async_session_factory() as session:
            service = CostMatchService(session)
            result = await service.run_boq_match(
                boq_id=job["boq_id"],
                data=data,
                created_by=created_by,
                on_progress=_job_progress(job),
                job_run_id=job["job_id"],
            )
            # Finalize the durable mirror in the SAME commit as the run's
            # last chunk - results and job verdict can never disagree.
            _jr = await session.get(JobRun, job["job_id"])
            if _jr is not None:
                _jr.status = "success"
                _jr.progress_percent = 100
                _jr.completed_at = datetime.now(UTC)
                _jr.result_jsonb = {
                    **(_jr.result_jsonb or {}),
                    "lines_done": job["lines_done"],
                    "lines_total": job["lines_total"],
                    "result": result.model_dump(mode="json"),
                }
            await session.commit()
        job["status"] = "done"
        job["result"] = result
    except Exception as exc:  # noqa: BLE001 - the job row is where it lands
        logger.exception("boq match job %s failed: %s", job["job_id"], exc)
        job["status"] = "failed"
        job["error"] = f"{type(exc).__name__}: {exc}"
        # The run session is already dead here - persist the verdict on a
        # fresh one so a post-restart poll reads the failure, not a stale
        # 'started' row.
        try:
            async with async_session_factory() as _s:
                _jr = await _s.get(JobRun, job["job_id"])
                if _jr is not None:
                    _jr.status = "failed"
                    _jr.completed_at = datetime.now(UTC)
                    _jr.error_jsonb = {
                        "type": type(exc).__name__,
                        "message": str(exc),
                    }
                    _jr.result_jsonb = {
                        **(_jr.result_jsonb or {}),
                        "lines_done": job["lines_done"],
                        "lines_total": job["lines_total"],
                    }
                await _s.commit()
        except Exception:
            logger.exception(
                "boq match job %s: JobRun failure persist failed", job["job_id"]
            )
    finally:
        if job["status"] == "running":
            # A cancelled task never reaches the except: mark it instead of leaving a job that
            # polls as "running" for 45 min (same guard as the web-verify / confirm jobs).
            job["status"] = "failed"
            job["error"] = "job interrupted"
        job["finished_at"] = datetime.now(UTC)
        if _ACTIVE_BOQ_JOBS.get(job["boq_id"]) == job["job_id"]:
            _ACTIVE_BOQ_JOBS.pop(job["boq_id"], None)
        if job.get("lock_token"):
            from app.modules.boq import bulk_lock

            bulk_lock.release(job["boq_id"], job["lock_token"])


# ── Async web-verify jobs ────────────────────────────────────────────────
#
# Same in-process handle pattern as the match jobs above, keyed by run: the
# estimate rows are durable either way, only the progress handle is volatile.
_WV_JOBS: dict[uuid.UUID, dict[str, Any]] = {}
_ACTIVE_WV_JOBS: dict[uuid.UUID, uuid.UUID] = {}


def _wv_job_response(job: dict[str, Any]) -> WebVerifyJobResponse:
    return WebVerifyJobResponse(
        job_id=job["job_id"],
        run_id=job["run_id"],
        status=job["status"],
        started_at=job["started_at"],
        finished_at=job["finished_at"],
        lines_done=job.get("lines_done"),
        lines_total=job.get("lines_total"),
        result=job["result"],
        error=job["error"],
    )


def _wv_prune_jobs() -> None:
    cutoff = datetime.now(UTC) - _JOB_TTL
    for job_id in [
        j
        for j, job in _WV_JOBS.items()
        if job["status"] != "running" and job["started_at"] < cutoff
    ]:
        job = _WV_JOBS.pop(job_id, None)
        if job and _ACTIVE_WV_JOBS.get(job["run_id"]) == job_id:
            _ACTIVE_WV_JOBS.pop(job["run_id"], None)


async def _run_web_verify_job(job: dict[str, Any], scope: str) -> None:
    from app.database import async_session_factory

    try:
        async with async_session_factory() as session:
            service = CostMatchService(session)
            run = await session.get(MatchRun, job["run_id"])
            if run is None:
                raise LookupError("match run not found")

            def _update(done: int, total: int) -> None:
                job["lines_done"] = done
                job["lines_total"] = total

            result = await service.run_web_verify(run, scope=scope, on_progress=_update)
            await session.commit()
        job["status"] = "done"
        job["result"] = WebVerifyResult(**result)
    except Exception as exc:  # noqa: BLE001 - the job row is where it lands
        logger.exception("web-verify job %s failed: %s", job["job_id"], exc)
        job["status"] = "failed"
        job["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if job["status"] == "running":
            # A cancelled task never reaches the except: mark it instead of
            # leaving a job that polls as "running" forever.
            job["status"] = "failed"
            job["error"] = "job interrupted"
        job["finished_at"] = datetime.now(UTC)
        if _ACTIVE_WV_JOBS.get(job["run_id"]) == job["job_id"]:
            _ACTIVE_WV_JOBS.pop(job["run_id"], None)

# ── Async bulk-confirm jobs ──────────────────────────────────────────────
#
# Same in-process handle pattern as the match jobs above, keyed by BOQ. A
# confirm-all writes a ruling for every pending suggestion - hundreds of
# sequential writes, minutes of server work. Bulk rulings mint learned
# corpus rows only on explicit ``learn_to_corpus`` opt-in; otherwise the
# learned layer grows only from deliberate per-line rulings. The sync
# ``/confirm`` endpoint stays for small selected-row scopes; confirm-all
# goes through here so the click outlives the request that made it. The
# rulings are durable rows either way - only the *handle* is volatile.
_CONFIRM_JOBS: dict[uuid.UUID, dict[str, Any]] = {}
_ACTIVE_CONFIRM_JOBS: dict[uuid.UUID, uuid.UUID] = {}


def _confirm_job_response(job: dict[str, Any]) -> BoqConfirmJobResponse:
    return BoqConfirmJobResponse(
        job_id=job["job_id"],
        boq_id=job["boq_id"],
        status=job["status"],
        started_at=job["started_at"],
        finished_at=job["finished_at"],
        result=job["result"],
        error=job["error"],
    )


def _confirm_prune_jobs() -> None:
    cutoff = datetime.now(UTC) - _JOB_TTL
    for job_id in [
        j
        for j, job in _CONFIRM_JOBS.items()
        if job["status"] != "running" and job["started_at"] < cutoff
    ]:
        job = _CONFIRM_JOBS.pop(job_id, None)
        if job and _ACTIVE_CONFIRM_JOBS.get(job["boq_id"]) == job_id:
            _ACTIVE_CONFIRM_JOBS.pop(job["boq_id"], None)


async def _run_confirm_job(
    job: dict[str, Any],
    position_ids: list[uuid.UUID] | None,
    decided_by: uuid.UUID | None,
    learn_to_corpus: bool,
) -> None:
    """Bulk-confirm on its own session, then commit.

    Same service and the same rulings as the sync endpoint; the task owns its
    session because there is no request dependency to commit for it.
    """
    from app.database import async_session_factory
    from app.modules.boq.models import BOQ

    try:
        async with async_session_factory() as session:
            boq = await session.get(BOQ, job["boq_id"])
            if boq is None:
                raise LookupError("BOQ not found")
            counts = await CostMatchService(session).confirm_boq_positions(
                boq,
                position_ids=position_ids,
                decided_by=decided_by,
                learn_to_corpus=learn_to_corpus,
            )
            await session.commit()
        job["status"] = "done"
        job["result"] = BoqConfirmResponse(boq_id=job["boq_id"], **counts)
    except Exception as exc:  # noqa: BLE001 - the job row is where it lands
        logger.exception("confirm job %s failed: %s", job["job_id"], exc)
        job["status"] = "failed"
        job["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if job["status"] == "running":
            # A cancelled task never reaches the except: mark it instead of
            # leaving a job that polls as "running" forever.
            job["status"] = "failed"
            job["error"] = "job interrupted"
        job["finished_at"] = datetime.now(UTC)
        if _ACTIVE_CONFIRM_JOBS.get(job["boq_id"]) == job["job_id"]:
            _ACTIVE_CONFIRM_JOBS.pop(job["boq_id"], None)
        if job.get("lock_token"):
            from app.modules.boq import bulk_lock

            bulk_lock.release(job["boq_id"], job["lock_token"])


# Registered at import time, like every other module's permission block: the
# loader imports this router during ``load_all`` (after the core permissions
# are in place) and the registry is never cleared afterwards.
#
# Reading a run is a viewer-level action. Submitting a batch and ruling on a
# line are not: a ruling is the human confirmation the whole workflow rests
# on, so it is gated at EDITOR rather than left open to anyone who can read
# the project.
permission_registry.register_module_permissions(
    "cost_match",
    {
        "cost_match.read": Role.VIEWER,
        "cost_match.run": Role.EDITOR,
        "cost_match.review": Role.EDITOR,
    },
)

_TIER_VALUES = set(TIERS)
_DECISION_STATE_VALUES = set(DECISION_STATES)


def _as_uuid(raw: str | None) -> uuid.UUID | None:
    """Parse an authenticated subject id into a UUID, or ``None``.

    Tokens carry the subject as a string. A deployment that issues a
    non-UUID subject must not crash the review endpoint; the missing
    attribution is then reported by ``cost_match.decision_has_reviewer``
    rather than swallowed.
    """
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        return None


async def _load_run_or_404(session, run_id: uuid.UUID) -> MatchRun:
    run = await session.get(MatchRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Match run not found")
    return run


async def _verify_run_access(session, run_id: uuid.UUID, user_id: str) -> MatchRun:
    run = await _load_run_or_404(session, run_id)
    await verify_project_access(run.project_id, user_id, session)
    return run


async def _verify_result_access(
    session,
    result_id: uuid.UUID,
    user_id: str,
) -> tuple[MatchRun, MatchResult]:
    """Load one result plus its run, with the project access check applied.

    The result carries its own ``project_id``, but the run is needed anyway to
    scope an override to the right cost base and to refuse rulings on a closed
    run, so both are resolved here once.
    """
    result = await session.get(MatchResult, result_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Match result not found")
    run = await _load_run_or_404(session, result.run_id)
    await verify_project_access(result.project_id, user_id, session)
    return run, result


def _validate_tier(tier: str | None) -> str | None:
    if tier and tier not in _TIER_VALUES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown tier '{tier}'; expected one of {', '.join(sorted(_TIER_VALUES))}",
        )
    return tier


def _validate_decision_state(state: str | None) -> str | None:
    if state and state not in _DECISION_STATE_VALUES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown decision state '{state}'; expected one of {', '.join(sorted(_DECISION_STATE_VALUES))}",
        )
    return state


@router.get("/cost-match/_health", include_in_schema=False)
async def module_health() -> dict[str, str]:
    return {
        "module": manifest.name,
        "version": manifest.version,
        "status": "healthy",
    }


@router.post(
    "/cost-match/_v2-reindex",
    include_in_schema=False,
    # Re-signs the whole shared corpus: install-wide, minutes of CPU. It had no auth at all.
    dependencies=[Depends(RequirePlatformAdmin())],
)
async def v2_reindex() -> dict[str, int | str]:
    """Re-sign the live corpus into the v2 index - refresh without restart."""
    from app.modules.cost_match import v2_adapter

    n = await v2_adapter.reload()
    return {"module": manifest.name, "v2_rows": n}


@router.get(
    "/bidders/",
    response_model=list[BidderOption],
    dependencies=[Depends(RequirePermission("cost_match.run"))],
)
async def list_bidders() -> list[BidderOption]:
    """Companies a match can be pinned to, with the tender offers each has on
    record - largest first. Exactly the companies the matcher can find: the
    list is counted from the same index the match runs on."""
    from app.modules.cost_match import v2_adapter

    return [BidderOption(**entry) for entry in v2_adapter.bidders()]


# ── Runs ─────────────────────────────────────────────────────────────────


@router.post(
    "/runs/",
    response_model=MatchRunResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequirePermission("cost_match.run"))],
)
async def create_run(
    data: MatchRunCreate,
    session: SessionDep,
    user_id: CurrentUserId,
) -> MatchRunResponse:
    """Match a pasted batch of descriptions against one cost base.

    Scored synchronously: a few hundred lines against a bounded candidate
    pool is a request, not a job, and the surveyor gets the queue back in the
    same round trip. Nothing is applied - every line comes back pending and
    waits for a person, whatever tier it landed in.
    """
    await verify_project_access(data.project_id, user_id, session)
    service = CostMatchService(session)
    run = await service.create_run(data, created_by=_as_uuid(user_id))
    # Prune once per run - it used to live inside bulk_create and re-sweep
    # the project's whole result history on every chunk insert.
    await service.result_repo.prune_superseded_results(data.project_id)
    return await service.run_response(run)


@router.post(
    "/boq/{boq_id}/run",
    response_model=BoqMatchRunResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequirePermission("cost_match.run"))],
)
async def run_boq_match(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    data: BoqMatchRunCreate | None = None,
) -> BoqMatchRunResponse:
    """The one-click path: match a whole BOQ and price its positions.

    Runs are created through the ordinary run pipeline in 500-line chunks and
    each suggestion is written back onto its position with the evidence tier
    as ``price_basis``. Lines with no offer stay unresolved - nothing is
    guessed. Reviewer rulings re-sync the position afterwards.
    """
    from app.modules.boq.models import BOQ

    boq = await session.get(BOQ, boq_id)
    if boq is None:
        raise HTTPException(status_code=404, detail="BOQ not found")
    await verify_project_access(boq.project_id, user_id, session)
    service = CostMatchService(session)
    from app.modules.boq import bulk_lock

    try:
        async with bulk_lock.hold(boq_id, "match"):
            return await service.run_boq_match(
                boq_id=boq_id, data=data or BoqMatchRunCreate(), created_by=_as_uuid(user_id)
            )
    except LookupError:
        raise HTTPException(status_code=404, detail="BOQ not found") from None
    except BoqLockedError:
        raise HTTPException(status_code=409, detail="BOQ is locked and cannot be repriced") from None
    except BidderPinError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from None


@router.post(
    "/boq/{boq_id}/run-async",
    response_model=BoqMatchJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(RequirePermission("cost_match.run"))],
)
async def run_boq_match_async(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    data: BoqMatchRunCreate | None = None,
) -> BoqMatchJobResponse:
    """The one-click path, off the request clock.

    Same pipeline as ``POST /boq/{id}/run`` but the match runs as a task, so
    a large bill no longer dies inside the proxy/browser timeout while the
    server keeps working.  Returns a job handle; poll
    ``GET /boq/{id}/run-jobs/{job_id}`` until ``status`` is ``done`` or
    ``failed``.  A second call while a job for this BOQ is already running
    returns that job - retrying a timed-out click can never stack two
    matches on the same positions.
    """
    from app.modules.boq.models import BOQ

    boq = await session.get(BOQ, boq_id)
    if boq is None:
        raise HTTPException(status_code=404, detail="BOQ not found")
    await verify_project_access(boq.project_id, user_id, session)
    if boq.is_locked:
        raise HTTPException(status_code=409, detail="BOQ is locked and cannot be repriced")
    if data is not None and data.bidder:
        # Refuse an unusable pin on the click, not minutes later inside the job.
        try:
            bidder_pin(data.bidder)
        except BidderPinError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from None

    _prune_jobs()
    active_id = _ACTIVE_BOQ_JOBS.get(boq_id)
    if active_id is not None and (job := _BOQ_JOBS.get(active_id)) is not None:
        return _job_response(job)
    # One bulk writer per bill (Batch A W3): held for the job's lifetime, released by the task.
    from app.modules.boq import bulk_lock

    try:
        _lock_token = bulk_lock.acquire(boq_id, "match")
    except bulk_lock.BillBusy as exc:
        raise bulk_lock.busy_http(exc) from None

    job_id = uuid.uuid4()
    job = {
        "job_id": job_id,
        "boq_id": boq_id,
        "project_id": boq.project_id,
        "status": "running",
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "lines_done": None,
        "lines_total": None,
        "result": None,
        "error": None,
        "lock_token": _lock_token,
    }
    _BOQ_JOBS[job_id] = job
    _ACTIVE_BOQ_JOBS[boq_id] = job_id
    # Durable mirror: the in-memory registry dies with the process, so a
    # poll after a restart used to 404 on a job that existed. The JobRun
    # row rides the request-session commit - durable before the task
    # starts - and the run lane refreshes it on every chunk commit.
    from app.core.job_run import JobRun

    session.add(
        JobRun(
            id=job_id,
            kind="cost_match.boq_run",
            status="started",
            progress_percent=0,
            payload_jsonb={
                "boq_id": str(boq_id),
                "project_id": str(boq.project_id),
                "data": (data or BoqMatchRunCreate()).model_dump(mode="json"),
            },
            started_at=job["started_at"],
        )
    )
    task = asyncio.create_task(
        _run_boq_match_job(job, data or BoqMatchRunCreate(), _as_uuid(user_id))
    )
    # Keep a reference - an unreferenced task may be garbage-collected.
    _JOB_TASKS.add(task)
    task.add_done_callback(_JOB_TASKS.discard)
    return _job_response(job)


@router.get(
    "/boq/{boq_id}/run-jobs/active",
    response_model=BoqMatchJobResponse,
)
async def get_active_boq_match_job(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> BoqMatchJobResponse:
    """The currently running job for this BOQ, if any.

    Lets a page that was reloaded mid-run re-attach its progress instead of
    asking the user to guess whether the click they made before the reload
    is still working.  404 when nothing is running - same posture as any
    other invisible object.
    """
    job_id = _ACTIVE_BOQ_JOBS.get(boq_id)
    job = _BOQ_JOBS.get(job_id) if job_id is not None else None
    if job is None:
        raise HTTPException(status_code=404, detail="No active match job")
    await verify_project_access(job["project_id"], user_id, session)
    return _job_response(job)


@router.get(
    "/boq/{boq_id}/run-jobs/{job_id}",
    response_model=BoqMatchJobResponse,
)
async def get_boq_match_job(
    boq_id: uuid.UUID,
    job_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> BoqMatchJobResponse:
    """Poll one async BOQ match job.

    404 for an unknown or expired job - same as any object the caller cannot
    see. The in-memory registry dies with the process, so on a memory miss we
    fall back to the durable ``oe_job_run`` mirror: a 'started' row whose job
    is not in memory can only mean the owning process died mid-run - answered
    honestly as ``failed: interrupted by app restart`` (and written back so
    the row stops looking live), never a phantom 404.
    """
    job = _BOQ_JOBS.get(job_id)
    if job is not None and job["boq_id"] == boq_id:
        await verify_project_access(job["project_id"], user_id, session)
        return _job_response(job)
    from app.core.job_run import JobRun

    row = await session.get(JobRun, job_id)
    payload = (row.payload_jsonb or {}) if row is not None else {}
    if (
        row is None
        or row.kind != "cost_match.boq_run"
        or payload.get("boq_id") != str(boq_id)
        or not payload.get("project_id")
    ):
        raise HTTPException(status_code=404, detail="Match job not found")
    await verify_project_access(uuid.UUID(payload["project_id"]), user_id, session)
    res = row.result_jsonb or {}
    if row.status == "started":
        row.status = "failed"
        row.completed_at = datetime.now(UTC)
        row.error_jsonb = {
            "type": "InterruptedError",
            "message": "match job interrupted by app restart",
        }
        await session.flush()
    result_obj = res.get("result")
    return BoqMatchJobResponse(
        job_id=job_id,
        boq_id=boq_id,
        status={
            "success": "done",
            "started": "failed",
        }.get(row.status, "failed"),
        started_at=row.started_at or row.created_at,
        finished_at=row.completed_at,
        lines_done=res.get("lines_done"),
        lines_total=res.get("lines_total"),
        result=(
            BoqMatchRunResponse.model_validate(result_obj) if result_obj else None
        ),
        error=(
            (row.error_jsonb or {}).get("message") if row.error_jsonb else None
        ),
    )


# Shows other sessions' running SQL text: platform administrators only (it had no auth).
@router.get("/telemetry", dependencies=[Depends(RequirePlatformAdmin())])
async def get_matcher_telemetry(session: SessionDep) -> dict[str, Any]:
    """Live matcher & PostgreSQL telemetry for diagnosing event-loop or DB stalls."""
    import time as _t_tel
    from pathlib import Path as _PTel
    from sqlalchemy import text as _sql_tel

    t0 = _t_tel.perf_counter()
    await asyncio.sleep(0)
    loop_lag_ms = round((_t_tel.perf_counter() - t0) * 1000, 2)

    pg_rows = (
        await session.execute(
            _sql_tel(
                "SELECT pid, state, extract(epoch from (now() - query_start)) AS age_s, left(query, 120) AS q "
                "FROM pg_stat_activity WHERE datname = current_database() AND state != 'idle' ORDER BY age_s DESC"
            )
        )
    ).mappings().all()

    import os as _os_tel

    _tel_root = _PTel(
        _os_tel.environ.get("OE_DATA_DIR")
        or (_PTel(__file__).resolve().parents[4].parent / "erp-data")
    )
    log_path = _tel_root / "matcher-telemetry.log"
    recent_logs: list[str] = []
    if log_path.exists():
        recent_logs = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]

    from app.modules.cost_match import v2_pool as _v2_pool_tel

    return {
        "event_loop_lag_ms": loop_lag_ms,
        # BUGHUNT F21: a dead pool used to be invisible ("coherent" while every match ran
        # in-process); up / broken (retry in N s) / idle, failure count, last error.
        "v2_pool": _v2_pool_tel.pool_state(),
        "active_boq_jobs": [
            {
                "job_id": str(j["job_id"]),
                "boq_id": str(j["boq_id"]),
                "status": j["status"],
                "lines_done": j.get("lines_done"),
                "lines_total": j.get("lines_total"),
                "started_at": j["started_at"].isoformat() if j.get("started_at") else None,
            }
            for j in _BOQ_JOBS.values()
            if j.get("status") == "running"
        ],
        "active_pg_queries": [dict(r) for r in pg_rows],
        "recent_telemetry_log": recent_logs,
    }


@router.post(
    "/boq/{boq_id}/confirm",
    response_model=BoqConfirmResponse,
    dependencies=[Depends(RequirePermission("cost_match.review"))],
)
async def confirm_boq_positions(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    data: BoqConfirmRequest | None = None,
) -> BoqConfirmResponse:
    """Bulk-confirm the machine's priced suggestions on a bill.

    The grid's "confirm selected / confirm all" path. A suggestion written by
    a match run stays a suggestion until a person rules on it - this applies
    the ``confirmed`` ruling through the same per-line decision flow the
    review queue uses, so every bulk confirmation lands in the append-only
    decision history with the reviewer attributed and the position marked
    ``corpus_confirmed``.  Rows already ruled, never suggested, or without a
    match result are skipped, never guessed at.

    Bulk rulings mint learned corpus rows ONLY on explicit opt-in:
    ``learn_to_corpus=true`` declares every ratified/adopted rate durable
    operator evidence (minted deduped, tombstone-checked, signed through
    the shared writer). Default off - one click may not silently
    manufacture corpus authority. Deliberate per-line rulings (review
    queue confirm / override) always learn.
    """
    from app.modules.boq.models import BOQ

    boq = await session.get(BOQ, boq_id)
    if boq is None:
        raise HTTPException(status_code=404, detail="BOQ not found")
    await verify_project_access(boq.project_id, user_id, session)
    if boq.is_locked:
        raise HTTPException(
            status_code=409, detail="BOQ is locked and cannot take new rulings"
        )
    service = CostMatchService(session)
    from app.modules.boq import bulk_lock

    async with bulk_lock.hold(boq_id, "confirm"):
        counts = await service.confirm_boq_positions(
            boq,
            position_ids=data.position_ids if data else None,
            decided_by=_as_uuid(user_id),
            learn_to_corpus=data.learn_to_corpus if data else False,
        )
    return BoqConfirmResponse(boq_id=boq_id, **counts)


@router.post(
    "/boq/{boq_id}/confirm-async",
    response_model=BoqConfirmJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(RequirePermission("cost_match.review"))],
)
async def confirm_boq_positions_async(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    data: BoqConfirmRequest | None = None,
) -> BoqConfirmJobResponse:
    """Bulk-confirm, off the request clock.

    Same rulings as ``POST /boq/{id}/confirm`` but the work runs as a task, so
    a confirm-all on a large bill no longer dies inside the client timeout
    while the server keeps writing.  Returns a job handle; poll
    ``GET /boq/{id}/confirm-jobs/{job_id}`` until ``status`` is ``done`` or
    ``failed``.  A second call while a job for this BOQ is already running
    returns that job - retrying a timed-out click can never stack two
    confirm passes on the same pending results.
    """
    from app.modules.boq.models import BOQ

    boq = await session.get(BOQ, boq_id)
    if boq is None:
        raise HTTPException(status_code=404, detail="BOQ not found")
    await verify_project_access(boq.project_id, user_id, session)
    if boq.is_locked:
        raise HTTPException(
            status_code=409, detail="BOQ is locked and cannot take new rulings"
        )

    _confirm_prune_jobs()
    active_id = _ACTIVE_CONFIRM_JOBS.get(boq_id)
    if active_id is not None and (job := _CONFIRM_JOBS.get(active_id)) is not None:
        return _confirm_job_response(job)
    # One bulk writer per bill (Batch A W3): held for the job's lifetime, released by the task.
    from app.modules.boq import bulk_lock

    try:
        _lock_token = bulk_lock.acquire(boq_id, "confirm")
    except bulk_lock.BillBusy as exc:
        raise bulk_lock.busy_http(exc) from None

    job_id = uuid.uuid4()
    job = {
        "job_id": job_id,
        "boq_id": boq_id,
        "project_id": boq.project_id,
        "status": "running",
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "result": None,
        "error": None,
        "lock_token": _lock_token,
    }
    _CONFIRM_JOBS[job_id] = job
    _ACTIVE_CONFIRM_JOBS[boq_id] = job_id
    task = asyncio.create_task(
        _run_confirm_job(
            job,
            data.position_ids if data else None,
            _as_uuid(user_id),
            data.learn_to_corpus if data else False,
        )
    )
    # Keep a reference - an unreferenced task may be garbage-collected.
    _JOB_TASKS.add(task)
    task.add_done_callback(_JOB_TASKS.discard)
    return _confirm_job_response(job)


@router.get(
    "/boq/{boq_id}/confirm-jobs/active",
    response_model=BoqConfirmJobResponse,
)
async def get_active_confirm_job(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> BoqConfirmJobResponse:
    """The currently running confirm job for this BOQ, if any.

    Lets a page that was reloaded mid-confirm re-attach instead of showing
    yesterday's pending counts while the server is still writing rulings.
    404 when nothing is running - same posture as any invisible object.
    """
    job_id = _ACTIVE_CONFIRM_JOBS.get(boq_id)
    job = _CONFIRM_JOBS.get(job_id) if job_id is not None else None
    if job is None:
        raise HTTPException(status_code=404, detail="No active confirm job")
    await verify_project_access(job["project_id"], user_id, session)
    return _confirm_job_response(job)


@router.get(
    "/boq/{boq_id}/confirm-jobs/{job_id}",
    response_model=BoqConfirmJobResponse,
)
async def get_confirm_job(
    boq_id: uuid.UUID,
    job_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> BoqConfirmJobResponse:
    """Poll one async bulk-confirm job.

    404 for an unknown or expired job - same as any object the caller cannot
    see, and what a restart mid-confirm looks like from the client's side.
    The rulings themselves are durable rows regardless.
    """
    job = _CONFIRM_JOBS.get(job_id)
    if job is None or job["boq_id"] != boq_id:
        raise HTTPException(status_code=404, detail="Confirm job not found")
    await verify_project_access(job["project_id"], user_id, session)
    return _confirm_job_response(job)


@router.get("/runs/", response_model=list[MatchRunResponse])
async def list_runs(
    session: SessionDep,
    user_id: CurrentUserId,
    project_id: uuid.UUID = Query(...),
    run_status: str | None = Query(default=None, alias="status"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[MatchRunResponse]:
    """Match runs on one project, newest first, each with its live counts.

    The counts come from one grouped query over every listed run's results,
    not from stored columns, so the queue badge on the list can never
    disagree with the queue itself.
    """
    await verify_project_access(project_id, user_id, session)
    service = CostMatchService(session)
    runs = await service.run_repo.list_for_project(
        project_id,
        status=run_status,
        offset=offset,
        limit=limit,
    )
    counts = await service.counts_for_runs([run.id for run in runs])
    responses: list[MatchRunResponse] = []
    for run in runs:
        response = MatchRunResponse.model_validate(run)
        if run.id in counts:
            response.counts = counts[run.id]
        responses.append(response)
    return responses


@router.get("/runs/{run_id}", response_model=MatchRunResponse)
async def get_run(
    run_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> MatchRunResponse:
    run = await _verify_run_access(session, run_id, user_id)
    service = CostMatchService(session)
    return await service.run_response(run)


@router.patch(
    "/runs/{run_id}",
    response_model=MatchRunResponse,
    dependencies=[Depends(RequirePermission("cost_match.review"))],
)
async def update_run(
    run_id: uuid.UUID,
    data: MatchRunUpdate,
    session: SessionDep,
    user_id: CurrentUserId,
) -> MatchRunResponse:
    """Rename a run, re-label its source, or open and close its review.

    Closing is how the surveyor says the pricing is settled: a closed run
    refuses further rulings until it is re-opened, so a late edit cannot move
    a bill that has already been quoted from.
    """
    run = await _verify_run_access(session, run_id, user_id)
    service = CostMatchService(session)
    run = await service.update_run(run, data)
    return await service.run_response(run)


@router.delete(
    "/runs/{run_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(RequirePermission("cost_match.run"))],
)
async def delete_run(
    run_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> None:
    """Delete a run with its results and their whole ruling history."""
    await _verify_run_access(session, run_id, user_id)
    service = CostMatchService(session)
    await service.run_repo.delete(run_id)


@router.get("/runs/{run_id}/results", response_model=MatchResultPage)
async def list_run_results(
    run_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    tier: str | None = Query(default=None),
    decision_state: str | None = Query(default=None),
    locale: str = Query(default="en"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> MatchResultPage:
    """One page of a run's results in submission order.

    Filterable by tier and by decision state, which together are how the
    review screens slice the same run: "show me the exact ones", "show me
    what I have already overridden".
    """
    run = await _verify_run_access(session, run_id, user_id)
    _validate_tier(tier)
    _validate_decision_state(decision_state)
    service = CostMatchService(session)
    total = await service.result_repo.count_for_run(
        run.id,
        tier=tier,
        decision_state=decision_state,
    )
    items = await service.result_repo.list_for_run(
        run.id,
        tier=tier,
        decision_state=decision_state,
        offset=offset,
        limit=limit,
    )
    estimates = await service.estimates_for_results(items)
    context = await service.positions_context(run, items)
    page_items = [
        service.result_response(
            item,
            locale=locale,
            web_estimate=estimates.get(
                estimate_signature(item.source_description, item.source_unit)
            ),
        )
        for item in items
    ]
    for response, item in zip(page_items, items, strict=True):
        ctx = context.get(item.id)
        if ctx is not None:
            response.position_id, response.position_ordinal = ctx
    return MatchResultPage(
        run_id=run.id,
        total=total,
        offset=offset,
        limit=limit,
        items=page_items,
    )


@router.get("/runs/{run_id}/review-queue", response_model=MatchResultPage)
async def list_review_queue(
    run_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    locale: str = Query(default="en"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> MatchResultPage:
    """The lines that still need a person before anything can be priced.

    The queue is the ``needs_review`` and ``unmatched`` tiers that nobody has
    ruled on yet - the two where the machine is explicitly not claiming an
    answer. Confident and exact lines still require confirmation before they
    are adopted, but they belong in the bulk-review lists, not here; ask for
    them with ``/results?decision_state=pending``.

    A row also leaves once its line has a rate, whatever path wrote it - a
    priced line needs no ruling, so ``pending_queue`` drops results whose
    position is already settled while keeping the rows themselves intact.
    """
    run = await _verify_run_access(session, run_id, user_id)
    service = CostMatchService(session)
    total, items = await service.pending_queue(run, offset=offset, limit=limit)
    estimates = await service.estimates_for_results(items)
    context = await service.positions_context(run, items)
    page_items = [
        service.result_response(
            item,
            locale=locale,
            web_estimate=estimates.get(
                estimate_signature(item.source_description, item.source_unit)
            ),
        )
        for item in items
    ]
    for response, item in zip(page_items, items, strict=True):
        ctx = context.get(item.id)
        if ctx is not None:
            response.position_id, response.position_ordinal = ctx
    return MatchResultPage(
        run_id=run.id,
        total=total,
        offset=offset,
        limit=limit,
        items=page_items,
    )


# ── Web-verify ────────────────────────────────────────────────────────────


@router.post(
    "/runs/{run_id}/web-verify",
    response_model=WebVerifyJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(RequirePermission("cost_match.review"))],
)
async def start_web_verify(
    run_id: uuid.UUID,
    data: WebVerifyRequest,
    session: SessionDep,
    user_id: CurrentUserId,
) -> WebVerifyJobResponse:
    """Extract AI market estimates for a run's lines, as a background job.

    One call per unique line; the caller polls the returned job for
    ``lines_done / lines_total`` progress. The estimates are advisory
    records - applying one is still a ``manual`` ruling by a person.
    A repeat start while a job for the run is running returns that job.
    """
    run = await _verify_run_access(session, run_id, user_id)
    from app.config import get_settings

    s = get_settings()
    configured = (
        bool(s.web_verify_key and s.web_verify_gemini_model)
        if s.web_verify_provider == "gemini"
        else bool(s.web_verify_url and s.web_verify_model)
    )
    if not configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Web-verify is not configured (OE_WEB_VERIFY_* for the chosen provider)",
        )
    _wv_prune_jobs()
    existing_id = _ACTIVE_WV_JOBS.get(run.id)
    if existing_id is not None and existing_id in _WV_JOBS:
        return _wv_job_response(_WV_JOBS[existing_id])
    job: dict[str, Any] = {
        "job_id": uuid.uuid4(),
        "run_id": run.id,
        "status": "running",
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "lines_done": None,
        "lines_total": None,
        "result": None,
        "error": None,
    }
    _WV_JOBS[job["job_id"]] = job
    _ACTIVE_WV_JOBS[run.id] = job["job_id"]
    task = asyncio.create_task(_run_web_verify_job(job, data.scope))
    _JOB_TASKS.add(task)
    task.add_done_callback(_JOB_TASKS.discard)
    return _wv_job_response(job)


@router.get("/runs/{run_id}/web-verify-jobs/active", response_model=WebVerifyJobResponse)
async def get_active_web_verify_job(
    run_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> WebVerifyJobResponse:
    """The running verify job for this run, or 404 when nothing is running."""
    run = await _verify_run_access(session, run_id, user_id)
    job_id = _ACTIVE_WV_JOBS.get(run.id)
    if job_id is None or job_id not in _WV_JOBS:
        raise HTTPException(status_code=404, detail="No web-verify job is running for this run")
    return _wv_job_response(_WV_JOBS[job_id])


@router.get("/runs/{run_id}/web-verify-jobs/{job_id}", response_model=WebVerifyJobResponse)
async def get_web_verify_job(
    run_id: uuid.UUID,
    job_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> WebVerifyJobResponse:
    """One verify job's state, for the poller the button drives."""
    run = await _verify_run_access(session, run_id, user_id)
    job = _WV_JOBS.get(job_id)
    if job is None or job["run_id"] != run.id:
        raise HTTPException(status_code=404, detail="Web-verify job not found")
    return _wv_job_response(job)


@router.post("/runs/{run_id}/validate", response_model=CostMatchValidationReport)
async def validate_run(
    run_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    locale: str = Query(default=""),
) -> CostMatchValidationReport:
    """Run the ``cost_match`` rule set over a whole run.

    Both scopes at once: what the batch shows as a batch (rates adopted in
    two currencies, one scope priced two ways, how much queue is left) and
    every line's own findings folded in.
    """
    run = await _verify_run_access(session, run_id, user_id)
    service = CostMatchService(session)
    return await service.validate_run(run, locale=locale)


# ── Results ──────────────────────────────────────────────────────────────


@router.get("/results/{result_id}", response_model=MatchResultResponse)
async def get_result(
    result_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    locale: str = Query(default="en"),
) -> MatchResultResponse:
    """One line with its suggestion, its runners-up and its ruling history."""
    run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    loaded = await service.result_repo.get_with_decisions(result.id)
    if loaded is None:
        raise HTTPException(status_code=404, detail="Match result not found")
    estimates = await service.estimates_for_results([loaded])
    response = service.result_response(
        loaded,
        locale=locale,
        web_estimate=estimates.get(
            estimate_signature(loaded.source_description, loaded.source_unit)
        ),
    )
    ctx = (await service.positions_context(run, [loaded])).get(loaded.id)
    if ctx is not None:
        response.position_id, response.position_ordinal = ctx
    return response


@router.get("/results/{result_id}/semantic-links", response_model=list[dict[str, str]])
async def preview_semantic_links(
    result_id: uuid.UUID,
    cost_item_id: str,
    session: SessionDep,
    user_id: CurrentUserId,
) -> list[dict[str, str]]:
    """Show role-by-role evidence for a priced alternative before deciding."""
    run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    try:
        return await service.links_for_item(run, result, cost_item_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Cost item not found in this run's cost base") from exc


@router.post(
    "/results/{result_id}/decision",
    response_model=MatchDecisionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequirePermission("cost_match.review"))],
)
async def decide_result(
    result_id: uuid.UUID,
    data: MatchDecisionCreate,
    session: SessionDep,
    user_id: CurrentUserId,
) -> MatchDecisionResponse:
    """Confirm, override or reject one suggested match.

    This is the only way a suggestion becomes something the project uses.
    The ruling is appended to the line's history rather than replacing it, so
    a change of mind stays visible, and it records who ruled and what the
    machine was showing at that moment.
    """
    run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    try:
        decision = await service.record_decision(
            run,
            result,
            data,
            decided_by=_as_uuid(user_id),
        )
    except RunClosedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except NoSuggestionToConfirmError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except DecisionPayloadError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except LookupError as exc:
        # Same IDOR rationale as everywhere else: an id the caller may not use
        # is a 404, never a 403 and never a 422.
        raise HTTPException(status_code=404, detail="Cost item not found in this run's cost base") from exc
    return MatchDecisionResponse.model_validate(decision)


@router.post(
    "/results/{result_id}/promote-operator-price",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequireRole("admin"))],
)
async def promote_operator_price(
    result_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> dict[str, Any]:
    """Promote this line's manual ruling price into the corpus.

    The explicit counterpart of the v64 write-freeze: an admin declares a
    typed price to be corpus evidence — written as an ``operator_pricelist``
    row with full provenance (decision, run, promoter). Guards: real work
    text, real non-% unit, positive rate, tombstone honour, idempotent.
    """
    run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    try:
        return await service.promote_operator_price(
            run, result, decided_by=_as_uuid(user_id)
        )
    except DecisionPayloadError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


# ── The bill-level review hub ────────────────────────────────────────────────


@router.get("/bills/", response_model=list[BillSummary])
async def list_bills(
    session: SessionDep,
    user_id: CurrentUserId,
    project_id: uuid.UUID = Query(...),
) -> list[BillSummary]:
    """One review card per bill, however many runs priced against it.

    A BOQ match fans out into a run per cost base per chunk; the card list
    groups them back by the bill they priced, so the hub shows one entry per
    bill holding the count of positions still without a rate.
    """
    await verify_project_access(project_id, user_id, session)
    service = CostMatchService(session)
    return await service.list_bills(project_id)


@router.get("/bills/{boq_id}/queue", response_model=BillQueueResponse)
async def bill_queue(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    locale: str = Query(default=""),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
) -> BillQueueResponse:
    """Every unpriced position of the bill, merged across all bases.

    One row per line: the strongest open offer from whichever base produced
    it, ready for the same confirm/override/reject rulings a run-scoped
    queue accepts.
    """
    from sqlalchemy import select

    from app.modules.boq.models import BOQ

    # Header read only (hunt 2026-11-23): session.get(BOQ) pulled every position + markup
    # through the selectin relationships just to read project_id.
    project_id = (await session.execute(select(BOQ.project_id).where(BOQ.id == boq_id))).scalar()
    if project_id is None:
        raise HTTPException(status_code=404, detail="BOQ not found")
    await verify_project_access(project_id, user_id, session)
    service = CostMatchService(session)
    return await service.bill_queue(boq_id, locale=locale, offset=offset, limit=limit)


@router.get("/bills/{boq_id}/duplicate-groups", response_model=list[DuplicateGroup])
async def bill_duplicate_groups(
    boq_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> list[DuplicateGroup]:
    """The bill's repeated lines, clustered by how safely they share a price.

    ``identical`` clusters are the same ask twice - one ruling legitimately
    prices every member. ``similar`` clusters share the canonical signature
    under different wording. ``variant`` clusters share object and
    operations but differ in spec or vocabulary - the template family the
    reviewer picks lines out of by hand. Detection only; nothing writes a
    rate here.
    """
    from sqlalchemy import select

    from app.modules.boq.models import BOQ

    project_id = (await session.execute(select(BOQ.project_id).where(BOQ.id == boq_id))).scalar()
    if project_id is None:
        raise HTTPException(status_code=404, detail="BOQ not found")
    await verify_project_access(project_id, user_id, session)
    service = CostMatchService(session)
    return await service.duplicate_groups(boq_id)


@router.post(
    "/results/{result_id}/criteria-search",
    response_model=CriteriaSearchResponse,
    dependencies=[Depends(RequirePermission("cost_match.review"))],
)
async def criteria_search(
    result_id: uuid.UUID,
    data: CriteriaSearchRequest,
    session: SessionDep,
    user_id: CurrentUserId,
) -> CriteriaSearchResponse:
    """Re-search the whole corpus under the roles the reviewer confirmed.

    Each role ruled "same" becomes a hard constraint on the corpus row's
    canonical work; scoring then ranks the survivors by how well they answer
    the line. The search itself is logged as a review event so the pass can
    be replayed - which constraints were applied and what came back.
    """
    _run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    return await service.criteria_search(result, data, actor=_as_uuid(user_id))


@router.post(
    "/results/{result_id}/events",
    response_model=ReviewEventResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RequirePermission("cost_match.review"))],
)
async def record_review_event(
    result_id: uuid.UUID,
    data: ReviewEventCreate,
    session: SessionDep,
    user_id: CurrentUserId,
) -> ReviewEventResponse:
    """Persist one review-hub interaction (a semantic verdict click).

    Criteria-search events are recorded by the search endpoint itself -
    trusting the client to report what it was shown would let the log lie.
    """
    _run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    event = await service.record_review_event(
        result, event_type=data.event_type, payload=data.payload,
        actor=_as_uuid(user_id),
    )
    return ReviewEventResponse.model_validate(event)


@router.get("/results/{result_id}/events", response_model=list[ReviewEventResponse])
async def list_review_events(
    result_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> list[ReviewEventResponse]:
    """The ordered interaction trail for one line - verdicts, searches, picks."""
    _run, _result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    return [
        ReviewEventResponse.model_validate(event)
        for event in await service.list_review_events(result_id)
    ]


@router.get(
    "/results/{result_id}/decisions",
    response_model=list[MatchDecisionResponse],
)
async def list_result_decisions(
    result_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
) -> list[MatchDecisionResponse]:
    """The full, ordered ruling history of one line."""
    _run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    loaded = await service.result_repo.get_with_decisions(result.id)
    if loaded is None:
        raise HTTPException(status_code=404, detail="Match result not found")
    return [MatchDecisionResponse.model_validate(d) for d in loaded.decisions]


@router.post("/results/{result_id}/validate", response_model=CostMatchValidationReport)
async def validate_result(
    result_id: uuid.UUID,
    session: SessionDep,
    user_id: CurrentUserId,
    locale: str = Query(default=""),
) -> CostMatchValidationReport:
    """Run the result-scope ``cost_match`` rules over one line."""
    _run, result = await _verify_result_access(session, result_id, user_id)
    service = CostMatchService(session)
    loaded = await service.result_repo.get_with_decisions(result.id)
    if loaded is None:
        raise HTTPException(status_code=404, detail="Match result not found")
    return await service.validate_result(loaded, locale=locale)
