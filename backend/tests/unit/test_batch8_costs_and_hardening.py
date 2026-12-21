"""Security regression tests for Batch 8: costs corpus RBAC, NAT64/6to4, plugin size caps, cleanups."""

from __future__ import annotations

import io
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.core import url_safety
from app.core.plugin_manager import ModulePluginManager
from app.dependencies import RequirePlatformAdmin
from app.modules.accounts.scope import RequestScope, bind_request_scope, reset_request_scope


def _has_platform_admin_dep(route: Any) -> bool:
    return any(isinstance(dep.dependency, RequirePlatformAdmin) for dep in route.dependencies)


def _has_perm_dep(route: Any, key: str) -> bool:
    for dep in route.dependencies:
        fn = dep.dependency
        if getattr(fn, "permission_key", None) == key or getattr(fn, "permission", None) == key:
            return True
    return False


def test_costs_shared_admin_and_kcc_routes_require_platform_admin() -> None:
    from app.modules.costs import router as costs_router

    shared_routes = [
        r for r in costs_router.router.routes if hasattr(r, "dependencies") and _has_perm_dep(r, "costs.shared_admin")
    ]
    assert len(shared_routes) == 10, f"Expected 10 costs.shared_admin routes, found {len(shared_routes)}"
    for r in shared_routes:
        assert _has_platform_admin_dep(r), f"Route {r.methods} {r.path} must require RequirePlatformAdmin"

    kcc_route = next(
        r for r in costs_router.router.routes if getattr(r, "path", "") == "/import/kcc/"
    )
    assert _has_platform_admin_dep(kcc_route), "POST /import/kcc/ writes shared KCC corpus and must require RequirePlatformAdmin"


@pytest.mark.asyncio
async def test_require_corpus_write_right_rejects_tenant_admin_and_allows_platform_admin() -> None:
    from app.modules.costs.router import _enforce_item_catalog_ownership, _require_corpus_write_right

    cat_svc = AsyncMock()
    cat_svc.get_owned_catalog = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))

    uid = str(uuid.uuid4())
    for bad_user, scope in (
        ({"sub": uid, "role": "admin", "is_platform_admin": False}, None),
        ({"sub": uid, "role": "admin", "is_platform_admin": 1}, None),
        ({"sub": uid, "role": "admin"}, RequestScope(uuid.uuid4(), False)),
        ({"sub": uid, "role": "admin"}, None),
    ):
        tok = bind_request_scope(scope) if scope is not None else None
        try:
            with pytest.raises(HTTPException) as exc:
                await _require_corpus_write_right(None, bad_user, cat_svc)
            assert exc.value.status_code == 403

            item = SimpleNamespace(catalog_id=uuid.uuid4())
            await _enforce_item_catalog_ownership(item, bad_user, cat_svc)  # type: ignore[arg-type]
            assert cat_svc.get_owned_catalog.call_args.kwargs["is_admin"] is False
        finally:
            if tok is not None:
                reset_request_scope(tok)

    # Strict platform admin allowed on shared corpus & bypasses catalog owner check.
    good_user = {"sub": uid, "role": "admin", "is_platform_admin": True}
    await _require_corpus_write_right(None, good_user, cat_svc)
    await _enforce_item_catalog_ownership(SimpleNamespace(catalog_id=uuid.uuid4()), good_user, cat_svc)  # type: ignore[arg-type]
    assert cat_svc.get_owned_catalog.call_args.kwargs["is_admin"] is True

    # Absent claim key falls back to RequestScope.is_platform_admin is True.
    tok = bind_request_scope(RequestScope(uuid.uuid4(), True))
    try:
        await _require_corpus_write_right(None, {"sub": uid, "role": "admin"}, cat_svc)
    finally:
        reset_request_scope(tok)


def test_url_safety_blocks_nat64_and_6to4() -> None:
    for bad in (
        "http://[64:ff9b::10.0.0.1]/",
        "http://[64:ff9b::169.254.169.254]/",
        "http://[64:ff9b:1::1]/",
        "http://[2002:0a00:0001::]/",
        "http://[::ffff:100.64.0.1]/",
    ):
        with pytest.raises(url_safety.UnsafeUrlError):
            url_safety.validate_external_url(bad)


