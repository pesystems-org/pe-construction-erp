# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""cost_match: hash index on oe_cost_match_pattern.query_text.

``CostMatchService._semantic_patterns`` equality-filters this TEXT column
once per scored line (and used to do so up to three times before the
patterns list was threaded through). Plain btree is unsafe - pasted bill
lines can exceed the ~2700-byte index-entry limit and would fail INSERT -
so the index is a hash index, which is exactly what the equality filter
needs.

Revision ID: v51_pattern_query_hash
Revises: v50_costs_trgm
Create Date: 2026-10-12
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v51_pattern_query_hash"
down_revision: Union[str, Sequence[str], None] = "v50_costs_trgm"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_cost_match_pattern_query_hash"


def _index_names(table: str) -> set[str]:
    return {
        idx["name"] for idx in sa.inspect(op.get_bind()).get_indexes(table)
    }


def upgrade() -> None:
    if _INDEX in _index_names("oe_cost_match_pattern"):
        return
    op.execute(
        f"CREATE INDEX {_INDEX} ON oe_cost_match_pattern USING hash (query_text)"
    )


def downgrade() -> None:
    if _INDEX in _index_names("oe_cost_match_pattern"):
        op.execute(f"DROP INDEX {_INDEX}")
