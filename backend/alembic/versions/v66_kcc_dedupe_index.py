"""v66 - KCC evidence dedupe index

The ``uq_costs_code_region`` constraint cannot see NULL regions:
PostgreSQL treats NULLs as non-conflicting, and ``region = NULL`` is
load-bearing (learned prices use it for all-region visibility). Every
``kcc_import`` write therefore inserted unconditionally - a re-import
of the same workbook silently doubled its evidence rows and inflated
the radar's observation counts.

The KCC code already encodes the evidence line's identity
(``kcc:{tender}:{file_sha}:{sheet}:{row}``), so code alone is the
correct dedupe key for this source. This migration first repairs any
duplicates the dead conflict target allowed, then installs a partial
unique index on ``code`` for ``kcc_import`` rows only, restoring real
ON CONFLICT semantics without touching region semantics for any other
source.

Revision ID: v66_kcc_dedupe_index
Revises: v65_corpus_kill_ledger
"""

from typing import Sequence, Union

from alembic import op


revision: str = "v66_kcc_dedupe_index"
down_revision: Union[str, Sequence[str], None] = "v65_corpus_kill_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Repair: drop duplicate evidence rows written before the index
    # existed, keeping the earliest row per deterministic code. Armed so
    # the v64 write-freeze trigger accepts the delete; identical rows,
    # no price semantics change.
    op.execute("SET LOCAL app.corpus_write = 'on'")
    op.execute(
        """
        DELETE FROM oe_costs_item t
        WHERE t.source = 'kcc_import' AND t.id NOT IN (
            SELECT min(id) FROM oe_costs_item
            WHERE source = 'kcc_import' GROUP BY code
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_kcc_code ON oe_costs_item (code)
        WHERE source = 'kcc_import'
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_kcc_code")
