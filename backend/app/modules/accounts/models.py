# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Account ORM models.

Tables:
    oe_accounts_account     - the firm / customer that owns business rows
    oe_accounts_membership  - which account a user belongs to (exactly one)
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import GUID, Base

ACCOUNT_STATUS_ACTIVE = "active"
ACCOUNT_STATUS_SUSPENDED = "suspended"

MEMBERSHIP_ROLE_OWNER = "owner"
MEMBERSHIP_ROLE_ADMIN = "admin"
MEMBERSHIP_ROLE_MEMBER = "member"
MEMBERSHIP_ROLES: frozenset[str] = frozenset({MEMBERSHIP_ROLE_OWNER, MEMBERSHIP_ROLE_ADMIN, MEMBERSHIP_ROLE_MEMBER})


def account_slug_for(account_id: uuid.UUID) -> str:
    """The default slug of an account minted for a single user: ``acct-<12 hex>``."""
    return f"acct-{account_id.hex[:12]}"


def account_name_for(email: str) -> str:
    """The default display name of a user's own account: the e-mail local part."""
    local = (email or "").split("@", 1)[0].strip()
    return local or "account"


def _user_model():
    """The User model, imported when the mappers are configured (see AccountMembership.user)."""
    from app.modules.users.models import User

    return User


class Account(Base):
    """The unit of isolation: a firm, a customer, a workspace."""

    __tablename__ = "oe_accounts_account"

    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ACCOUNT_STATUS_ACTIVE, server_default=ACCOUNT_STATUS_ACTIVE
    )
    # Phase 4 moves branding / letterhead / module toggles here; empty until then.
    settings: Mapped[dict] = mapped_column(  # type: ignore[assignment]
        JSON, nullable=False, default=dict, server_default="{}"
    )

    # Explicit targets everywhere in this module: another mapped class named
    # ``Account`` already lives in the declarative registry (crm), so a
    # bare string or annotation-derived name is ambiguous there.
    memberships: Mapped[list[AccountMembership]] = relationship(
        lambda: AccountMembership,
        back_populates="account",
        cascade="all, delete-orphan",
        lazy="raise_on_sql",
        passive_deletes=True,
    )

    def __repr__(self) -> str:
        return f"<Account {self.slug} ({self.status})>"


class AccountMembership(Base):
    """A user's membership in an account. One row per user (v1: single account)."""

    __tablename__ = "oe_accounts_membership"
    __table_args__ = (UniqueConstraint("user_id", name="uq_oe_accounts_membership_user"),)

    account_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("oe_accounts_account.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("oe_users_user.id", ondelete="CASCADE"), nullable=False
    )
    role_in_account: Mapped[str] = mapped_column(
        String(16), nullable=False, default=MEMBERSHIP_ROLE_MEMBER, server_default=MEMBERSHIP_ROLE_MEMBER
    )

    account: Mapped[Account] = relationship(Account, back_populates="memberships", lazy="raise_on_sql")
    # Relationship to User so a membership can be built before the user row has
    # an id: the before_flush guarantee in ``accounts.service`` creates both in
    # the same flush and lets the ORM resolve the FK.
    # The target is resolved by a function, not by a name in the registry. A
    # name ("app.modules.users.models.User") only resolves when something has
    # already imported that module - true inside the running app, false in
    # every standalone script: from 2026-11-26 to 2026-11-28 the corpus feed
    # lane and the regression battery died at the first query with "failed to
    # locate a name" because they import the cost models but not the user
    # model. The function imports it at mapper-configuration time, whoever
    # is running.
    user = relationship(lambda: _user_model(), lazy="raise_on_sql")

    def __repr__(self) -> str:
        return f"<AccountMembership user={self.user_id} account={self.account_id} {self.role_in_account}>"


#: How long an invite link stays valid.
INVITE_TTL_DAYS = 7
#: Roles an account admin may hand out (the per-user RBAC role, not the membership tier).
INVITE_ROLES: frozenset[str] = frozenset({"admin", "manager", "editor", "viewer"})


class AccountInvite(Base):
    """A pending invitation into an account (team accounts, 2026-11-27).

    Only the SHA-256 of the token is stored: the link is shown once to the
    inviting admin (email delivery is not configured on every install) and a
    database read never yields a usable link. Accepting creates the user,
    places them in this account with ``role`` and marks the invite used.
    """

    __tablename__ = "oe_accounts_invite"

    account_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("oe_accounts_account.id", ondelete="CASCADE"), nullable=False, index=True
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="editor")
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    invited_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("oe_users_user.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_user_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("oe_users_user.id", ondelete="SET NULL"), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<AccountInvite {self.email} -> {self.account_id} {self.role}>"

