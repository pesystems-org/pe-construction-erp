"""Real-ORM security tests for vector reindex authorization (Batch 5, Item 21)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.core import vector_routes
from app.database import GUID
from app.modules.accounts.scope import RequestScope, bind_request_scope, reset_request_scope


class _TestBase(DeclarativeBase):
    pass


class _TestProject(_TestBase):
    __tablename__ = "test_vec_project"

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
    owner_a, owner_b, member_a = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    proj_a = _TestProject(id=uuid.uuid4(), owner_id=owner_a, tenant_id=tid_a, status="active")
    proj_b = _TestProject(id=uuid.uuid4(), owner_id=owner_b, tenant_id=tid_b, status="active")
    proj_null = _TestProject(id=uuid.uuid4(), owner_id=owner_b, tenant_id=None, status="active")
    proj_arch = _TestProject(id=uuid.uuid4(), owner_id=owner_a, tenant_id=tid_a, status="archived")

    try:
        with factory() as s:
            s.add_all([proj_a, proj_b, proj_null, proj_arch])
            s.commit()

            async def _fake_member(_sess: Any, pid: uuid.UUID, uid: uuid.UUID) -> bool:
                return pid == proj_a.id and uid == member_a

            monkeypatch.setattr(teams_access, "is_project_member", _fake_member)
            yield {
                "session": _AsyncSessionAdapter(s),
                "tid_a": tid_a,
                "tid_b": tid_b,
                "owner_a": owner_a,
                "owner_b": owner_b,
                "member_a": member_a,
                "proj_a": proj_a.id,
                "proj_b": proj_b.id,
                "proj_null": proj_null.id,
                "proj_arch": proj_arch.id,
            }
    finally:
        engine.dispose()


def test_require_platform_admin_uses_strict_is_true() -> None:
    vector_routes.require_platform_admin_for_vector_reindex({"role": "admin", "is_platform_admin": True})
    for bad in (
        None,
        {},
        {"role": "admin", "is_platform_admin": False},
        {"role": "admin", "is_platform_admin": 1},
        {"role": "admin", "is_platform_admin": "true"},
        {"role": "editor", "is_platform_admin": True},
    ):
        with pytest.raises(HTTPException) as exc:
            vector_routes.require_platform_admin_for_vector_reindex(bad)
        assert exc.value.status_code == 403

    token = bind_request_scope(RequestScope(uuid.uuid4(), True))
    try:
        # Absent key falls back to RequestScope.
        vector_routes.require_platform_admin_for_vector_reindex({"role": "admin"})
        # Explicit False does NOT fall back.
        with pytest.raises(HTTPException) as exc:
            vector_routes.require_platform_admin_for_vector_reindex({"role": "admin", "is_platform_admin": False})
        assert exc.value.status_code == 403
    finally:
        reset_request_scope(token)

    # Non-bool truthy value inside RequestScope must NOT grant platform-admin access.
    token_bad = bind_request_scope(RequestScope(uuid.uuid4(), 1))  # type: ignore[arg-type]
    try:
        with pytest.raises(HTTPException) as exc:
            vector_routes.require_platform_admin_for_vector_reindex({"role": "admin"})
        assert exc.value.status_code == 403
    finally:
        reset_request_scope(token_bad)


@pytest.mark.asyncio
async def test_verify_project_access_enforces_tenant_id_and_membership(project_env: dict[str, Any]) -> None:
    s = project_env["session"]
    tid_a = str(project_env["tid_a"])
    admin_a = {"role": "admin", "is_platform_admin": False, "tenant_id": tid_a}
    admin_pa = {"role": "admin", "is_platform_admin": True, "tenant_id": tid_a}
    owner_a_payload = {"role": "editor", "is_platform_admin": False, "tenant_id": tid_a}
    stranger_a = {"role": "editor", "is_platform_admin": False, "tenant_id": tid_a}

    # Allowed cases.
    await vector_routes.verify_project_access_for_vector_reindex(s, project_env["proj_a"], project_env["owner_a"], admin_a)
    await vector_routes.verify_project_access_for_vector_reindex(s, project_env["proj_a"], project_env["owner_a"], owner_a_payload)
    await vector_routes.verify_project_access_for_vector_reindex(s, project_env["proj_a"], project_env["member_a"], stranger_a)
    await vector_routes.verify_project_access_for_vector_reindex(s, project_env["proj_b"], project_env["owner_a"], admin_pa)

    # Blocked cases (404).
    for pid, uid, payload in (
        (project_env["proj_b"], project_env["owner_a"], admin_a),       # cross-tenant account admin
        (project_env["proj_null"], project_env["owner_a"], admin_a),    # NULL tenant_id project
        (project_env["proj_arch"], project_env["owner_a"], admin_a),    # archived project
        (project_env["proj_a"], uuid.uuid4(), stranger_a),              # same-tenant non-member
        (project_env["proj_b"], project_env["owner_b"], {"role": "admin", "is_platform_admin": False, "tenant_id": None}),
    ):
        with pytest.raises(HTTPException) as exc:
            await vector_routes.verify_project_access_for_vector_reindex(s, pid, uid, payload)
        assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_model_mount_without_project_id_attr_requires_platform_admin() -> None:
    from types import SimpleNamespace

    router = vector_routes.create_vector_routes(
        collection="test_col",
        adapter=SimpleNamespace(collection_name="test_col"),  # type: ignore[arg-type]
        read_permission=None,
        write_permission=None,
        model=_TestProject,
        project_id_attr=None,
    )
    endpoint = next(route.endpoint for route in router.routes if route.path == "/vector/reindex/")  # type: ignore[attr-defined]
    with pytest.raises(HTTPException) as exc:
        await endpoint(
            None,
            None,
            {"role": "editor", "is_platform_admin": False, "tenant_id": str(uuid.uuid4())},
            uuid.uuid4(),
            False,
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_bim_vector_reindex_normalizes_model_404_and_checks_project_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.modules.bim_hub import router as bim_router

    real_pid = uuid.uuid4()
    other_pid = uuid.uuid4()
    monkeypatch.setattr(bim_router, "_verify_model_access", AsyncMock(return_value=SimpleNamespace(project_id=real_pid)))
    monkeypatch.setattr(
        vector_routes,
        "verify_project_access_for_vector_reindex",
        AsyncMock(side_effect=HTTPException(status_code=404, detail="Project not found")),
    )

    # Cross-tenant model_id returns normalized "BIM model not found" (no oracle).
    with pytest.raises(HTTPException) as exc:
        await bim_router.bim_vector_reindex(
            None,
            str(uuid.uuid4()),
            {"role": "admin", "is_platform_admin": False, "tenant_id": str(uuid.uuid4())},
            None,
            uuid.uuid4(),
            False,
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == "BIM model not found"

    # Mismatched model_id + project_id also returns normalized 404.
    with pytest.raises(HTTPException) as exc_mismatch:
        await bim_router.bim_vector_reindex(
            None,
            str(uuid.uuid4()),
            {"role": "admin", "is_platform_admin": True},
            other_pid,
            uuid.uuid4(),
            False,
        )
    assert exc_mismatch.value.status_code == 404
    assert exc_mismatch.value.detail == "BIM model not found"


def test_erp_chat_vector_routes_require_admin_permission() -> None:
    from app.modules.erp_chat import router as chat_router

    def _iter_routes(router: Any) -> list[Any]:
        out: list[Any] = []
        for item in router.routes:
            nested = getattr(item, "original_router", None)
            if nested is not None:
                out.extend(_iter_routes(nested))
            else:
                out.append(item)
        return out

    routes = _iter_routes(chat_router.router)
    for suffix, method in (("/vector/status/", "GET"), ("/vector/reindex/", "POST")):
        route = next(
            r for r in routes if getattr(r, "path", "").endswith(suffix) and method in getattr(r, "methods", set())
        )
        found = False
        for dep in route.dependencies:
            fn = dep.dependency
            if getattr(fn, "permission_key", None) == "erp_chat.admin" or getattr(fn, "permission", None) == "erp_chat.admin":
                found = True
            for cell in getattr(fn, "__closure__", None) or ():
                if cell.cell_contents == "erp_chat.admin":
                    found = True
        assert found, f"Expected RequirePermission('erp_chat.admin') on {method} {suffix}"
