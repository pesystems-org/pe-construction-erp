"""Real-ORM tenant-isolation tests for ``_readable_projects_for_boq`` (Batch 5, Item 22).

Uses an isolated ``DeclarativeBase`` and SQLite in-memory database WITHOUT
``do_orm_execute`` listeners installed, proving that ``_readable_projects_for_boq``
enforces explicit ``Project.tenant_id`` defense-in-depth even when
``RequestScope`` is unbound.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.database import GUID
from app.modules.accounts.scope import RequestScope, bind_request_scope, reset_request_scope
from app.modules.boq.router import _readable_projects_for_boq


class _TestBase(DeclarativeBase):
    pass


class _TestProject(_TestBase):
    __tablename__ = "test_boq_project"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")


class _AsyncSessionAdapter:
    def __init__(self, sync_session: Session) -> None:
        self._s = sync_session

    async def execute(self, stmt: Any) -> Any:
        return self._s.execute(stmt)


@pytest.fixture
def project_env(monkeypatch: pytest.MonkeyPatch):
    import app.modules.projects.models as projects_models
    import app.modules.teams.access as teams_access

    monkeypatch.setattr(projects_models, "Project", _TestProject)
    engine = create_engine("sqlite:///:memory:")
    _TestBase.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

    tid_a, tid_b = uuid.uuid4(), uuid.uuid4()
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    proj_a = _TestProject(id=uuid.uuid4(), owner_id=owner_a, tenant_id=tid_a, status="active")
    proj_b = _TestProject(id=uuid.uuid4(), owner_id=owner_b, tenant_id=tid_b, status="active")
    proj_null = _TestProject(id=uuid.uuid4(), owner_id=owner_b, tenant_id=None, status="active")
    proj_arch = _TestProject(id=uuid.uuid4(), owner_id=owner_a, tenant_id=tid_a, status="archived")

    try:
        with factory() as s:
            s.add_all([proj_a, proj_b, proj_null, proj_arch])
            s.commit()

            def _no_members(_uid: uuid.UUID):
                from sqlalchemy import false, select

                return select(_TestProject.id).where(false())

            monkeypatch.setattr(teams_access, "member_project_ids_subquery", _no_members)
            yield {
                "session": _AsyncSessionAdapter(s),
                "tid_a": tid_a,
                "tid_b": tid_b,
                "owner_a": owner_a,
                "owner_b": owner_b,
                "proj_a": proj_a.id,
                "proj_b": proj_b.id,
                "proj_null": proj_null.id,
                "proj_arch": proj_arch.id,
            }
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_readable_projects_blocks_cross_tenant_and_null_without_listener(
    project_env: dict[str, Any],
) -> None:
    s = project_env["session"]
    admin_a = {"role": "admin", "is_platform_admin": False, "tenant_id": str(project_env["tid_a"])}
    admin_spoof = {"role": "admin", "is_platform_admin": 1, "tenant_id": str(project_env["tid_a"])}

    # Same-tenant active project is readable; archived same-tenant is omitted.
    res = await _readable_projects_for_boq(
        s, [project_env["proj_a"], project_env["proj_arch"]], str(project_env["owner_a"]), admin_a
    )
    assert res == [project_env["proj_a"]]

    # Cross-tenant, NULL-tenant, missing tenant_id, and non-bool spoof all 404.
    for pids, payload in (
        ([project_env["proj_b"]], admin_a),
        ([project_env["proj_null"]], admin_a),
        ([project_env["proj_b"]], admin_spoof),
        ([project_env["proj_a"], project_env["proj_b"]], admin_a),
        ([project_env["proj_a"]], {"role": "admin", "is_platform_admin": False, "tenant_id": None}),
        ([project_env["proj_a"]], {"role": "admin", "is_platform_admin": False, "tenant_id": "bad-uuid"}),
    ):
        with pytest.raises(HTTPException) as exc:
            await _readable_projects_for_boq(s, pids, str(project_env["owner_a"]), payload)
        assert exc.value.status_code == 404
        assert exc.value.detail["error"] == "projects_not_found"


@pytest.mark.asyncio
async def test_readable_projects_allows_platform_admin_and_fallback_strict_is_true(
    project_env: dict[str, Any],
) -> None:
    s = project_env["session"]
    pa = {"role": "admin", "is_platform_admin": True, "tenant_id": str(project_env["tid_a"])}
    res = await _readable_projects_for_boq(
        s,
        [project_env["proj_a"], project_env["proj_b"], project_env["proj_null"], project_env["proj_arch"]],
        str(project_env["owner_a"]),
        pa,
    )
    assert res == [project_env["proj_a"], project_env["proj_b"], project_env["proj_null"]]

    # Non-bool truthy value in RequestScope must NOT grant platform-admin access.
    token = bind_request_scope(RequestScope(project_env["tid_a"], 1))  # type: ignore[arg-type]
    try:
        with pytest.raises(HTTPException) as exc:
            await _readable_projects_for_boq(s, [project_env["proj_b"]], str(project_env["owner_a"]), {"role": "admin"})
        assert exc.value.status_code == 404
    finally:
        reset_request_scope(token)
