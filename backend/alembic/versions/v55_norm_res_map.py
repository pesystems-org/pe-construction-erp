# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norm_expansion: oe_norm_res_map — gaudi resource -> priced corpus link.

Derived layer written by scripts/map_norm_resources.py: each oe_norm_res
row gets at most one map row (kod, group_id unique), status
resolved/ambiguous/unresolved, plus a snapshot of the matched corpus card
and the top-5 candidate list for the review UI. ``method='operator'`` rows
are operator picks and are never overwritten by auto re-runs.

Revision ID: v55_norm_res_map
Revises: v54_norm_gaudi_library
Create Date: 2026-10-15
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v55_norm_res_map"
down_revision: Union[str, Sequence[str], None] = "v54_norm_gaudi_library"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "oe_norm_res_map",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("kod", sa.String(30), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(12), nullable=False, server_default="unresolved"),
        sa.Column("method", sa.String(16), nullable=False, server_default="auto_v1"),
        sa.Column("costs_code", sa.String(40), nullable=True),
        sa.Column("score", sa.Numeric(6, 4), nullable=True),
        sa.Column("margin", sa.Numeric(6, 4), nullable=True),
        sa.Column("matched", sa.JSON(), nullable=True),
        sa.Column("candidates", sa.JSON(), nullable=False, server_default="[]"),
        sa.ForeignKeyConstraint(
            ["kod", "group_id"], ["oe_norm_res.kod", "oe_norm_res.group_id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("kod", "group_id"),
    )
    op.create_index("ix_oe_norm_res_map_kod", "oe_norm_res_map", ["kod"])
    op.create_index("ix_oe_norm_res_map_status", "oe_norm_res_map", ["status"])
    op.create_index("ix_oe_norm_res_map_costs_code", "oe_norm_res_map", ["costs_code"])


def downgrade() -> None:
    op.drop_table("oe_norm_res_map")
