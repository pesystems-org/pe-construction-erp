"""Per-user session cap (audit 2026-11-26, hygiene follow-up).

A login past ``max_sessions_per_user`` revokes the least recently used live
sessions; the one just opened always survives; another user's sessions are
never touched; cap 0 disables the rule.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.modules.users.models import User, UserSession
from app.modules.users.service import UserService
from tests._pg import transactional_session


@pytest_asyncio.fixture
async def session():
    async with transactional_session() as s:
        yield s


async def _user(session) -> User:
    u = User(email=f"cap-{uuid.uuid4().hex[:10]}@test.io", hashed_password="x", full_name="cap", role="editor")
    session.add(u)
    await session.flush()
    return u


def _svc(session, cap: int) -> UserService:
    return UserService(session, SimpleNamespace(max_sessions_per_user=cap, jwt_refresh_expire_days=30))


async def _live(session, user: User) -> list[str]:
    rows = await session.execute(
        select(UserSession.sid).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
    )
    return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_login_past_the_cap_revokes_the_least_recently_used(session):
    user = await _user(session)
    svc = _svc(session, cap=3)
    sids = []
    for i in range(5):
        sid = await svc._open_session(user)
        sids.append(sid)
        # make recency unambiguous: later logins are more recently used
        row = (await session.execute(select(UserSession).where(UserSession.sid == sid))).scalar_one()
        row.last_used_at = datetime.now(UTC) + timedelta(seconds=i)
        await session.flush()
    live = await _live(session, user)
    assert len(live) == 3
    assert sids[-1] in live, "the session just opened must survive"
    assert sids[0] not in live and sids[1] not in live, "the two oldest are the ones revoked"
    total = (await session.execute(select(UserSession).where(UserSession.user_id == user.id))).scalars().all()
    assert len(total) == 5, "revocation marks rows, it never deletes them"


@pytest.mark.asyncio
async def test_another_users_sessions_are_never_touched(session):
    a, b = await _user(session), await _user(session)
    svc = _svc(session, cap=1)
    b_sid = await svc._open_session(b)
    for _ in range(3):
        await svc._open_session(a)
    assert await _live(session, b) == [b_sid]
    assert len(await _live(session, a)) == 1


@pytest.mark.asyncio
async def test_cap_zero_disables_the_rule(session):
    user = await _user(session)
    svc = _svc(session, cap=0)
    for _ in range(6):
        await svc._open_session(user)
    assert len(await _live(session, user)) == 6
