"""``scope_owner`` (audit F14): the key a module writes and filters by.

Account under a request, the caller's own id outside one, ``None`` for an
anonymous caller outside one.
"""

from __future__ import annotations

import uuid

from app.modules.accounts import scope as scope_mod


def test_outside_a_request_the_fallback_comes_back_as_text():
    uid = uuid.uuid4()
    assert scope_mod.current_scope() is None
    assert scope_mod.scope_owner(uid) == str(uid)
    assert scope_mod.scope_owner(str(uid)) == str(uid)
    assert scope_mod.scope_owner(None) is None


def test_under_a_request_the_account_wins_over_the_user():
    account, user = uuid.uuid4(), uuid.uuid4()
    token = scope_mod.bind_request_scope(scope_mod.RequestScope(account, False))
    try:
        assert scope_mod.scope_owner(user) == str(account)
        assert scope_mod.scope_owner(None) == str(account)
    finally:
        scope_mod.reset_request_scope(token)
    assert scope_mod.scope_owner(user) == str(user)


def test_anonymous_request_falls_back_to_the_caller_key():
    user = uuid.uuid4()
    token = scope_mod.bind_request_scope(scope_mod.RequestScope(None, False))
    try:
        assert scope_mod.scope_owner(user) == str(user)
    finally:
        scope_mod.reset_request_scope(token)
