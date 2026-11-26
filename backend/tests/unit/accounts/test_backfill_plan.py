"""Phase 2 (audit 2026-11-26): the pure backfill plan alembic v69 executes."""

from __future__ import annotations

import uuid

from app.modules.accounts.backfill import UserRow, plan_backfill
from app.modules.accounts.models import MEMBERSHIP_ROLE_OWNER, account_name_for, account_slug_for


def _u(email: str, role: str = "editor", active: bool = True, member: bool = False) -> UserRow:
    return UserRow(id=uuid.uuid4(), email=email, role=role, is_active=active, has_membership=member)


def test_no_users_is_an_empty_plan():
    assert plan_backfill([]).is_empty


def test_one_active_admin_gets_own_account_and_platform_flag():
    admin = _u("x@tenderops.io", role="admin")
    plan = plan_backfill([admin])
    assert len(plan.accounts) == 1 and len(plan.memberships) == 1
    acc, mem = plan.accounts[0], plan.memberships[0]
    assert mem.user_id == admin.id and mem.account_id == acc.id and mem.role_in_account == MEMBERSHIP_ROLE_OWNER
    assert acc.slug == account_slug_for(acc.id) and acc.name == "x"
    assert plan.platform_admins == (admin.id,)


def test_each_user_gets_a_separate_account():
    a, b = _u("a@firm.example", role="admin"), _u("b@firm.example")
    plan = plan_backfill([a, b])
    assert len({m.account_id for m in plan.memberships}) == 2
    assert plan.platform_admins == (a.id,)


def test_inactive_admin_is_not_a_platform_admin():
    plan = plan_backfill([_u("dead@test.io", role="admin", active=False)])
    assert plan.platform_admins == ()
    assert len(plan.accounts) == 1  # still gets an account: the row exists


def test_existing_membership_is_left_alone():
    plan = plan_backfill([_u("m@firm.example", member=True)])
    assert plan.accounts == () and plan.memberships == ()


def test_account_name_falls_back_when_email_is_odd():
    assert account_name_for("") == "account"
    assert account_name_for("@nolocal.example") == "account"
    assert account_name_for("ivan@x.bg") == "ivan"
