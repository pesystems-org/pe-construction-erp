# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: fold display-label regions into the universal (NULL) bucket.

Region on ``oe_costs_item`` is a corpus region *code* ('BG', 'BG_SOFIA',
'DE_BERLIN'), and learned rows deliberately carry NULL so every
region-scoped view admits them (``cost_match.repository._scoped`` /
``costs.repository.region_scope_clause``). An earlier write path stamped
the project's free-text *location* label instead, leaving rows tagged
``'Bulgaria'`` - a value that matches no region code, is not NULL, and
is therefore invisible to every region-scoped read (catalog picker,
autocomplete, category tree, pinned matcher calls). The empty string is
the same dead tag.

All affected rows are learned evidence (estimate_confirmed / manual_entry
/ operator-entered); the current learn paths write NULL for exactly this
class, so NULL is the correct destination - visible everywhere, pinned to
nothing.

Revision ID: v53_regionless_label_cleanup
Revises: v52_archived_project_match_cleanup
Create Date: 2026-10-13
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v53_regionless_label_cleanup"
down_revision: Union[str, Sequence[str], None] = "v52_archived_project_match_cleanup"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ``region`` is NULLable and part of the (code, region) uniqueness
    # story; NULL already means "universal" everywhere it is read.
    op.execute(
        sa.text(
            "UPDATE oe_costs_item SET region = NULL "
            "WHERE region IN ('Bulgaria', '')"
        )
    )


def downgrade() -> None:
    # Which NULL rows once said 'Bulgaria' is not recorded; the label was
    # a write-path artifact, not information worth restoring.
    pass
