# corpus_gate.py — the oe_costs_item write-freeze arm.
#
# Law (operator decree 2026-10-29): CORPUS CHANGES ONLY thru seeds or admin
# edits. The Postgres trigger ``trg_corpus_write_gate`` (migration
# v64_corpus_write_gate) rejects EVERY INSERT/UPDATE/DELETE on
# oe_costs_item unless the current transaction ran
# ``SET LOCAL app.corpus_write = 'on'``. No ORM session, raw-SQL lane, psql
# client, or future code path can mint, edit, reactivate, or delete a price
# row without deliberately arming first.
#
# Sanctioned writers and how they arm:
#   * scripts/*.py seed lanes     -> ``corpus_write_session(engine)`` (auto-arm
#                                    on every transaction)
#   * admin services (costs CRUD) -> ``await arm_corpus_write(session)`` once
#                                    per write transaction
#   * narrow repository helpers   -> ``async with corpus_write_armed(session):``
#                                    around the single write block
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

_ARM_ON = text("SET LOCAL app.corpus_write = 'on'")
_ARM_OFF = text("SET LOCAL app.corpus_write = 'off'")
_KILL_REASON = text("SELECT set_config('app.corpus_kill_reason', :v, true)")
_KILL_ACTOR = text("SELECT set_config('app.corpus_kill_actor', :v, true)")
_KILL_BASIS = text("SELECT set_config('app.corpus_kill_basis', :v, true)")


async def arm_corpus_write(session: Any) -> None:
    """Arm the corpus-write gate for the remainder of this transaction.

    No-ops off PostgreSQL: the write-freeze trigger lives in PG only,
    and ``SET LOCAL`` is not valid SQL on SQLite test fixtures.
    """
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    if bind is not None and bind.dialect.name != "postgresql":
        return
    await session.execute(_ARM_ON)


async def declare_corpus_kill(
    session: Any,
    *,
    reason: str,
    actor: str | None = None,
    basis: str | None = None,
) -> None:
    """Declare why this transaction may deactivate corpus rows.

    Companion to ``arm_corpus_write``: the v65 kill-ledger rejects any
    ``is_active`` true->false flip on ``oe_costs_item`` unless the
    transaction declared a reason first. The declaration lands in the
    row's ``metadata->'deactivated'`` stamp, so the corpse carries its
    own provenance. ``is_local=true`` scopes it to the transaction, like
    the write arm — a declared kill never leaks into the next write.
    No-ops off PostgreSQL: the ledger trigger lives in PG only, and test
    fixtures run on SQLite where ``set_config`` does not exist.
    """
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    if bind is not None and bind.dialect.name != "postgresql":
        return
    await session.execute(_KILL_REASON, {"v": reason})
    await session.execute(_KILL_ACTOR, {"v": actor or "app"})
    await session.execute(_KILL_BASIS, {"v": basis or ""})


@asynccontextmanager
async def corpus_write_armed(session: Any) -> AsyncIterator[None]:
    """Arm the gate for one bounded write block, then restore prior state.

    ``SET LOCAL`` is transaction-scoped; the ``finally`` clause restores
    whatever the flag was before the block ran, so an armed helper neither
    leaks write-authority into the rest of a caller's transaction nor
    disarms an outer sanctioned lane.
    """
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    if bind is not None and bind.dialect.name != "postgresql":
        yield
        return
    prev = (
        await session.execute(
            text("SELECT current_setting('app.corpus_write', true)")
        )
    ).scalar()
    await session.execute(_ARM_ON)
    try:
        yield
    finally:
        await session.execute(
            text(f"SET LOCAL app.corpus_write = '{prev or 'off'}'")
        )


def corpus_write_session(engine: Any) -> Any:
    """Session factory for seed/import lanes — auto-arms the write gate.

    Drop-in for ``async_sessionmaker(eng)``: the returned callable yields
    ``async with``-compatible session handles that execute
    ``SET LOCAL app.corpus_write = 'on'`` on entry. Read-only sessions are
    unaffected (SET LOCAL is a no-op without writes).
    """
    sm = async_sessionmaker(engine, expire_on_commit=False)

    class _ArmedHandle:
        def __init__(self, sess: Any) -> None:
            self._sess = sess

        async def __aenter__(self) -> Any:
            sess = await self._sess.__aenter__()
            await arm_corpus_write(sess)
            return sess

        async def __aexit__(self, *exc: Any) -> Any:
            return await self._sess.__aexit__(*exc)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._sess, name)

    def _factory(**kw: Any) -> _ArmedHandle:
        return _ArmedHandle(sm(**kw))

    return _factory
