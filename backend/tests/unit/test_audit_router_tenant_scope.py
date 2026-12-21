"""Real-ORM tests for audit_router tenant isolation (Batch 5, Item 19).

Verifies that non-platform account admins cannot read ``tenant_id IS NULL``
system/login rows (or other tenants' rows) through any ``audit_router`` read
endpoint even when ``do_orm_execute`` uses the mine-or-unowned predicate.
Uses an isolated ``DeclarativeBase`` and ``Session`` subclass on an in-memory
SQLite database so shared ``app.database.Base.metadata`` and global
``sqlalchemy.orm.Session`` listeners are never mutated.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import JSON, DateTime, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.core import audit as audit_mod
from app.core import audit_log as audit_log_mod
from app.core import audit_router
from app.database import GUID
from app.modules.accounts.scope import (
    RequestScope,
    bind_request_scope,
    install_scope_listeners,
    reset_request_scope,
)


class _TestBase(DeclarativeBase):
    pass


class _TestSession(Session):
    pass


class _TestAuditEntry(_TestBase):
    __tablename__ = "test_oe_core_audit_log"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True, index=True)
    ip_address: Mapped[str | None] = mapped_column(String(50), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class _TestActivityLog(_TestBase):
    __tablename__ = "test_oe_activity_log"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True, index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    module: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    before_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


install_scope_listeners(_TestSession, _TestBase)


class _AsyncSessionAdapter:
    """Thin async wrapper over an isolated SQLAlchemy ``_TestSession``."""

    def __init__(self, sync_session: _TestSession) -> None:
        self._s = sync_session

    async def execute(self, stmt: Any) -> Any:
        return self._s.execute(stmt)

    async def flush(self) -> None:
        self._s.flush()


@pytest.fixture
def orm_session(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(audit_mod, "AuditEntry", _TestAuditEntry)
    monkeypatch.setattr(audit_router, "AuditEntry", _TestAuditEntry)
    monkeypatch.setattr(audit_log_mod, "ActivityLog", _TestActivityLog)
    engine = create_engine("sqlite:///:memory:")
    _TestBase.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=_TestSession, expire_on_commit=False)
    with factory() as s:
        yield s
    engine.dispose()


def _seed(sync_session: _TestSession) -> dict[str, uuid.UUID]:
    tid_a = uuid.uuid4()
    tid_b = uuid.uuid4()
    actor_a = uuid.uuid4()
    actor_b = uuid.uuid4()
    shared_entity_id = str(uuid.uuid4())

    sync_session.add_all(
        [
            _TestAuditEntry(
                action="update",
                entity_type="boq",
                entity_id=shared_entity_id,
                user_id=actor_a,
                tenant_id=tid_a,
                details={"side": "A"},
            ),
            _TestAuditEntry(
                action="update",
                entity_type="boq",
                entity_id=shared_entity_id,
                user_id=actor_b,
                tenant_id=tid_b,
                details={"side": "B"},
            ),
            _TestAuditEntry(
                action="login",
                entity_type="user",
                entity_id=shared_entity_id,
                user_id=actor_b,
                tenant_id=None,
                details={"email": "victim@tenant-b.example"},
            ),
            _TestActivityLog(
                tenant_id=tid_a,
                actor_id=actor_a,
                entity_type="boq",
                entity_id=shared_entity_id,
                action="updated",
                after_state={"side": "A"},
                ip_address="10.0.0.1",
            ),
            _TestActivityLog(
                tenant_id=tid_b,
                actor_id=actor_b,
                entity_type="boq",
                entity_id=shared_entity_id,
                action="updated",
                after_state={"side": "B"},
                ip_address="10.0.0.2",
            ),
            _TestActivityLog(
                tenant_id=None,
                actor_id=actor_b,
                entity_type="user",
                entity_id=str(actor_b),
                action="login",
                module="users",
                after_state={"email": "victim@tenant-b.example", "role": "admin"},
                ip_address="203.0.113.55",
                user_agent="SecretUA/1.0",
            ),
        ]
    )
    sync_session.commit()
    return {
        "tid_a": tid_a,
        "tid_b": tid_b,
        "actor_a": actor_a,
        "actor_b": actor_b,
        "entity_id": shared_entity_id,
    }


@pytest.mark.asyncio
async def test_account_admin_sees_only_own_tenant_rows_not_null_rows(orm_session: _TestSession) -> None:
    ids = _seed(orm_session)
    session = _AsyncSessionAdapter(orm_session)
    payload_a = {"tenant_id": str(ids["tid_a"]), "is_platform_admin": False}
    token = bind_request_scope(RequestScope(ids["tid_a"], False))
    try:
        entries = await audit_router.list_audit_entries(
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_a,
            _perm=None,
            entity_type=None,
            entity_id=None,
            user_id=None,
            action=None,
            date_from=None,
            date_to=None,
            sort="desc",
            limit=50,
            offset=0,
        )
        assert [e["details"] for e in entries] == [{"side": "A"}]

        total = await audit_router.count_audit(
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_a,
            _perm=None,
            entity_type=None,
            entity_id=None,
            user_id=None,
            action=None,
            date_from=None,
            date_to=None,
        )
        assert total == {"total": 1}

        trail = await audit_router.entity_audit_trail(
            entity_type="boq",
            entity_id=ids["entity_id"],
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_a,
            _perm=None,
            limit=50,
            offset=0,
        )
        assert [e["details"] for e in trail] == [{"side": "A"}]

        user_trail = await audit_router.entity_audit_trail(
            entity_type="user",
            entity_id=ids["entity_id"],
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_a,
            _perm=None,
            limit=50,
            offset=0,
        )
        assert user_trail == []

        timeline = await audit_router.get_timeline(
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_a,
            _perm=None,
            entity_type=None,
            entity_id=None,
            actor_id=None,
            module=None,
            limit=100,
            offset=0,
        )
        assert [r["after_state"] for r in timeline] == [{"side": "A"}]
        assert [r["tenant_id"] for r in timeline] == [str(ids["tid_a"])]
    finally:
        reset_request_scope(token)


@pytest.mark.asyncio
async def test_platform_admin_sees_all_rows_including_null(orm_session: _TestSession) -> None:
    ids = _seed(orm_session)
    session = _AsyncSessionAdapter(orm_session)
    payload_pa = {"tenant_id": str(ids["tid_a"]), "is_platform_admin": True}
    token = bind_request_scope(RequestScope(ids["tid_a"], True))
    try:
        entries = await audit_router.list_audit_entries(
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_pa,
            _perm=None,
            entity_type=None,
            entity_id=None,
            user_id=None,
            action=None,
            date_from=None,
            date_to=None,
            sort="desc",
            limit=50,
            offset=0,
        )
        assert len(entries) == 3

        total = await audit_router.count_audit(
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_pa,
            _perm=None,
            entity_type=None,
            entity_id=None,
            user_id=None,
            action=None,
            date_from=None,
            date_to=None,
        )
        assert total == {"total": 3}

        timeline = await audit_router.get_timeline(
            session=session,
            _user_id=str(ids["actor_a"]),
            payload=payload_pa,
            _perm=None,
            entity_type=None,
            entity_id=None,
            actor_id=None,
            module=None,
            limit=100,
            offset=0,
        )
        assert len(timeline) == 3
        assert any(r["tenant_id"] is None for r in timeline)
    finally:
        reset_request_scope(token)


@pytest.mark.asyncio
async def test_strict_is_true_missing_tenant_and_scoped_redact(orm_session: _TestSession) -> None:
    ids = _seed(orm_session)
    session = _AsyncSessionAdapter(orm_session)

    # Non-bool truthy values must NOT grant platform-admin access.
    for bad_flag in ("true", "false", 1, ["yes"]):
        is_pa, tid = audit_router._resolve_audit_tenant_scope(
            {"is_platform_admin": bad_flag, "tenant_id": str(ids["tid_a"])}
        )
        assert is_pa is False
        assert tid == ids["tid_a"]

    # Explicit tenant_id=None must NOT fall back to RequestScope.
    token = bind_request_scope(RequestScope(ids["tid_a"], True))
    try:
        with pytest.raises(HTTPException) as exc:
            audit_router._resolve_audit_tenant_scope({"is_platform_admin": False, "tenant_id": None})
        assert exc.value.status_code == 403

        # Absent keys fall back to RequestScope.
        is_pa, tid = audit_router._resolve_audit_tenant_scope({})
        assert is_pa is True
        assert tid is None
    finally:
        reset_request_scope(token)

    # redact_actor preview AND commit with non-bool truthy flag stay scoped to tenant A.
    payload_spoof = {"is_platform_admin": 1, "tenant_id": str(ids["tid_a"])}
    preview = await audit_router.redact_actor(
        session=session,
        _user_id=str(ids["actor_a"]),
        payload=payload_spoof,
        body=audit_router.RedactActorRequest(actor_id=str(ids["actor_b"]), commit=False),
        _perm=None,
    )
    assert preview["preview"] == 0
    committed = await audit_router.redact_actor(
        session=session,
        _user_id=str(ids["actor_a"]),
        payload=payload_spoof,
        body=audit_router.RedactActorRequest(
            actor_id=str(ids["actor_b"]),
            commit=True,
            confirm=preview["confirm_token"],
        ),
        _perm=None,
    )
    assert committed["redacted"] == 0
    orm_session.expire_all()
    b_rows = orm_session.query(_TestActivityLog).filter(_TestActivityLog.actor_id == ids["actor_b"]).all()
    assert len(b_rows) == 2

    # Background / unbound direct helper calls with tenant_id=None still work.
    assert len(await audit_mod.get_audit_entries(session)) == 3
    assert await audit_mod.count_audit_entries(session) == 3
    # Bad tenant_id string returns empty / 0 instead of raising.
    assert await audit_mod.get_audit_entries(session, tenant_id="not-a-uuid") == []
    assert await audit_mod.count_audit_entries(session, tenant_id="not-a-uuid") == 0
