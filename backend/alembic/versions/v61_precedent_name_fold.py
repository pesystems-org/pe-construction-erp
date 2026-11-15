# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norm_expansion: oe_norm_precedent.name_fold — stored Cyrillic fold.

``precedent_candidates`` recalled typed/browse hits with
``translate(name, <cyru>, <cyrl>) LIKE :tok`` so a lowercase query
matched uppercase анализи under the cluster's C locale. Correct, but
the planner re-ran translate() on every row per token — ~95% of a
~200-1,800ms scan was the fold itself (measured: translate+LIKE 0.18s
vs raw LIKE 0.01s on 21k rows).

``name_fold`` stores the same expression once per row
(``GENERATED ALWAYS ... STORED`` — ``translate`` is immutable), so the
recall clauses become plain ``name_fold LIKE :tok`` with identical
result sets and ~10-20ms scans. No pg_trgm dependency: the embedded
PG build ships no contrib extensions.

Revision ID: v61_precedent_name_fold
Revises: v60_precedent_resolved
Create Date: 2026-10-17
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v61_precedent_name_fold"
down_revision: Union[str, Sequence[str], None] = "v60_precedent_resolved"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Keep in sync with gaudi_analysis._CYR_UPPER / _CYR_LOWER — the SQL
# expression must fold exactly what the code folds, or recall diverges.
_CYR_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁЫЭ"
_CYR_LOWER = "абвгдежзийклмнопрстуфхцчшщъьюяёыэ"


def upgrade() -> None:
    # IF NOT EXISTS on both: the boot-time schema heal (postgres_auto_migrate)
    # also knows how to add generated columns and may already have created
    # this one on databases where it runs before ``alembic upgrade head``.
    op.execute(
        sa.text(
            "ALTER TABLE oe_norm_precedent ADD COLUMN IF NOT EXISTS "
            "name_fold text GENERATED ALWAYS AS (translate(name, "
            f"'{_CYR_UPPER}', '{_CYR_LOWER}')) STORED"
        )
    )
    # Plain btree for prefix-shaped lookups (code search uses
    # resolved_jifwr; name_fold's LIKE '%…%' cannot use it, but the
    # index is cheap and lets future exact/prefix folds hit the column
    # without a seq scan).
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS ix_oe_norm_precedent_name_fold "
            "ON oe_norm_precedent (name_fold)"
        )
    )


def downgrade() -> None:
    op.drop_index(
        "ix_oe_norm_precedent_name_fold", table_name="oe_norm_precedent"
    )
    op.drop_column("oe_norm_precedent", "name_fold")
