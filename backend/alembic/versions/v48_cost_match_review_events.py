# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""cost_match: persisted review-hub interaction events.

Creates ``oe_cost_match_review_event`` - the append-only log of what a
reviewer *did* in the pending-review hub, distinct from what they *ruled*:
semantic word-pair verdict clicks, corpus criteria searches and the pick
that followed. The decision tables alone cannot answer "which role signals
drove this choice", which is what the scorer learns principles from.

Revision ID: v48_cost_match_review_events
Revises: v47_subcontract_agreement_contract
Create Date: 2026-10-11
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v48_cost_match_review_events"
down_revision: Union[str, Sequence[str], None] = "v47_subcontract_agreement_contract"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "oe_cost_match_review_event"


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if _TABLE in existing:
        return
    if "oe_cost_match_result" not in existing:
        # The match tables were never installed here; a dangling FK fails the
        # migration, so this is a documented no-op like the runs migration.
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("result_id", sa.String(36), nullable=False),
        sa.Column("run_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=False),
        sa.Column("event_type", sa.String(length=30), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("actor", sa.String(36), nullable=True),
        sa.ForeignKeyConstraint(
            ["result_id"],
            ["oe_cost_match_result.id"],
            name="fk_oe_cost_match_review_event_result_id",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_oe_cost_match_review_event_result_id", _TABLE, ["result_id"])
    op.create_index("ix_oe_cost_match_review_event_run_id", _TABLE, ["run_id"])
    op.create_index("ix_oe_cost_match_review_event_project_id", _TABLE, ["project_id"])
    op.create_index("ix_oe_cost_match_review_event_event_type", _TABLE, ["event_type"])
    op.create_index("ix_oe_cost_match_review_event_actor", _TABLE, ["actor"])
    op.create_index("ix_cost_match_review_event_result", _TABLE, ["result_id", "created_at"])
    op.create_index("ix_cost_match_review_event_run", _TABLE, ["run_id", "event_type"])


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if _TABLE in existing:
        op.drop_table(_TABLE)
