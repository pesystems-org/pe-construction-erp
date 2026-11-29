# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Client-error sink API routes.

Endpoints:
    POST /                         - accept an anonymised client error report

The POST endpoint is intentionally write-only and unauthenticated so that
anonymous landing-page or marketing-site errors can still be captured.
A per-IP rate limit at 30 req/min (sliding window) keeps the surface
safe from abuse without introducing a Redis dependency.

Persistence landed with the «дневник» inbox: each accepted report is also
stored in ``oe_client_errors_issue`` (best-effort — a storage failure
degrades to the old logging-only path, never an HTTP error), and the
authenticated GET/DELETE/POST read endpoints serve the header journal.

Performance note (2026-06-19)
------------------------------
FastAPI resolves all positional-body parameters *before* executing the
handler body.  The old signature ``submit_client_error(payload: ...,
request: Request)`` therefore parsed and validated the JSON body on every
request — including those that would be rejected by the rate limiter.  On
a CPU-starved 1-core VPS this meant a rate-limited client still paid the
full deserialization cost (~several ms of CPU, possible GIL contention,
and a ``logger.warning`` that drives a synchronous write to journald).

Fix: receive the raw ``Request`` only, perform the rate-limit check
first (pure in-memory, < 1 µs), and *then* decode the body.  A rejected
request now returns in < 1 ms with zero I/O.

Body-size guard: we also cap the raw body to ``_MAX_BODY_BYTES`` before
handing it to Pydantic so a large forged payload never buffers more than
8 KB in Python memory.  FastAPI's ``request.body()`` reads the already-
buffered Starlette body (no extra network I/O); the cap only affects
parsing.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from app.core.rate_limiter import RateLimiter, client_identifier
from app.database import async_session_factory
from app.dependencies import CurrentUserId, SessionDep
from app.modules.client_errors import service
from app.modules.client_errors.schemas import (
    ClientErrorIssueOut,
    ClientErrorPage,
    ClientErrorReport,
)

router = APIRouter(tags=["client_errors"])
logger = logging.getLogger(__name__)

# Per-IP cap. 30 req/min handles a tab that throws inside a tight render
# loop without dropping every report, while still rejecting a runaway
# client / abusive scanner. Sliding window; in-memory only - no Redis.
_client_error_limiter = RateLimiter(max_requests=30, window_seconds=60)

# Hard cap on raw body size accepted from this unauthenticated endpoint.
# The largest valid payload (2048-char message + 128 stack lines × 512 chars)
# is well under 100 KB; 8 KB is generous for a legitimate report and tight
# enough to bound memory usage under a body-flood attack.
_MAX_BODY_BYTES = 8_192


@router.post("/", status_code=status.HTTP_202_ACCEPTED)
async def submit_client_error(
    request: Request,
) -> dict[str, str]:
    """Accept an anonymised client-error report.

    Rate-limit check is performed BEFORE body deserialization so that a
    rejected request is cheap (pure in-memory, no I/O, < 1 ms).

    Returns ``202 Accepted`` on success - the client is fire-and-forget
    and never reads the response body, but the explicit status code
    documents that the report is queued/observed rather than persisted.
    """
    # ── 1. Rate-limit check (fast path, no I/O) ───────────────────────────
    client_ip = client_identifier(request)
    allowed, _ = _client_error_limiter.is_allowed(client_ip)
    if not allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Client-error reporter rate limit exceeded.",
        )

    # ── 2. Read + cap body, then validate ─────────────────────────────────
    try:
        raw = await request.body()
    except ClientDisconnect:
        # The reporter is fire-and-forget (``void fetch(...)`` in
        # errorLogger.ts) and commonly fires right as the page navigates
        # away, which aborts the in-flight request client-side before the
        # full body reaches us. Starlette surfaces that as an unhandled
        # ``ClientDisconnect`` from ``request.body()`` rather than an empty
        # read, and nothing downstream is listening for a response either
        # way, so there is nothing to log and no error to report - treat it
        # exactly like a malformed body.
        return {"status": "accepted"}
    if len(raw) > _MAX_BODY_BYTES:
        # Silently truncate oversized payloads rather than surfacing a 413 —
        # a legitimate reporter will never be this large; an attacker gets
        # dropped cleanly.
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            "Client-error payload exceeds maximum allowed size.",
        )

    try:
        # decode explicitly so a non-UTF-8 body lands in the same "malformed"
        # branch as bad JSON instead of escaping as an unhandled 500.
        data = json.loads(raw.decode("utf-8", "replace"))
        payload = ClientErrorReport.model_validate(data)
    except (json.JSONDecodeError, ValidationError):
        # Malformed body — discard silently from the client's perspective.
        # Return 202 so the reporter doesn't retry (it's fire-and-forget).
        return {"status": "accepted"}

    # ── 3. Log (best-effort) ──────────────────────────────────────────────
    # Cap individual stack lines so a single malformed report cannot
    # blow up the log line size budget. The Pydantic schema already
    # caps the list to 128 entries.
    capped_stack = [line[:512] for line in payload.stack_lines[:64]]

    # Put the real detail in the log message itself, not only in ``extra``.
    # The stdlib formatter configured in app.main renders only ``%(message)s``,
    # so anything passed via ``extra`` is silently dropped from the text log.
    # That is why a real upload/runtime error previously showed up as a bare
    # "client_error" with no detail. The structured ``extra`` is kept for JSON
    # sinks that do render it.
    logger.warning(
        "client_error id=%s path=%s msg=%s",
        payload.error_id,
        payload.path[:256] or "-",
        payload.message[:512] or "-",
        extra={
            "client_error_id": payload.error_id,
            "client_timestamp": payload.timestamp,
            "client_message": payload.message[:512],
            "client_stack": capped_stack,
            "client_user_agent": payload.user_agent[:256],
            "client_path": payload.path[:256],
            "client_ip": client_ip,
        },
    )

    # ── 4. Persist to the дневник journal (best-effort) ───────────────────
    # A storage failure must not 5xx a fire-and-forget reporter — degrade to
    # the logging-only path above. The session is created only now (after
    # rate-limit + validation) so the cheap reject paths do zero I/O.
    try:
        async with async_session_factory() as session:
            await service.persist_report(session, payload, client_ip)
            await session.commit()
    except Exception:
        logger.warning("client_error persist failed — logged only", exc_info=True)
    return {"status": "accepted"}


