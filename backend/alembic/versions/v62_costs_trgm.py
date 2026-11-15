# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: pg_trgm + folded trigram indexes on oe_costs_item.

``GET /v1/costs/?q=…`` is the heaviest read the app serves: the
multilingual expansion alone emits several ``ILIKE ANY('%term%')`` arms
over ~23 k rows of Cyrillic text, and the fuzzy arm (``fuzzy=1``, the
client default) engages ``similarity``/``word_similarity`` ranking the
moment pg_trgm exists. On the VM - system PostgreSQL with contrib
available but never installed - nine concurrent searches held pool
connections for 80+ s each and took the whole API down behind auth
re-hydration timeouts.

This revision installs ``pg_trgm`` and two GIN trigram indexes matching
the exact fold the repository queries with
(``translate(col, _CYR_UPPER, _CYR_LOWER)`` - ``lower()`` would NOT be
picked up by the planner because the expression would not match). With
the extension present:

* every ``translate(description,…) ILIKE '%term%'`` arm can bitmap-scan
  the GIN index instead of seq-scanning the table;
* ``fuzzy_search_enabled`` flips on - the designed typo-tolerant ranking
  path, dormant only because no deployment had the extension.

Guarded everywhere: the embedded pixeltable PG ships no contrib modules,
so ``CREATE EXTENSION`` fails there - both statements run inside
exception-swallowing ``DO`` blocks and simply no-op on such installs.
Indexes are ``IF NOT EXISTS`` for idempotent re-runs.

Revision ID: v62_costs_trgm
Revises: v61_precedent_name_fold
Create Date: 2026-10-17
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v62_costs_trgm"
down_revision: Union[str, Sequence[str], None] = "v61_precedent_name_fold"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Keep in sync with costs/repository.py _CYR_UPPER / _CYR_LOWER — the
# index expression must fold exactly what the query folds.
_CYR_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁІЇЄҐ"
_CYR_LOWER = "абвгдежзийклмнопрстуфхцчшщъьюяёіїєґ"


def upgrade() -> None:
    op.execute(
        sa.text(
            "DO $$ BEGIN "
            "CREATE EXTENSION IF NOT EXISTS pg_trgm; "
            "EXCEPTION WHEN OTHERS THEN NULL; "
            "END $$"
        )
    )
    for col, name in (("description", "desc"), ("code", "code")):
        op.execute(
            sa.text(
                "DO $$ BEGIN "
                f"CREATE INDEX IF NOT EXISTS ix_oe_costs_item_{name}_trgm "
                f"ON oe_costs_item USING gin (translate({col}, "
                f"'{_CYR_UPPER}', '{_CYR_LOWER}') gin_trgm_ops); "
                "EXCEPTION WHEN OTHERS THEN NULL; "
                "END $$"
            )
        )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS ix_oe_costs_item_desc_trgm"))
    op.execute(sa.text("DROP INDEX IF EXISTS ix_oe_costs_item_code_trgm"))
    # The extension itself is left in place - dropping it could break
    # other objects that quietly came to depend on it.
