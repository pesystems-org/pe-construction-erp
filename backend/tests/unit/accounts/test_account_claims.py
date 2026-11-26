"""Phase 2 (audit 2026-11-26): the account claim in tokens and its re-hydration.

No database: the token helpers are pure given a user-like object, and the
re-hydration is exercised with a stubbed lookup.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from jose import jwt

from app import dependencies
from app.core.tenant_scope import resolve_tenant_id
from app.modules.users.service import create_access_token

_SECRET = "s" * 40


def _settings():
    return SimpleNamespace(jwt_secret=_SECRET, jwt_algorithm="HS256", jwt_expire_minutes=5)


def _user(**over):
    base = dict(id=uuid.uuid4(), email="x@tenderops.io", role="admin", is_platform_admin=False)
    base.update(over)
    return SimpleNamespace(**base)


def test_access_token_carries_the_account_claim_when_given():
    acc = uuid.uuid4()
    tok = create_access_token(_user(), _settings(), extra_claims={"tenant_id": str(acc)})
    payload = jwt.decode(tok, _SECRET, algorithms=["HS256"])
    assert payload["tenant_id"] == str(acc)
    assert resolve_tenant_id(payload) == str(acc)


def test_pre_phase_token_without_claim_still_resolves_to_sub():
    u = _user()
    tok = create_access_token(u, _settings())
    payload = jwt.decode(tok, _SECRET, algorithms=["HS256"])
    assert "tenant_id" not in payload
    assert resolve_tenant_id(payload) == str(u.id)


@pytest.mark.asyncio
async def test_hydration_overwrites_a_forged_claim(monkeypatch):
    real_account = uuid.uuid4()

    async def _lookup(session, user_id):  # noqa: ANN001
        return real_account

    import app.modules.accounts.service as svc

    monkeypatch.setattr(svc, "account_id_for_user", _lookup)
    u = _user(is_platform_admin=True)
    payload = {"sub": str(u.id), "tenant_id": str(uuid.uuid4()), "is_platform_admin": False}
    await dependencies.hydrate_account_claims(session=None, user=u, payload=payload)
    assert payload["tenant_id"] == str(real_account)
    assert payload["is_platform_admin"] is True


@pytest.mark.asyncio
async def test_hydration_removes_the_claim_when_user_has_no_account(monkeypatch):
    async def _lookup(session, user_id):  # noqa: ANN001
        return None

    import app.modules.accounts.service as svc

    monkeypatch.setattr(svc, "account_id_for_user", _lookup)
    u = _user()
    payload = {"sub": str(u.id), "tenant_id": "forged"}
    await dependencies.hydrate_account_claims(session=None, user=u, payload=payload)
    assert "tenant_id" not in payload
    assert resolve_tenant_id(payload) == str(u.id)  # falls back to the user, as before phase 2
    assert payload["is_platform_admin"] is False
