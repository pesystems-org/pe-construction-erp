"""Phase 5 (audit 2026-11-26): which role a request transaction runs as.

``transaction_scope_decision`` is the pure core of the RLS ``after_begin``
listener: ``None`` keeps the connecting superuser (background work, platform
admin), a string downgrades to ``oe_app`` with that account in the GUC, ``""``
is an anonymous request (fail closed: only unattributed rows).
"""

from __future__ import annotations

import uuid

from app.core import rls
from app.modules.accounts import scope as scope_mod


def test_background_keeps_the_superuser():
    assert rls.transaction_scope_decision() is None


def test_account_request_downgrades_with_its_account():
    acc = uuid.uuid4()
    t1 = rls.set_request_tenant(str(acc))
    t2 = scope_mod.bind_request_scope(scope_mod.RequestScope(acc, False))
    try:
        assert rls.transaction_scope_decision() == str(acc)
    finally:
        scope_mod.reset_request_scope(t2)
        rls.reset_request_tenant(t1)


def test_anonymous_request_fails_closed():
    t1 = rls.set_request_tenant(None)
    t2 = scope_mod.bind_request_scope(scope_mod.RequestScope(None, False))
    try:
        assert rls.transaction_scope_decision() == ""
    finally:
        scope_mod.reset_request_scope(t2)
        rls.reset_request_tenant(t1)


def test_platform_admin_request_keeps_the_superuser():
    acc = uuid.uuid4()
    t1 = rls.set_request_tenant(str(acc))
    t2 = scope_mod.bind_request_scope(scope_mod.RequestScope(acc, True))
    try:
        assert rls.transaction_scope_decision() is None
    finally:
        scope_mod.reset_request_scope(t2)
        rls.reset_request_tenant(t1)
