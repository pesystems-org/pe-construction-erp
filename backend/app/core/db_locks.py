"""Cross-process write serialization, keyed on the entity being written.

``pg_advisory_lock`` is a *session-level* PostgreSQL lock: unlike
``pg_advisory_xact_lock`` it survives the mid-run commits that bulk write
lanes make, so holding it for the whole lane actually serializes the lane.
It is held on a dedicated pooled connection so the lock's fate never
shares a transaction with the worker session's.
"""

from __future__ import annotations

import hashlib
import logging
import uuid

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


def _boq_lock_key(boq_id: uuid.UUID) -> int:
    return int.from_bytes(hashlib.sha256(str(boq_id).encode()).digest()[:8], "big", signed=True)


class BoqWriteLock:
    """Serialize all bulk position-write lanes for one BOQ across processes.

    Two writers bulk-updating ``oe_boq_position`` in different row orders
    deadlock on row locks (ABBA). Taking this lock first turns the
    collision into a queue: the second lane waits for the first to finish
    instead of interleaving locks. Advisory - lanes that never acquire it
    are not blocked, which is why every bulk position writer takes it.

    The lock lives on a dedicated pooled connection: ``AsyncSession``
    commits return the worker connection to the pool mid-run, and a lock
    held there would silently migrate or release. A crashed process
    releases the lock when its connection dies - no stale locks.
    """

    def __init__(self, session: AsyncSession, boq_id: uuid.UUID):
        # ``session.bind`` is the AsyncEngine; ``session.get_bind()`` resolves
        # through the sync Session machinery and returns the underlying sync
        # Engine, which cannot run asyncpg connections here.
        self._engine = session.bind
        self._key = _boq_lock_key(boq_id)
        self._conn = None

    async def acquire(self) -> None:
        self._conn = await self._engine.connect()
        await self._conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": self._key})
        # The lock is session-level and survives commits. Leaving the
        # connection parked inside the autobegun transaction would let the
        # server's ``idle_in_transaction_session_timeout`` kill it mid-lane;
        # the dead connection then surfaces at release() as a bogus lane
        # failure.
        await self._conn.commit()

    async def release(self) -> None:
        if self._conn is None:
            return
        try:
            try:
                released = (
                    await self._conn.execute(
                        text("SELECT pg_advisory_unlock(:k)"), {"k": self._key}
                    )
                ).scalar_one()
                if not released:
                    logger.warning("boq write lock key %s was not held at release", self._key)
            except DBAPIError as exc:
                # A dead connection already released the session-level lock
                # server-side - nothing left to unlock, and the lane's real
                # result must not be masked by the cleanup error.
                logger.warning(
                    "boq write lock key %s released via dead connection (%s)",
                    self._key,
                    exc.__class__.__name__,
                )
        finally:
            try:
                await self._conn.close()
            except DBAPIError:
                pass
            self._conn = None
