"""Team accounts: ``oe_accounts_invite`` (invite people into an account).

2026-11-27. One row per invitation: account, email, role, the SHA-256 of the
link token (the token itself is never stored), who invited, expiry, and when it
was accepted or revoked. Created only if absent (the boot heal may already have
created it from the model on an install that ran the new code first).

Revision ID: v75_account_invites
Revises: v74_project_foreign_keys
Create Date: 2026-11-27
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v75_account_invites"
down_revision: Union[str, Sequence[str], None] = "v74_project_foreign_keys"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "oe_accounts_invite"


def upgrade() -> None:
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("oe_accounts_account.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("role", sa.String(50), nullable=False, server_default="editor"),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("invited_by_user_id", sa.String(36), sa.ForeignKey("oe_users_user.id", ondelete="SET NULL"), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_user_id", sa.String(36), sa.ForeignKey("oe_users_user.id", ondelete="SET NULL"), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("token_hash", name="uq_oe_accounts_invite_token_hash"),
    )
    op.create_index("ix_oe_accounts_invite_account_id", TABLE, ["account_id"])
    op.create_index("ix_oe_accounts_invite_email", TABLE, ["email"])


def downgrade() -> None:
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(TABLE)
