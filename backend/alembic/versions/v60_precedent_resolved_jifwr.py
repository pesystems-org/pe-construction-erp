# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norm_expansion: oe_norm_precedent resolved_jifwr — the УСН anchor.

``jifwr`` is the шифър the document itself declares. ``resolved_jifwr``
is the norm library's own verdict: the analysis name + unit scored
through ``gaudi_analysis.norm_candidates`` and anchored on a real
oe_norm_task row. Submitter wording varies ('монтаж на уличен стълб'
vs 'направа на уличен стълб') but both resolve to the same шифър —
that key is what lets a precedent recipe canon-price a KCC line even
when the texts share no bytes.

``resolve_score`` keeps the anchoring score so downstream ranking can
distinguish a confident anchor from a guess.

Revision ID: v60_precedent_resolved
Revises: v59_norm_precedents
Create Date: 2026-10-17
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v60_precedent_resolved"
down_revision: Union[str, Sequence[str], None] = "v59_norm_precedents"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "oe_norm_precedent",
        sa.Column("resolved_jifwr", sa.String(length=20), nullable=True),
    )
    op.add_column(
        "oe_norm_precedent",
        sa.Column("resolve_score", sa.Numeric(10, 4), nullable=True),
    )
    op.create_index(
        "ix_oe_norm_precedent_resolved",
        "oe_norm_precedent",
        ["resolved_jifwr"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_oe_norm_precedent_resolved", table_name="oe_norm_precedent"
    )
    op.drop_column("oe_norm_precedent", "resolve_score")
    op.drop_column("oe_norm_precedent", "resolved_jifwr")
