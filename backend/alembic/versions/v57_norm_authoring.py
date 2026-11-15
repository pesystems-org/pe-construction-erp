# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norm_expansion: operator norm authoring.

Adds ``origin`` to oe_norm_task / oe_norm_res ('library' = the Gaudy
export, 'operator' = authored in the hub) and ``edited`` on oe_norm_task
(library row corrected by an operator). The importer's wipe+reload
preserves operator-authored and edited rows — source rows stay pristine
evidence, operator work is never silently wiped.

Revision ID: v57_norm_authoring
Revises: v56_norm_task_gram
Create Date: 2026-10-17
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v57_norm_authoring"
down_revision: Union[str, Sequence[str], None] = "v56_norm_task_gram"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "oe_norm_task",
        sa.Column("origin", sa.String(16), nullable=False, server_default="library"),
    )
    op.add_column(
        "oe_norm_task",
        sa.Column("edited", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "oe_norm_res",
        sa.Column("origin", sa.String(16), nullable=False, server_default="library"),
    )


def downgrade() -> None:
    op.drop_column("oe_norm_res", "origin")
    op.drop_column("oe_norm_task", "edited")
    op.drop_column("oe_norm_task", "origin")
