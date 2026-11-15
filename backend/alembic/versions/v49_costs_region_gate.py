# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: admin on/off switch for loaded regional cost bases.

Creates ``oe_costs_region_gate`` - one row per region the admin has
switched OFF. The row stores the ids that were already inactive when the
region was disabled so re-enable restores exactly the gate-hidden set and
never resurrects an item an operator deleted by hand.

Revision ID: v49_costs_region_gate
Revises: v48_cost_match_review_events
Create Date: 2026-10-11
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v49_costs_region_gate"
down_revision: Union[str, Sequence[str], None] = "v48_cost_match_review_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "oe_costs_region_gate"


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if _TABLE in existing:
        return
    op.create_table(
        _TABLE,
        # id + timestamps mirror every other table (GUID = varchar(36)).
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("region", sa.String(50), nullable=False, unique=True),
        sa.Column("pre_inactive_ids", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("disabled_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("disabled_by", sa.String(36), nullable=True),
    )
    op.create_index("ix_costs_region_gate_region", _TABLE, ["region"], unique=True)


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if _TABLE in existing:
        op.drop_table(_TABLE)
