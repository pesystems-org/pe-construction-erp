# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""accounts: Account entity, one membership per user, platform-admin flag (audit phase 2).

Security audit 2026-11-26 (SECURITY_AUDIT_2026-11-26.md §2b). The app was
single-tenant by construction: "tenant" was the user id and nothing named the
firm a user works for. This adds:

  * ``oe_accounts_account``     - the unit of isolation
  * ``oe_accounts_membership``  - exactly one per user (UNIQUE user_id)
  * ``oe_users_user.is_platform_admin`` - cross-account power, distinct from
    ``role == "admin"`` which phase 3 turns into "admin of my account"

Backfill (pure plan in ``app.modules.accounts.backfill``, shared with the unit
tests): every user without a membership gets an account of their own as
``owner``; every active ``role == "admin"`` user at migration time becomes a
platform admin - the status quo written down. Idempotent: re-running creates
nothing for users that already have a membership and only sets the flag.

Behaviour-preserving: no filter or bypass reads these tables yet.

Revision ID: v69_accounts_and_platform_admin
Revises: v68_norm_library_write_gate
Create Date: 2026-11-26
"""
from __future__ import annotations

import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v69_accounts_and_platform_admin"
down_revision: Union[str, Sequence[str], None] = "v68_norm_library_write_gate"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACCOUNT = "oe_accounts_account"
MEMBERSHIP = "oe_accounts_membership"
USERS = "oe_users_user"


def _insp():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return name in _insp().get_table_names()


def _has_column(table: str, column: str) -> bool:
    return _has_table(table) and any(c["name"] == column for c in _insp().get_columns(table))


# data-rewrite-ack: table=oe_accounts_account,oe_accounts_membership growth=bounded rows=one per existing user, created once
# boot-repair: gap - create_all builds the two tables and the heal adds the column with its server default, but only this migration backfills memberships; the runtime self-heal (ensure_membership at token mint) covers an install that never runs alembic
def upgrade() -> None:
    bind = op.get_bind()

    if not _has_table(ACCOUNT):
        op.create_table(
            ACCOUNT,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("slug", sa.String(64), nullable=False),
            sa.Column("name", sa.String(255), nullable=False, server_default=""),
            sa.Column("status", sa.String(16), nullable=False, server_default="active"),
            sa.Column("settings", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_oe_accounts_account_slug", ACCOUNT, ["slug"], unique=True)

    if not _has_table(MEMBERSHIP):
        op.create_table(
            MEMBERSHIP,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("account_id", sa.String(36), sa.ForeignKey(f"{ACCOUNT}.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.String(36), sa.ForeignKey(f"{USERS}.id", ondelete="CASCADE"), nullable=False),
            sa.Column("role_in_account", sa.String(16), nullable=False, server_default="member"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", name="uq_oe_accounts_membership_user"),
        )
        op.create_index("ix_oe_accounts_membership_account_id", MEMBERSHIP, ["account_id"])
        op.create_index("ix_oe_accounts_membership_user_id", MEMBERSHIP, ["user_id"])

    if not _has_column(USERS, "is_platform_admin"):
        op.add_column(
            USERS,
            sa.Column("is_platform_admin", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )

    # ── Backfill through the shared pure plan ──────────────────────────────
    from app.modules.accounts.backfill import UserRow, plan_backfill

    rows = bind.execute(
        sa.text(
            f"SELECT u.id, u.email, u.role, u.is_active, "
            f"EXISTS (SELECT 1 FROM {MEMBERSHIP} m WHERE m.user_id = u.id) AS has_membership "
            f"FROM {USERS} u"
        )
    ).fetchall()
    users = [
        UserRow(id=uuid.UUID(str(r[0])), email=r[1] or "", role=r[2] or "", is_active=bool(r[3]), has_membership=bool(r[4]))
        for r in rows
    ]
    plan = plan_backfill(users)
    if plan.is_empty:
        return

    for acc in plan.accounts:
        bind.execute(
            sa.text(f"INSERT INTO {ACCOUNT} (id, slug, name, status, settings) VALUES (:id, :slug, :name, 'active', '{{}}')"),
            {"id": str(acc.id), "slug": acc.slug, "name": acc.name},
        )
    for m in plan.memberships:
        bind.execute(
            sa.text(
                f"INSERT INTO {MEMBERSHIP} (id, account_id, user_id, role_in_account) "
                f"VALUES (:id, :account_id, :user_id, :role)"
            ),
            {"id": str(uuid.uuid4()), "account_id": str(m.account_id), "user_id": str(m.user_id), "role": m.role_in_account},
        )
    if plan.platform_admins:
        bind.execute(
            sa.text(f"UPDATE {USERS} SET is_platform_admin = true WHERE id IN :ids").bindparams(
                sa.bindparam("ids", expanding=True)
            ),
            {"ids": [str(u) for u in plan.platform_admins]},
        )


def downgrade() -> None:
    if _has_column(USERS, "is_platform_admin"):
        op.drop_column(USERS, "is_platform_admin")
    if _has_table(MEMBERSHIP):
        op.drop_table(MEMBERSHIP)
    if _has_table(ACCOUNT):
        op.drop_table(ACCOUNT)