@pytest.mark.asyncio
async def test_plugin_manager_enforces_download_size_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mods = tmp_path / "modules"
    mods.mkdir()
    mgr = ModulePluginManager(mods)

    async def _fake_pin(u: str) -> tuple[str, str, str | None]:
        return "https://93.184.216.34/mod.zip", "plugins.example", "plugins.example"

    monkeypatch.setattr(url_safety, "resolve_and_validate_external_url_with_ip", _fake_pin)

    class _FakeStreamResp:
        def __init__(self, headers: dict[str, str], chunks: list[bytes]) -> None:
            self.status_code = 200
            self.headers = headers
            self._chunks = chunks

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            for c in self._chunks:
                yield c

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    try:
        # Reject via Content-Length > 50 MB before reading body.
        mgr._http = SimpleNamespace(
            stream=lambda *a, **kw: _FakeStreamResp({"content-length": str(51 * 1024 * 1024)}, []),
            aclose=AsyncMock(),
        )  # type: ignore[assignment]
        with pytest.raises(ValueError, match="exceeds size limit"):
            await mgr.install_from_url("https://plugins.example/mod.zip")

        # Reject via streamed bytes > 50 MB when Content-Length is omitted/lied.
        big_chunk = b"A" * (10 * 1024 * 1024)
        mgr._http = SimpleNamespace(
            stream=lambda *a, **kw: _FakeStreamResp({}, [big_chunk] * 6),
            aclose=AsyncMock(),
        )  # type: ignore[assignment]
        with pytest.raises(ValueError, match="exceeds size limit"):
            await mgr.install_from_url("https://plugins.example/mod.zip")
    finally:
        await mgr.close()


def test_cost_match_router_imports_cleanly_without_unused_require_role() -> None:
    from app.modules.cost_match import router as cm_router

    assert not hasattr(cm_router, "RequireRole")


def test_costs_router_has_no_raw_role_admin_bypasses() -> None:
    src = (
        Path(__file__).resolve().parents[2] / "app" / "modules" / "costs" / "router.py"
    ).read_text(encoding="utf-8")
    assert 'get("role") == "admin"' not in src


