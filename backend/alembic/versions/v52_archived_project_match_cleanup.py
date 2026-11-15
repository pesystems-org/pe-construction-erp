# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""cost_match + ai_estimator: purge run artifacts under archived projects.

``delete_project`` soft-archives the project row, so the ``ondelete=CASCADE``
FK on ``oe_cost_match_run.project_id`` / ``oe_ai_estimator_run.project_id``
never fires - and until now the service only hard-deleted task-type
children, so every match run, pending review result, decision and AI
estimator run survived the delete. The review hub kept showing zombie
cards ("9 awaiting a human") for a project that no longer exists.

The service now deletes these trees on archive; this migration cleans the
rows archived projects already left behind. Deleting the run rows cascades
at the DB level through results, decisions, review events, groups, steps
and intakes - one DELETE per parent table covers the whole tree.

Revision ID: v52_archived_project_match_cleanup
Revises: v51_pattern_query_hash
Create Date: 2026-10-13
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v52_archived_project_match_cleanup"
down_revision: Union[str, Sequence[str], None] = "v51_pattern_query_hash"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    archived = sa.text(
        "SELECT id FROM oe_projects_project WHERE status = 'archived'"
    )
    for table in ("oe_cost_match_run", "oe_ai_estimator_run"):
        op.execute(
            sa.text(
                f"DELETE FROM {table} WHERE project_id IN ({archived.text})"
            )
        )


def downgrade() -> None:
    # The deleted rows are unrecoverable by construction - that is the
    # point of the cleanup.
    pass
