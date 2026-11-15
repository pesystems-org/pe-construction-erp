# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: deletion tombstones for oe_costs_item.

Operator deletes were advisory: feed/upsert paths flipped ``is_active``
back on and ``load_corpus_bg``'s wipe forgot them outright.
``oe_costs_tombstone`` survives the wipe (no FK into the table) and
records the deleted claim so automatic writers can skip it.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v63_costs_tombstones"
down_revision: Union[str, Sequence[str], None] = "v62_costs_trgm"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS oe_costs_tombstone (
                id uuid PRIMARY KEY,
                source varchar(50) NOT NULL,
                code varchar(100) NOT NULL,
                region varchar(50),
                desc_key text NOT NULL DEFAULT '',
                unit varchar(20) NOT NULL DEFAULT '',
                rate varchar(50) NOT NULL DEFAULT '',
                currency varchar(10) NOT NULL DEFAULT '',
                deleted_by uuid,
                deleted_at timestamptz NOT NULL DEFAULT now(),
                created_at timestamptz NOT NULL DEFAULT now(),
                updated_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_costs_tombstone_key "
            "ON oe_costs_tombstone (source, code, coalesce(region,''))"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS ix_costs_tombstone_claim "
            "ON oe_costs_tombstone (source, unit, rate, currency)"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS ix_costs_tombstone_source "
            "ON oe_costs_tombstone (source)"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS oe_costs_tombstone"))
