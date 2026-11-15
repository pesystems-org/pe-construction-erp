# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norm_expansion: oe_norm_precedent — the аналог layer.

Real priced analyses observed on delivered objects. One row = one
distinct analysis content (sha-keyed): the шифър it prices (nullable —
фирмени анализи have none), the recipe rows with the bidder's real
rates, the начисления ladder, and the bill positions it reconciled to.

This is evidence, not authority: a precedent never overwrites the
library recipe — it is what a real bid actually charged for the same
work, retrievable per шифър for the "всички участия" view.

Revision ID: v59_norm_precedents
Revises: v58_norm_res_edited
Create Date: 2026-10-17
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "v59_norm_precedents"
down_revision: Union[str, Sequence[str], None] = "v58_norm_res_edited"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "oe_norm_precedent",
        sa.Column("jifwr", sa.String(length=20), nullable=True),
        sa.Column("name", sa.Text(), nullable=False, server_default=""),
        sa.Column("unit", sa.String(length=30), nullable=False, server_default=""),
        sa.Column("resources", JSONB(), nullable=False, server_default="[]"),
        sa.Column("charges", JSONB(), nullable=False, server_default="{}"),
        sa.Column("direct_total", sa.Numeric(18, 6), nullable=True),
        sa.Column("total", sa.Numeric(18, 6), nullable=True),
        sa.Column("source_doc", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("source_obj", sa.Text(), nullable=False, server_default=""),
        sa.Column("instance_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("bill_refs", JSONB(), nullable=False, server_default="[]"),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("content_hash", name="uq_oe_norm_precedent_hash"),
    )
    op.create_index("ix_oe_norm_precedent_jifwr", "oe_norm_precedent", ["jifwr"])


def downgrade() -> None:
    op.drop_index("ix_oe_norm_precedent_jifwr", table_name="oe_norm_precedent")
    op.drop_table("oe_norm_precedent")
