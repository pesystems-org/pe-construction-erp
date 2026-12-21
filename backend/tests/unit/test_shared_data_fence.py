"""Shared-data fence (BUGHUNT F13/F14/F16/F18, operator decision 2026-11-23).

Shared data - the shared corpus, the global norm catalog, regional bases, global retrieval
indexes - changes only through an admin action or a sanctioned lane. These tests pin the
route permissions so a later edit cannot silently reopen a non-admin path, and pin the
row-level rule (shared corpus row = admin; own catalog row = owner)."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.core.permissions import Role, permission_registry
from app.dependencies import RequirePermission

NORMS_ADMIN_ROUTES = {
    ("POST", "/norms/"),
    ("PUT", "/norms/{jifwr}"),
    ("DELETE", "/norms/{jifwr}"),
    ("PUT", "/norm-resources/{kod}/{group_id}"),
    ("POST", "/norm-catalog/tasks/"),
    ("DELETE", "/norm-catalog/tasks/{jifwr}/"),
    ("POST", "/norm-catalog/books/{book_id}/adjust/"),
    ("POST", "/positions/{position_id}/norm-draft/confirm"),
}
SHARED_ADMIN_FUNCS = {
    "seed_resource_prices", "set_resource_price", "set_resource_prices_bulk",
    "reprice_region_endpoint", "load_base_market", "vectorize_cost_items",
    "load_vector_from_github", "restore_qdrant_snapshot", "install_v3_catalogue",
    "load_cwicr_database",
}


def _perms(route: APIRoute) -> set[str]:
    out = set()
    for dep in route.dependencies:
        call = getattr(dep, "dependency", None)
        if isinstance(call, RequirePermission):
            out.add(call.permission)
    return out


def _route_key(route: APIRoute, prefix: str) -> set[tuple[str, str]]:
    path = route.path[len(prefix):] if prefix and route.path.startswith(prefix) else route.path
    return {(m, path) for m in route.methods}


def _register():
    from app.modules.boq.permissions import register_boq_permissions
    from app.modules.costs.permissions import register_cost_permissions

    register_boq_permissions()
    register_cost_permissions()


def test_admin_only_permissions_are_admin_level():
    _register()
    for perm in ("norms.admin", "costs.shared_admin"):
        for role in (Role.VIEWER, Role.EDITOR, Role.MANAGER):
            assert not permission_registry.role_has_permission(role.value, perm), (role, perm)
        assert permission_registry.role_has_permission(Role.ADMIN.value, perm)


def test_global_norm_catalog_mutations_require_norms_admin():
    from app.modules.boq import router as boq_router

    prefix = boq_router.router.prefix or ""
    found = set()
    for route in boq_router.router.routes:
        if not isinstance(route, APIRoute):
            continue
        keys = _route_key(route, prefix) & NORMS_ADMIN_ROUTES
        if keys:
            found |= keys
            assert "norms.admin" in _perms(route), (keys, _perms(route))
            assert "boq.update" not in _perms(route), keys
    assert found == NORMS_ADMIN_ROUTES, NORMS_ADMIN_ROUTES - found


def test_shared_state_cost_routes_require_shared_admin():
    from app.modules.costs import router as costs_router

    seen = set()
    for route in costs_router.router.routes:
        if isinstance(route, APIRoute) and route.endpoint.__name__ in SHARED_ADMIN_FUNCS:
            seen.add(route.endpoint.__name__)
            assert _perms(route) == {"costs.shared_admin"}, (route.endpoint.__name__, _perms(route))
    assert seen == SHARED_ADMIN_FUNCS, SHARED_ADMIN_FUNCS - seen


class _Catalogs:
    def __init__(self):
        self.calls = []

    async def get_owned_catalog(self, catalog_id, *, owner_id, is_admin=False):
        self.calls.append((catalog_id, owner_id, is_admin))
        return object()


def test_shared_corpus_row_write_is_admin_only():
    from app.modules.costs.router import _require_corpus_write_right

    cats = _Catalogs()
    editor = {"role": "editor", "sub": str(uuid.uuid4())}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_require_corpus_write_right(None, editor, cats))
    assert exc.value.status_code == 403
    # Tenant admin (without is_platform_admin=True) is refused on shared corpus rows.
    with pytest.raises(HTTPException) as exc_tenant:
        asyncio.run(_require_corpus_write_right(None, {"role": "admin", "sub": str(uuid.uuid4())}, cats))
    assert exc_tenant.value.status_code == 403
    asyncio.run(
        _require_corpus_write_right(None, {"role": "admin", "is_platform_admin": True, "sub": str(uuid.uuid4())}, cats)
    )
    assert cats.calls == []


def test_own_catalog_row_write_goes_through_the_ownership_gate():
    from app.modules.costs.router import _require_corpus_write_right

    cats = _Catalogs()
    cid = uuid.uuid4()
    uid = uuid.uuid4()
    asyncio.run(_require_corpus_write_right(cid, {"role": "editor", "sub": str(uid)}, cats))
    assert cats.calls == [(cid, uid, False)]
