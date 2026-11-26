# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Pure backfill plan for existing users (alembic v69 and tests share it).

Rules, as confirmed by the operator on 2026-11-26:
* every user without a membership gets an account of their own, as ``owner``;
* every *active* ``role == "admin"`` user becomes a platform admin - today
  every admin is platform-level, so this writes the status quo down rather
  than widening anything.

No I/O here. The migration feeds rows in and executes the actions it gets
back; the unit tests check the plan on small inputs.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from app.modules.accounts.models import MEMBERSHIP_ROLE_OWNER, account_name_for, account_slug_for


@dataclass(frozen=True)
class UserRow:
    id: uuid.UUID
    email: str
    role: str
    is_active: bool
    has_membership: bool


@dataclass(frozen=True)
class NewAccount:
    id: uuid.UUID
    slug: str
    name: str


@dataclass(frozen=True)
class NewMembership:
    account_id: uuid.UUID
    user_id: uuid.UUID
    role_in_account: str


@dataclass(frozen=True)
class BackfillPlan:
    accounts: tuple[NewAccount, ...]
    memberships: tuple[NewMembership, ...]
    platform_admins: tuple[uuid.UUID, ...]

    @property
    def is_empty(self) -> bool:
        return not (self.accounts or self.memberships or self.platform_admins)


def plan_backfill(users: list[UserRow]) -> BackfillPlan:
    """Decide what rows to create for the given users. Deterministic per input.

    Account ids are minted here (uuid4) so the slug and the membership agree
    without a round trip; the migration inserts exactly what it is handed.
    """
    accounts: list[NewAccount] = []
    memberships: list[NewMembership] = []
    platform_admins: list[uuid.UUID] = []
    for u in users:
        if not u.has_membership:
            acc_id = uuid.uuid4()
            accounts.append(NewAccount(id=acc_id, slug=account_slug_for(acc_id), name=account_name_for(u.email)))
            memberships.append(NewMembership(account_id=acc_id, user_id=u.id, role_in_account=MEMBERSHIP_ROLE_OWNER))
        if u.is_active and u.role == "admin":
            platform_admins.append(u.id)
    return BackfillPlan(tuple(accounts), tuple(memberships), tuple(platform_admins))