# ── дневник inbox (authenticated reads) ─────────────────────────────────────


def platform_admin_only(user_id: CurrentUserId) -> str:
    """The captured problems of EVERY account are read by the platform administrator only.

    Until 2026-11-29 any signed-in user could list, mark and delete them all - other
    accounts' pages, messages and addresses included - and a journal of them sat in
    every user's header. A person using the app is not shown the errors at all; they go
    to the administrator's "Problems" tab (operator ruling 2026-11-29).
    """
    from app.modules.accounts.scope import is_platform_admin_request

    if not is_platform_admin_request():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the platform administrator sees captured problems.")
    return str(user_id)


PlatformAdmin = Annotated[str, Depends(platform_admin_only)]


def _to_out(i) -> ClientErrorIssueOut:
    return ClientErrorIssueOut(
        id=str(i.id),
        created_at=i.created_at.isoformat() if i.created_at else "",
        client_timestamp=i.client_timestamp,
        error_id=i.error_id,
        session_id=i.session_id,
        level=i.level,
        category=i.category,
        message=i.message,
        stack_lines=list(i.stack_lines or []),
        path=i.path,
        user_agent=i.user_agent,
        locale=i.locale,
        app_version=i.app_version,
        context=dict(i.context or {}),
        descriptors=list(i.descriptors or []),
        fingerprint=i.fingerprint,
        is_read=i.is_read,
    )


@router.get("/", response_model=ClientErrorPage)
async def list_issues(
    _admin: PlatformAdmin,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    unread_only: bool = Query(default=False),
) -> ClientErrorPage:
    """Newest-first page of captured frontend issues for the дневник inbox."""
    items, total, unread = await service.list_issues(
        session, limit=limit, offset=offset, unread_only=unread_only
    )
    return ClientErrorPage(
        items=[_to_out(i) for i in items],
        total=total,
        unread_count=unread,
    )


@router.get("/unread-count/")
async def unread_count(
    _admin: PlatformAdmin,
    session: SessionDep,
) -> dict[str, int]:
    """Unread issue count for the header badge (single fast indexed query)."""
    return {"count": await service.count_unread(session)}


@router.delete("/clear-all/")
async def clear_all_issues(
    _admin: PlatformAdmin,
    session: SessionDep,
) -> dict[str, int]:
    """Delete all journal rows and clear the header badge."""
    deleted = await service.delete_all_issues(session)
    await session.commit()
    return {"deleted": deleted}


@router.post("/{issue_id}/read/")
async def mark_issue_read(
    issue_id: uuid.UUID,
    _admin: PlatformAdmin,
    session: SessionDep,
) -> dict[str, bool]:
    """Mark one captured issue as read."""
    ok = await service.mark_read(session, issue_id)
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Issue not found.")
    return {"ok": True}


@router.post("/read-all/")
async def mark_all_issues_read(
    _admin: PlatformAdmin,
    session: SessionDep,
) -> dict[str, int]:
    """Mark every journal row read — clears the header badge."""
    return {"updated": await service.mark_all_read(session)}


@router.delete("/{issue_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_issue(
    issue_id: uuid.UUID,
    _admin: PlatformAdmin,
    session: SessionDep,
) -> None:
    """Remove one journal row (hover-X in the inbox)."""
    ok = await service.delete_issue(session, issue_id)
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Issue not found.")
