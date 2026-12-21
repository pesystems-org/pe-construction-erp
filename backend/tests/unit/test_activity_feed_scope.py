"""Real-ORM isolation tests for ``GET /api/v1/activity`` (Batch 6, Item 24)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import JSON, DateTime, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.core import activity_feed as af_mod
from app.core import activity_feed_router as af_router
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


class _TestProject(_TestBase):
    __tablename__ = "test_af_project"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")


class _TestUser(_TestBase):
    __tablename__ = "test_af_user"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    full_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class _TestAccountMembership(_TestBase):
    __tablename__ = "test_af_membership"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)


class _TestAuditEntry(_TestBase):
    __tablename__ = "test_af_audit_log"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True, index=True)
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


install_scope_listeners(_TestSession, _TestBase)


class _AsyncSessionAdapter:
    def __init__(self, sync_session: _TestSession) -> None:
        self._s = sync_session

    async def execute(self, stmt: Any) -> Any:
        return self._s.execute(stmt)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    import app.modules.accounts.models as accounts_models
    import app.modules.projects.models as projects_models
    import app.modules.teams.access as teams_access
    import app.modules.users.models as users_models

    tid_a, tid_b = uuid.uuid4(), uuid.uuid4()
    owner_a, other_a, member_a, owner_b, erased_a = (
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
    )
    proj_a = _TestProject(id=uuid.uuid4(), owner_id=owner_a, tenant_id=tid_a, status="active")
    proj_b = _TestProject(id=uuid.uuid4(), owner_id=owner_b, tenant_id=tid_b, status="active")
    proj_null = _TestProject(id=uuid.uuid4(), owner_id=owner_a, tenant_id=None, status="active")
    proj_arch = _TestProject(id=uuid.uuid4(), owner_id=owner_a, tenant_id=tid_a, status="archived")

    async def _fake_member(_sess: Any, pid: uuid.UUID, uid: uuid.UUID) -> bool:
        return pid == proj_a.id and uid == member_a

    engine = create_engine("sqlite:///:memory:")
    try:
        _TestBase.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, class_=_TestSession, expire_on_commit=False)
        with factory() as s:
            s.add_all(
                [
                    proj_a,
                    proj_b,
                    proj_null,
                    proj_arch,
                    _TestUser(id=owner_a, full_name="Alice Owner"),
                    _TestUser(id=other_a, full_name="Bob Other"),
                    _TestUser(id=owner_b, full_name="Eve TenantB"),
                    _TestUser(id=erased_a, full_name="Ghost", deleted_at=datetime.now(UTC)),
                    _TestAccountMembership(account_id=tid_a, user_id=owner_a),
                    _TestAccountMembership(account_id=tid_a, user_id=other_a),
                    _TestAccountMembership(account_id=tid_a, user_id=erased_a),
                    _TestAccountMembership(account_id=tid_b, user_id=owner_b),
                    _TestAuditEntry(
                        action="create",
                        entity_type="project",
                        entity_id=str(proj_a.id),
                        user_id=owner_a,
                        tenant_id=tid_a,
                        details={"name": "OwnerA"},
                    ),
                    _TestAuditEntry(
                        action="update",
                        entity_type="boq",
                        entity_id=str(uuid.uuid4()),
                        user_id=other_a,
                        tenant_id=tid_a,
                        details={"name": "OtherA"},
                    ),
                    # Cross-tenant user id stamped onto a tenant A audit row.
                    _TestAuditEntry(
                        action="update",
                        entity_type="project",
                        entity_id=str(proj_a.id),
                        user_id=owner_b,
                        tenant_id=tid_a,
                        details={"name": "CrossTenantActor"},
                    ),
                    _TestAuditEntry(
                        action="update",
                        entity_type="project",
                        entity_id=str(proj_a.id),
                        user_id=erased_a,
                        tenant_id=tid_a,
                        details={"name": "ErasedActor"},
                    ),
                    _TestAuditEntry(
                        action="login",
                        entity_type="user",
                        entity_id=str(owner_b),
                        user_id=owner_b,
                        tenant_id=None,
                        details={"name": "NullRow", "project_id": str(proj_a.id)},
                    ),
                    _TestAuditEntry(
                        action="update",
                        entity_type="project",
                        entity_id=str(proj_b.id),
                        user_id=owner_b,
                        tenant_id=tid_b,
                        details={"name": "TenantB"},
                    ),
                ]
            )
            s.commit()
            monkeypatch.setattr(af_mod, "AuditEntry", _TestAuditEntry)
            monkeypatch.setattr(projects_models, "Project", _TestProject)
            monkeypatch.setattr(users_models, "User", _TestUser)
            monkeypatch.setattr(accounts_models, "AccountMembership", _TestAccountMembership)
            monkeypatch.setattr(teams_access, "is_project_member", _fake_member)
            yield {
                "session": _AsyncSessionAdapter(s),
                "tid_a": tid_a,
                "owner_a": owner_a,
                "other_a": other_a,
                "member_a": member_a,
                "proj_a": proj_a.id,
                "proj_b": proj_b.id,
                "proj_null": proj_null.id,
                "proj_arch": proj_arch.id,
            }
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_activity_feed_blocks_null_cross_tenant_empty_pid_and_leaks(env: dict[str, Any]) -> None:
    s = env["session"]
    tid_a = str(env["tid_a"])
    admin_a = {"role": "admin", "is_platform_admin": False, "tenant_id": tid_a}
    member_payload = {"role": "viewer", "is_platform_admin": False, "tenant_id": tid_a}

    token = bind_request_scope(RequestScope(env["tid_a"], False))
    try:
        # Project member sees project A rows (no NULL row), and cross-tenant/erased names resolve to "System".
        proj_rows = await af_router.activity_feed(s, str(env["member_a"]), member_payload, str(env["proj_a"]), 50, 0)
        by_name = {r["details"]["name"]: r["user_name"] for r in proj_rows}
        assert by_name == {
            "OwnerA": "Alice Owner",
            "CrossTenantActor": "System",
            "ErasedActor": "System",
        }

        # Unscoped non-admin sees only own rows.
        own_rows = await af_router.activity_feed(s, str(env["other_a"]), member_payload, None, 50, 0)
        assert [r["details"]["name"] for r in own_rows] == ["OtherA"]

        # Same-tenant account admin sees tenant A rows only (not NULL, not TenantB).
        admin_rows = await af_router.activity_feed(s, str(env["owner_a"]), admin_a, None, 50, 0)
        assert {r["details"]["name"] for r in admin_rows} == {"OwnerA", "OtherA", "CrossTenantActor", "ErasedActor"}

        # Empty string, non-UUID, %, cross-tenant, NULL-tenant, archived, and non-member all give uniform 404.
        for pid, uid, payload in (
            ("", str(env["owner_a"]), admin_a),
            ("not-a-uuid", str(env["owner_a"]), admin_a),
            ("%", str(env["owner_a"]), admin_a),
            (str(env["proj_b"]), str(env["owner_a"]), admin_a),
            (str(env["proj_null"]), str(env["owner_a"]), admin_a),
            (str(env["proj_arch"]), str(env["owner_a"]), admin_a),
            (str(env["proj_a"]), str(env["other_a"]), member_payload),
        ):
            with pytest.raises(HTTPException) as exc:
                await af_router.activity_feed(s, uid, payload, pid, 50, 0)
            assert exc.value.status_code == 404
            assert exc.value.detail == "Project not found"
    finally:
        reset_request_scope(token)


@pytest.mark.asyncio
async def test_activity_feed_platform_admin_and_fallback_semantics(env: dict[str, Any]) -> None:
    s = env["session"]
    tid_a = str(env["tid_a"])

    # Platform admin via RequestScope fallback (no role="admin") can read both unscoped and project_id.
    token_pa = bind_request_scope(RequestScope(env["tid_a"], True))
    try:
        all_rows = await af_router.activity_feed(s, str(env["owner_a"]), {}, None, 50, 0)
        assert len(all_rows) == 6
        proj_b_rows = await af_router.activity_feed(s, str(env["owner_a"]), {}, str(env["proj_b"]), 50, 0)
        assert [r["details"]["name"] for r in proj_b_rows] == ["TenantB"]

        # Explicit keys must NOT fall back to RequestScope(True).
        with pytest.raises(HTTPException) as exc_tid:
            await af_router.activity_feed(
                s, str(env["owner_a"]), {"is_platform_admin": 1, "tenant_id": None}, None, 50, 0
            )
        assert exc_tid.value.status_code == 403
        own_only = await af_router.activity_feed(
            s, str(env["other_a"]), {"is_platform_admin": False, "tenant_id": tid_a}, None, 50, 0
        )
        assert [r["details"]["name"] for r in own_only] == ["OtherA"]
    finally:
        reset_request_scope(token_pa)

    # Non-bool truthy RequestScope(tid_a, 1) must NOT grant platform-admin access.
    token_spoof = bind_request_scope(RequestScope(env["tid_a"], 1))  # type: ignore[arg-type]
    try:
        rows = await af_router.activity_feed(s, str(env["other_a"]), {}, None, 50, 0)
        assert [r["details"]["name"] for r in rows] == ["OtherA"]
    finally:
        reset_request_scope(token_spoof)
