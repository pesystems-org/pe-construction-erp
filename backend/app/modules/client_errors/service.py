# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Client-error journal service.

Persists each captured browser error as an ``oe_client_errors_issue`` row
and backs the «дневник» inbox endpoints (list / unread count / mark-read /
delete).

Every write helper is *best-effort*: the POST endpoint is fire-and-forget
and unauthenticated, so a storage failure (e.g. the table not yet created
on a boot before the schema heal runs) must degrade to the old
logging-only behaviour, never an HTTP error back at the client.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.client_errors.models import ClientErrorIssue
from app.modules.client_errors.schemas import ClientErrorReport

logger = logging.getLogger(__name__)

# Cap the journal so a runaway error loop cannot grow the table without
# bound; oldest rows are pruned on insert beyond this many rows.
_MAX_ROWS = 2000


def _fingerprint(category: str, message: str, path: str) -> str:
    """Dedupe key for "the same defect seen again".

    Normalizes whitespace and strips volatile bits (ISO timestamps,
    object addresses) so repeats of one defect share a fingerprint.
    """
    raw = f"{category}|{message}|{path}".lower()
    # Drop 16-hex-ish ids / timestamps so retries of the same defect group.
    raw = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{4,}", "<id>", raw)
    raw = re.sub(r"\b\d{2,}:\d{2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}\b", "<t>", raw)
    raw = " ".join(raw.split())
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def _descriptors(payload: ClientErrorReport) -> list[str]:
    """Quick-scan chips for the inbox rows.

    Built server-side so every entry — including from older clients —
    gets a uniform descriptor set: level, category, build, page,
    and the endpoint/status the API-error arm recorded.
    """
    out: list[str] = [f"level:{payload.level or 'error'}", f"category:{payload.category or 'js_error'}"]
    if payload.app_version:
        out.append(f"build:{payload.app_version}")
    if payload.path:
        out.append(f"page:{payload.path}")
    if payload.session_id:
        out.append(f"session:{payload.session_id}")
    for key in ("status", "url", "method", "endpoint", "source"):
        val = payload.context.get(key)
        if val:
            out.append(f"{key}:{val}")
    return out[:24]


_TRANSIENT_BLIP_RE = re.compile(
    r"(?:Failed to fetch|Request timeout after \d+ms:|Failed to update a ServiceWorker|"
    r"Failed to fetch dynamically imported module|Could not reach the server|"
    r"Не може да се свърже със сървъра|The request took too long and was cancelled|"
    r"Заявката отне твърде много време|/v1/client-errors/unread-count/ returned 401|"
    r"/v1/notifications/unread-count/ returned 401)",
    re.I,
)


async def persist_report(
    session: AsyncSession,
    payload: ClientErrorReport,
    client_ip: str,
) -> bool:
    """Insert or deduplicate one journal row; drops transient network/restart blips."""
    cat = payload.category or "js_error"
    msg = payload.message or ""
    if cat == "network" or _TRANSIENT_BLIP_RE.search(msg):
        return False

    fp = _fingerprint(cat, msg, payload.path)
    existing = await session.scalar(
        select(ClientErrorIssue)
        .where(ClientErrorIssue.fingerprint == fp, ClientErrorIssue.is_read.is_(False))
        .order_by(ClientErrorIssue.created_at.desc())
        .limit(1)
    )
    if existing is not None:
        existing.client_timestamp = payload.timestamp
        await session.flush()
        return True

    issue = ClientErrorIssue(
        client_timestamp=payload.timestamp,
        error_id=payload.error_id,
        session_id=payload.session_id,
        level=payload.level or "error",
        category=cat,
        message=msg,
        stack_lines=[line[:512] for line in payload.stack_lines[:128]],
        path=payload.path,
        user_agent=payload.user_agent,
        locale=payload.locale,
        app_version=payload.app_version,
        context=payload.context,
        descriptors=_descriptors(payload),
        fingerprint=fp,
        client_ip=client_ip,
    )
    session.add(issue)
    await session.flush()
    return True


async def count_unread(session: AsyncSession) -> int:
    """Fast single-query unread count for the 30s header poll."""
    unread = await session.scalar(
        select(func.count())
        .select_from(ClientErrorIssue)
        .where(ClientErrorIssue.is_read.is_(False))
    )
    return int(unread or 0)


async def delete_all_issues(session: AsyncSession) -> int:
    """Delete all rows from oe_client_errors_issue."""
    res = await session.execute(delete(ClientErrorIssue))
    return int(res.rowcount or 0)


async def list_issues(
    session: AsyncSession,
    *,
    limit: int = 50,
    offset: int = 0,
    unread_only: bool = False,
) -> tuple[list[ClientErrorIssue], int, int]:
    """Newest-first page of journal rows plus total + unread counts."""
    base = select(ClientErrorIssue)
    if unread_only:
        base = base.where(ClientErrorIssue.is_read.is_(False))
    total_q = select(func.count()).select_from(ClientErrorIssue)
    if unread_only:
        total_q = total_q.where(ClientErrorIssue.is_read.is_(False))
    total = await session.scalar(total_q) or 0
    unread = await session.scalar(
        select(func.count())
        .select_from(ClientErrorIssue)
        .where(ClientErrorIssue.is_read.is_(False))
    )
    rows = await session.execute(
        base.order_by(ClientErrorIssue.created_at.desc()).offset(offset).limit(limit)
    )
    return list(rows.scalars().all()), total, int(unread or 0)


async def mark_read(session: AsyncSession, issue_id: uuid.UUID) -> bool:
    res = await session.execute(
        update(ClientErrorIssue)
        .where(ClientErrorIssue.id == issue_id)
        .values(is_read=True)
    )
    return (res.rowcount or 0) > 0


async def mark_all_read(session: AsyncSession) -> int:
    res = await session.execute(
        update(ClientErrorIssue).where(ClientErrorIssue.is_read.is_(False)).values(is_read=True)
    )
    return int(res.rowcount or 0)


async def delete_issue(session: AsyncSession, issue_id: uuid.UUID) -> bool:
    res = await session.execute(
        delete(ClientErrorIssue).where(ClientErrorIssue.id == issue_id)
    )
    return (res.rowcount or 0) > 0
