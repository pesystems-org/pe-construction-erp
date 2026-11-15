# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norm_expansion: edited flag on oe_norm_res.

Operator corrections to library resource rows (name/unit/price) carry
``edited`` the same way oe_norm_task does: the importer preserves the
operator version across reloads, the raw CSV stays pristine evidence.

Revision ID: v58_norm_res_edited
Revises: v57_norm_authoring
Create Date: 2026-10-17
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v58_norm_res_edited"
down_revision: Union[str, Sequence[str], None] = "v57_norm_authoring"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "oe_norm_res",
        sa.Column("edited", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("oe_norm_res", "edited")
