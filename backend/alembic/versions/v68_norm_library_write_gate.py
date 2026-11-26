# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""norms: extend the corpus write-freeze to the norm library tables.

Law (canon: the corpus write-fence names ``oe_costs_item``, ``oe_norm_task`` and
``oe_norm_precedent``): v64 gated ``oe_costs_item`` and v67 the DERIVED tables
(grams, token df, precedent tokens) - but the norm library itself was never
gated, so for two of the three canon tables the fence was convention only
(BUGHUNT F16, measured on the live DB 2026-11-23). This attaches the same
``oe_corpus_write_gate()`` trigger to:

  * ``oe_norm_task``      - the norm book catalog
  * ``oe_norm_precedent`` - the анализ library
  * ``oe_norm_resrec``    - norm recipes (resource rows)

Writers must arm ``app.corpus_write`` in their transaction: the sanctioned
norm lanes already do; the admin norm editor and the BOQ norm-catalog /
"apply norm analysis" paths arm explicitly (same change set).

Revision ID: v68_norm_library_write_gate
Revises: v67_corpus_derived_gate
Create Date: 2026-11-23
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op


revision: str = "v68_norm_library_write_gate"
down_revision: Union[str, Sequence[str], None] = "v67_corpus_derived_gate"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_GATED_TABLES = (
    "oe_norm_task",
    "oe_norm_precedent",
    "oe_norm_resrec",
)


def upgrade() -> None:
    # The gate function is v67's (reports TG_TABLE_NAME); nothing to redefine.
    for table in _GATED_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_corpus_write_gate ON {table}")
        op.execute(
            f"""
            CREATE TRIGGER trg_corpus_write_gate
            BEFORE INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION oe_corpus_write_gate()
            """
        )


def downgrade() -> None:
    for table in _GATED_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_corpus_write_gate ON {table}")
