"""Team accounts: invite people into an account and manage its members (2026-11-27).

The account model already allows many users per account (``AccountMembership``,
one row per user). This module adds the missing ways in and around:

* an account admin invites an email with a role; the link carries a random
  token, only its SHA-256 is stored, and the link is returned once (email
  delivery is optional on this platform, so the admin copies it);
* the invited person opens the link, sets a name and password, and becomes an
  active user of THAT account with the invited role - the closed public
  registration does not apply, the invite is the authorisation;
* an account admin changes a member's role or (de)activates them; the last
  active admin of an account can be neither demoted nor deactivated.

"Account admin" is ``role == 'admin'`` inside the account (phase 3); a
platform administrator may act on any account. Every query here is filtered by
account id explicitly - users, accounts and invites are platform tables the
ORM account filter does not narrow.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.accounts.models import (
    INVITE_ROLES,
    INVITE_TTL_DAYS,
    MEMBERSHIP_ROLE_MEMBER,
    Account,
    AccountInvite,
    AccountMembership,
)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Caller:
    user_id: uuid.UUID
    account_id: uuid.UUID
    is_account_admin: bool
    is_platform_admin: bool


def caller_from_payload(payload: dict[str, Any]) -> Caller:
    """The DB-hydrated auth payload as a team-management caller."""
    try:
        user_id = uuid.UUID(str(payload.get("sub")))
        account_id = uuid.UUID(str(payload.get("tenant_id")))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No account on this session") from exc
    return Caller(
        user_id=user_id,
        account_id=account_id,
        is_account_admin=payload.get("role") == "admin",
        is_platform_admin=bool(payload.get("is_platform_admin")),
    )


def require_admin(caller: Caller) -> None:
    if not (caller.is_account_admin or caller.is_platform_admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account administrator required")


# ── Overview ──────────────────────────────────────────────────────────────


async def account_overview(session: AsyncSession, caller: Caller) -> dict[str, Any]:
    from app.modules.users.models import User

    account = await session.get(Account, caller.account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    rows = (
        await session.execute(
            select(User, AccountMembership.role_in_account)
            .join(AccountMembership, AccountMembership.user_id == User.id)
            .where(AccountMembership.account_id == caller.account_id, User.deleted_at.is_(None))
            .order_by(User.created_at)
        )
    ).all()
    members = [
        {
            "user_id": str(u.id),
            "email": u.email,
            "full_name": u.full_name or "",
            "role": u.role,
            "membership": tier,
            "is_active": bool(u.is_active),
            "is_me": u.id == caller.user_id,
            "last_login_at": getattr(u, "last_login_at", None),
        }
        for u, tier in rows
    ]
    return {
        "account": {"id": str(account.id), "name": account.name, "slug": account.slug},
        "me": {
            "user_id": str(caller.user_id),
            "is_account_admin": caller.is_account_admin,
            "is_platform_admin": caller.is_platform_admin,
        },
        "members": members,
    }


async def rename_account(session: AsyncSession, caller: Caller, name: str) -> Account:
    require_admin(caller)
    account = await session.get(Account, caller.account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    account.name = name.strip()[:255]
    await session.flush()
    return account


# ── Invites ───────────────────────────────────────────────────────────────


def _invite_state(invite: AccountInvite) -> str:
    if invite.accepted_at is not None:
        return "accepted"
    if invite.revoked_at is not None:
        return "revoked"
    if _aware(invite.expires_at) <= _now():
        return "expired"
    return "pending"


def invite_view(invite: AccountInvite) -> dict[str, Any]:
    return {
        "id": str(invite.id),
        "email": invite.email,
        "role": invite.role,
        "state": _invite_state(invite),
        "expires_at": _aware(invite.expires_at),
        "created_at": _aware(invite.created_at),
    }


async def create_invite(session: AsyncSession, caller: Caller, email: str, role: str) -> tuple[AccountInvite, str]:
    """Create an invite; returns it with the one-time token (never stored)."""
    from app.modules.users.models import User

    require_admin(caller)
    email = email.strip().lower()
    if role not in INVITE_ROLES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown role {role!r}")
    if role == "admin" and not (caller.is_account_admin or caller.is_platform_admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only an admin can invite an admin")
    exists = (await session.execute(select(User.id).where(func.lower(User.email) == email))).first()
    if exists is not None:
        # Moving an existing user (and their data) between accounts is a
        # platform-admin decision, not something an invite can do silently.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email already has an account on this platform",
        )
    # One open invite per email per account: re-inviting replaces the old link.
    await session.execute(
        update(AccountInvite)
        .where(
            AccountInvite.account_id == caller.account_id,
            func.lower(AccountInvite.email) == email,
            AccountInvite.accepted_at.is_(None),
            AccountInvite.revoked_at.is_(None),
        )
        .values(revoked_at=_now())
    )
    token = secrets.token_urlsafe(32)
    invite = AccountInvite(
        account_id=caller.account_id,
        email=email,
        role=role,
        token_hash=_hash(token),
        invited_by_user_id=caller.user_id,
        expires_at=_now() + timedelta(days=INVITE_TTL_DAYS),
    )
    session.add(invite)
    await session.flush()
    return invite, token


async def list_invites(session: AsyncSession, caller: Caller) -> list[AccountInvite]:
    require_admin(caller)
    rows = await session.execute(
        select(AccountInvite)
        .where(
            AccountInvite.account_id == caller.account_id,
            AccountInvite.accepted_at.is_(None),
            AccountInvite.revoked_at.is_(None),
        )
        .order_by(AccountInvite.created_at.desc())
    )
    return list(rows.scalars().all())


async def revoke_invite(session: AsyncSession, caller: Caller, invite_id: uuid.UUID) -> None:
    require_admin(caller)
    invite = await session.get(AccountInvite, invite_id)
    if invite is None or invite.account_id != caller.account_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found")
    if invite.accepted_at is None and invite.revoked_at is None:
        invite.revoked_at = _now()
        await session.flush()


async def _open_invite(session: AsyncSession, token: str) -> AccountInvite:
    invite = (
        await session.execute(select(AccountInvite).where(AccountInvite.token_hash == _hash(token)))
    ).scalar_one_or_none()
    if invite is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This invitation link is not valid")
    state = _invite_state(invite)
    if state != "pending":
        raise HTTPException(status_code=status.HTTP_410_GONE, detail=f"This invitation is {state}")
    return invite


async def lookup_invite(session: AsyncSession, token: str) -> dict[str, Any]:
    from app.modules.users.models import User

    invite = await _open_invite(session, token)
    account = await session.get(Account, invite.account_id)
    inviter = await session.get(User, invite.invited_by_user_id) if invite.invited_by_user_id else None
    return {
        "email": invite.email,
        "role": invite.role,
        "account_name": account.name if account else "",
        "invited_by": (inviter.full_name or inviter.email) if inviter else "",
        "expires_at": _aware(invite.expires_at),
    }


async def accept_invite(session: AsyncSession, token: str, full_name: str, password: str) -> Any:
    """Create the invited user inside the inviting account. Returns the user."""
    from app.modules.users.models import User
    from app.modules.users.service import hash_password

    invite = await _open_invite(session, token)
    exists = (await session.execute(select(User.id).where(func.lower(User.email) == invite.email))).first()
    if exists is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This email already has an account")
    account = await session.get(Account, invite.account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="The inviting account no longer exists")
    user = User(
        email=invite.email,
        hashed_password=hash_password(password),
        full_name=full_name,
        role=invite.role,
        is_active=True,
        metadata_={"registration": {"created_by": "invite", "invite_id": str(invite.id)}},
    )
    session.add(user)
    # The membership rides in the same flush, so the membership guarantee sees
    # this user as placed and does not mint a personal account for them.
    session.add(AccountMembership(account=account, user=user, role_in_account=MEMBERSHIP_ROLE_MEMBER))
    await session.flush()
    invite.accepted_at = _now()
    invite.accepted_user_id = user.id
    await session.flush()
    return user


# ── Members ───────────────────────────────────────────────────────────────


async def _member(session: AsyncSession, caller: Caller, user_id: uuid.UUID) -> Any:
    from app.modules.users.models import User

    row = (
        await session.execute(
            select(User)
            .join(AccountMembership, AccountMembership.user_id == User.id)
            .where(AccountMembership.account_id == caller.account_id, User.id == user_id, User.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    return row


async def _active_admins(session: AsyncSession, account_id: uuid.UUID) -> int:
    from app.modules.users.models import User

    return (
        await session.execute(
            select(func.count())
            .select_from(User)
            .join(AccountMembership, AccountMembership.user_id == User.id)
            .where(
                AccountMembership.account_id == account_id,
                User.role == "admin",
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
        )
    ).scalar_one()


async def update_member(
    session: AsyncSession, caller: Caller, user_id: uuid.UUID, *, role: str | None, is_active: bool | None
) -> Any:
    from app.modules.users.models import UserSession

    require_admin(caller)
    user = await _member(session, caller, user_id)
    if role is not None and role not in INVITE_ROLES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Unknown role {role!r}")
    loses_admin = user.role == "admin" and user.is_active and (
        (role is not None and role != "admin") or is_active is False
    )
    if loses_admin and await _active_admins(session, caller.account_id) <= 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account needs at least one active administrator",
        )
    if role is not None and role != user.role:
        user.role = role
    if is_active is not None and is_active != user.is_active:
        user.is_active = is_active
        if not is_active:
            # A deactivated member is signed out everywhere, now.
            await session.execute(
                update(UserSession)
                .where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
                .values(revoked_at=_now())
            )
    await session.flush()
    return user