@pytest.mark.asyncio
async def test_import_file_and_delete_catalog_keep_items_refuse_non_platform_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.costs import router as costs_router
    from app.modules.costs import service as costs_service

    # 1. DELETE /catalogs/{id}?mode=keep_items refuses non-platform admin (even tenant role=admin).
    cat_svc = AsyncMock()
    cat_svc.get_owned_catalog = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    cat_svc.delete_catalog = AsyncMock(return_value=0)
    tenant_admin = {"sub": str(uuid.uuid4()), "role": "admin", "is_platform_admin": False}
    with pytest.raises(HTTPException) as exc:
        await costs_router.delete_cost_catalog(
            uuid.uuid4(),
            user=tenant_admin,
            mode="keep_items",
            service=cat_svc,
        )
    assert exc.value.status_code == 403
    cat_svc.delete_catalog.assert_not_awaited()

    # 2. CostCatalogService.delete_catalog(mode="keep_items") calls arm_corpus_write.
    arm_calls: list[Any] = []

    async def _fake_arm(sess: Any) -> None:
        arm_calls.append(sess)

    monkeypatch.setattr(costs_service, "arm_corpus_write", _fake_arm)
    svc = costs_service.CostCatalogService.__new__(costs_service.CostCatalogService)
    svc.session = AsyncMock()
    svc.session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
    svc.get_catalog = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4(), name="Test"))
    monkeypatch.setattr(costs_service, "_safe_publish", AsyncMock())
    await svc.delete_catalog(uuid.uuid4(), mode="keep_items")
    assert len(arm_calls) == 1

    # 3. import_cost_file without catalog_id/catalog_name calls _require_corpus_write_right(None, ...) before import.
    csv_upload = SimpleNamespace(
        filename="prices.csv",
        read=AsyncMock(return_value=b"description,unit,rate,currency\nWall,m2,10,EUR\n"),
    )
    item_svc = AsyncMock()
    item_svc.bulk_import = AsyncMock(return_value=[])
    with pytest.raises(HTTPException) as exc_imp:
        await costs_router.import_cost_file(
            user=tenant_admin,
            file=csv_upload,  # type: ignore[arg-type]
            column_map=None,
            catalog_id=None,
            catalog_name=None,
            catalog_currency=None,
            service=item_svc,
            catalog_service=cat_svc,
        )
    assert exc_imp.value.status_code == 403
    item_svc.bulk_import.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_private_item_scopes_twin_kill_and_skips_global_tombstone(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.costs import repository as costs_repo
    from app.modules.costs import service as costs_service

    priv_cid = uuid.uuid4()
    item_id = uuid.uuid4()
    private_item = SimpleNamespace(
        id=item_id,
        code="MY-1",
        description="Concrete wall",
        unit="m3",
        rate="100",
        currency="EUR",
        region="BG",
        source="custom",
        catalog_id=priv_cid,
        is_active=True,
    )
    captured_sql: list[str] = []

    class _FakeScalars:
        def all(self) -> list[Any]:
            return []

    class _FakeSession:
        async def scalars(self, stmt: Any) -> _FakeScalars:
            captured_sql.append(str(stmt.compile()))
            return _FakeScalars()

        async def flush(self) -> None:
            return None

    tombstone_calls: list[Any] = []

    async def _fake_tombstone(*args: Any, **kwargs: Any) -> None:
        tombstone_calls.append((args, kwargs))

    monkeypatch.setattr(costs_service, "arm_corpus_write", AsyncMock())
    monkeypatch.setattr(costs_service, "_safe_publish", AsyncMock())
    monkeypatch.setattr(costs_repo, "record_tombstone", _fake_tombstone)
    import app.modules.costs.corpus_gate as cg

    monkeypatch.setattr(cg, "declare_corpus_kill", AsyncMock())

    svc = costs_service.CostItemService.__new__(costs_service.CostItemService)
    svc.session = _FakeSession()  # type: ignore[assignment]
    svc.repo = SimpleNamespace(
        get_by_id=AsyncMock(return_value=private_item),
        update_fields=AsyncMock(),
    )
    await svc.delete_cost_item(item_id)
    assert tombstone_calls == [], "private catalog delete must never record global tombstone"
    assert captured_sql and "catalog_id" in captured_sql[0], f"twin-kill query must scope catalog_id: {captured_sql}"


@pytest.mark.asyncio
async def test_find_learned_echo_scopes_catalog_id() -> None:
    from decimal import Decimal
    from app.modules.costs.repository import find_learned_echo

    seen_sql: list[str] = []

    class _FakeScalars:
        def all(self) -> list[Any]:
            return []

    class _FakeSession:
        def get_bind(self) -> Any:
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        async def scalars(self, stmt: Any) -> _FakeScalars:
            seen_sql.append(str(stmt.compile()))
            return _FakeScalars()

    await find_learned_echo(
        _FakeSession(),  # type: ignore[arg-type]
        source="custom",
        description="Concrete wall",
        unit="m3",
        rate=Decimal("100"),
        currency="EUR",
        catalog_id=uuid.uuid4(),
    )
    assert seen_sql and "catalog_id =" in seen_sql[0]


@pytest.mark.asyncio
async def test_update_cost_item_declares_kill_for_private_and_tombstones_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.costs.corpus_gate as cg
    from app.modules.costs import repository as costs_repo
    from app.modules.costs import service as costs_service
    from app.modules.costs.schemas import CostItemUpdate

    monkeypatch.setattr(costs_service, "arm_corpus_write", AsyncMock())
    monkeypatch.setattr(costs_service, "_safe_publish", AsyncMock())

    for catalog_id, expect_tombstone in ((uuid.uuid4(), False), (None, True)):
        item = SimpleNamespace(
            id=uuid.uuid4(),
            code="C-1",
            description="Wall",
            unit="m2",
            rate="10",
            currency="EUR",
            region="BG",
            source="custom",
            catalog_id=catalog_id,
            is_active=True,
        )
        kills: list[str] = []
        tombstones: list[Any] = []

        async def _fake_kill(*args: Any, reason: str, **kwargs: Any) -> None:
            kills.append(reason)

        async def _fake_tombstone(*args: Any, **kwargs: Any) -> None:
            tombstones.append(args)

        async def _fake_update_fields(_id: Any, **kw: Any) -> None:
            # Simulate repository's set_committed_value mutating item in-place.
            if "is_active" in kw:
                item.is_active = kw["is_active"]

        monkeypatch.setattr(cg, "declare_corpus_kill", _fake_kill)
        monkeypatch.setattr(costs_repo, "record_tombstone", _fake_tombstone)

        svc = costs_service.CostItemService.__new__(costs_service.CostItemService)
        svc.session = AsyncMock()
        svc.repo = SimpleNamespace(
            get_by_id=AsyncMock(return_value=item),
            update_fields=_fake_update_fields,
        )
        await svc.update_cost_item(item.id, CostItemUpdate(is_active=False))
        assert kills == ["operator_deactivate"], f"catalog_id={catalog_id} must declare kill"
        assert bool(tombstones) is expect_tombstone
