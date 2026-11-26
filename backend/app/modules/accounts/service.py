# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Account service: the membership guarantee and the account lookup.

Two mechanisms, both deliberately placed where *every* path goes through:

1. **Membership guarantee** (:func:`install_membership_guarantee`): a
   ``before_flush`` listener on the sync ``Session`` class. Whenever a new
   ``User`` is about to be inserted - self-registration, admin create, OIDC
   first login, desktop bootstrap, demo seed, a test fixture - it gets a
   membership in the same flush. If the request that creates the user runs
   under an account (the caller's ``tenant_id``, bound by
   ``rls_request_context``) the new user joins *that* account as ``member``;
   otherwise a fresh account is minted with the user as ``owner``. No call
   site has to remember anything, which is the point: the 15 ``User(...)``
   construction sites in this tree would otherwise each be a place to forget.

2. **Account lookup** (:func:`account_id_for_user`): the one query the auth
   doors use to re-hydrate ``tenant_id`` from the database on every request,
   so the claim in a token is never trusted on its own.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.modules.accounts.models import (
    MEMBERSHIP_ROLE_MEMBER,
    MEMBERSHIP_ROLE_OWNER,
    Account,
    AccountMembership,
    account_name_for,
    account_slug_for,
)

logger = logging.getLogger(__name__)

_installed: set[int] = set()


def _coerce_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _inviting_account_id() -> uuid.UUID | None:
    """The account of the request creating the user, if a request is running.

    Reads the tenant bound by ``rls_request_context``. Before phase 2 that
    value was a user id; it is only honoured here when it names an existing
    account (checked by the caller), so a pre-phase token can never attach a
    new user to a nonexistent account.
    """
    try:
        from app.core import rls

        return _coerce_uuid(rls.current_request_tenant())
    except Exception:  # noqa: BLE001 - the guarantee must never fail a flush on a lookup
        return None


def new_account_for(user: Any) -> tuple[Account, AccountMembership]:
    """Build a fresh account + owner membership for ``user`` (not yet added)."""
    acc_id = uuid.uuid4()
    account = Account(id=acc_id, slug=account_slug_for(acc_id), name=account_name_for(getattr(user, "email", "")))
    membership = AccountMembership(account=account, user=user, role_in_account=MEMBERSHIP_ROLE_OWNER)
    return account, membership


def _pending_membership_users(session: Session) -> set[int]:
    """Identities of User objects that already have a membership in this flush."""
    out: set[int] = set()
    for obj in session.new:
        if isinstance(obj, AccountMembership) and obj.user is not None:
            out.add(id(obj.user))
    return out


def ensure_memberships_in_flush(session: Session) -> int:
    """Give every new ``User`` in ``session.new`` a membership. Returns how many."""
    from app.modules.users.models import User  # local: users must not import accounts at import time

    new_users = [obj for obj in session.new if isinstance(obj, User)]
    if not new_users:
        return 0
    covered = _pending_membership_users(session)
    inviting = _inviting_account_id()
    inviting_account: Account | None = None
    if inviting is not None:
        with session.no_autoflush:
            inviting_account = session.get(Account, inviting)
    created = 0
    for user in new_users:
        if id(user) in covered:
            continue
        if inviting_account is not None:
            session.add(AccountMembership(account=inviting_account, user=user, role_in_account=MEMBERSHIP_ROLE_MEMBER))
        else:
            account, membership = new_account_for(user)
            session.add(account)
            session.add(membership)
        created += 1
    return created


def install_membership_guarantee(session_class: type[Session]) -> None:
    """Register the before_flush listener once per Session class."""
    key = id(session_class)
    if key in _installed:
        return
    _installed.add(key)

    @event.listens_for(session_class, "before_flush")
    def _guarantee(session: Session, flush_context, instances) -> None:  # noqa: ANN001, ARG001
        try:
            n = ensure_memberships_in_flush(session)
        except Exception:  # noqa: BLE001
            # A failure here MUST propagate: a user without an account is the
            # state this guarantee exists to make impossible.
            logger.exception("account membership guarantee failed during flush")
            raise
        if n:
            logger.debug("account membership guarantee: %d new user(s) placed", n)


async def account_id_for_user(session: AsyncSession, user_id: uuid.UUID | str) -> uuid.UUID | None:
    """The account a user belongs to, or ``None`` (pre-backfill row)."""
    uid = _coerce_uuid(user_id)
    if uid is None:
        return None
    row = (await session.execute(select(AccountMembership.account_id).where(AccountMembership.user_id == uid))).first()
    return _coerce_uuid(row[0]) if row else None


async def ensure_membership(session: AsyncSession, user: Any) -> uuid.UUID:
    """Return the user's account id, creating an owner account if none exists.

    The runtime self-heal for rows that predate the backfill (an install that
    never ran alembic): called at token mint so a login always yields a claim.
    """
    existing = await account_id_for_user(session, user.id)
    if existing is not None:
        return existing
    account, membership = new_account_for(user)
    session.add(account)
    session.add(membership)
    await session.flush()
    logger.info("account membership self-heal: user %s -> account %s", user.id, account.id)
    return account.id
