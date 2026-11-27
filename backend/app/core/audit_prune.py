# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Audit-log PII pruning task (Epic H §H8).

GDPR Article 5(1)(e) - storage limitation. The capture-context columns
added in Epic H (``ip_address`` / ``user_agent``) are personal data even
when the actor cannot be re-identified by name (e.g. a leaked IP can be
tied to a household). To stay compliant we MUST scrub those two columns
on rows older than the configured retention window without dropping the
audit row itself - the rest of the row (entity_type, action, from/to
status, …) is operational data the customer needs for FIDIC / SCL
dispute timelines and stays untouched.

The function is exposed as a plain async coroutine (unit tests, ad-hoc
invocation), as an in-process daily loop (:func:`pii_prune_loop`, started by
the app's start-up - this is what actually runs it) and as a Celery task (for
a deployment that runs a worker). Until 2026-11-27 only the Celery task
existed and nothing registered it, so on a stack without a worker - every
deployment of this tree - the prune never ran.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit_log import ActivityLog

logger = logging.getLogger(__name__)

# 180 days mirrors the SCL Protocol "two-year live history" plus a buffer
# for dispute escalation. Operators can override via env (handled at the
# scheduler layer, not here).
DEFAULT_PII_RETENTION_DAYS = 180

# Operator override for the window, in days.
RETENTION_ENV = "OE_AUDIT_PII_RETENTION_DAYS"


def retention_days() -> int:
    """The retention window: the env override when it is a positive whole number.

    Anything else (unset, empty, a typo, zero, negative) falls back to the
    default - a bad value must never mean "scrub everything now".
    """
    raw = os.environ.get(RETENTION_ENV, "").strip()
    try:
        days = int(raw)
    except ValueError:
        return DEFAULT_PII_RETENTION_DAYS
    return days if days > 0 else DEFAULT_PII_RETENTION_DAYS


async def prune_audit_pii(
    session: AsyncSession,
    *,
    retention_days: int = DEFAULT_PII_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Null-out IP / UA on activity-log rows older than ``retention_days``.

    Returns the row count that was scrubbed (NULL was written).  Rows
    that already had both columns NULL are not counted - the UPDATE
    skips them via the ``OR``-ed NOT NULL predicate.
    """
    threshold = (now or datetime.now(UTC)) - timedelta(days=retention_days)

    stmt = (
        update(ActivityLog)
        .where(ActivityLog.created_at < threshold)
        .where(
            (ActivityLog.ip_address.isnot(None)) | (ActivityLog.user_agent.isnot(None)),
        )
        .values(ip_address=None, user_agent=None)
        # ``synchronize_session=False`` skips the ORM-side row evaluator,
        # which trips over naive-vs-aware datetime comparisons on SQLite
        # (the dialect strips tzinfo on read). The DB-side comparison is
        # correct on both SQLite and PostgreSQL; the prune task does not
        # rely on in-session object state being refreshed in lockstep.
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    await session.flush()
    affected = int(result.rowcount or 0)
    logger.info(
        "audit_prune: scrubbed IP+UA on %d activity-log rows older than %s",
        affected,
        threshold.isoformat(),
    )
    return affected


# ── In-process schedule ───────────────────────────────────────────────


async def prune_once(session_factory: Callable[[], Any] | None = None) -> int:
    """One prune pass in a session of its own; commits. Returns rows scrubbed.

    A session opened outside a request keeps the connecting role, so with
    row-level security on the pass still reaches every account's rows
    (``app.core.rls``: background sessions are not downgraded).
    """
    if session_factory is None:
        from app.database import async_session_factory

        session_factory = async_session_factory
    async with session_factory() as session:
        count = await prune_audit_pii(session, retention_days=retention_days())
        await session.commit()
        return count


async def pii_prune_loop(interval_s: float = 86400.0, first_delay_s: float = 600.0) -> None:
    """Prune shortly after start-up, then once a day, for the life of the app.

    A failed pass is logged and the loop carries on: a database hiccup on one
    day must not switch the storage-limitation mechanism off until the next
    restart.
    """
    await asyncio.sleep(first_delay_s)
    while True:
        try:
            await prune_once()
        except Exception:
            logger.exception("audit_prune: daily pass failed")
        await asyncio.sleep(interval_s)


# ── Celery task wrapper ───────────────────────────────────────────────


def register_prune_task() -> None:
    """Late-bound Celery registration.

    Importing celery at module-load time would couple every test that
    touches ``audit_log`` to a Redis broker. Registration happens via
    explicit call from the worker bootstrap so the prod celery process
    picks the task up while the test process does not.
    """
    try:
        from app.core.jobs import celery_app  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - jobs module not wired
        logger.debug("audit_prune: celery app not available, skipping task registration")
        return

    @celery_app.task(name="oe.audit_prune_pii")  # type: ignore[misc]
    def _prune_audit_pii_celery(
        retention_days: int = DEFAULT_PII_RETENTION_DAYS,
    ) -> int:  # pragma: no cover - exercised at worker level
        from app.database import async_session_factory

        async def _run() -> int:
            async with async_session_factory() as session:
                count = await prune_audit_pii(
                    session,
                    retention_days=retention_days,
                )
                await session.commit()
                return count

        return asyncio.run(_run())
