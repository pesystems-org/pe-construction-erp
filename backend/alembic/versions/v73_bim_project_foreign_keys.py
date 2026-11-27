"""BIM tables get a real foreign key to their project; dead rows go first.

Audit 2026-11-27. ``oe_bim_model``, ``oe_bim_element_group``,
``oe_bim_federation`` and ``oe_bim_quantity_map`` carried ``project_id``
without a foreign key. Deleting a project (the user purge of 2026-11-26
deleted the projects of 544 users) left their BIM rows behind: on the live
install 67 of 68 models pointed at no project, with 9,763 elements and 48 BOQ
links hanging off them, and the files stayed on disk.

Rule: per table, rows whose ``project_id`` names no existing project are
deleted (children of ``oe_bim_model`` follow through their existing CASCADE
foreign keys), then ``FOREIGN KEY (project_id) REFERENCES oe_projects_project
ON DELETE CASCADE`` is added if absent - the same ondelete the models now
declare, so the next project deletion takes its BIM rows with it.

The local install archived the deleted rows first
(``_backups/bim_orphans_20261127/*.csv``); other installs rely on the dump
taken before the deploy. Downgrade drops the constraints; deleted rows are
not restored (they referenced nothing).

Revision ID: v73_bim_project_foreign_keys
Revises: v72_drop_duplicate_indexes
Create Date: 2026-11-27
"""
from __future__ import annotations

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v73_bim_project_foreign_keys"
down_revision: Union[str, Sequence[str], None] = "v72_drop_duplicate_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.v73")

PROJECT = "oe_projects_project"
TABLES = ("oe_bim_model", "oe_bim_element_group", "oe_bim_federation", "oe_bim_quantity_map")


def _fk_name(table: str) -> str:
    return f"fk_{table}_project_id_{PROJECT}"


def _has_project_fk(insp, table: str) -> bool:
    return any(
        fk.get("referred_table") == PROJECT and fk.get("constrained_columns") == ["project_id"]
        for fk in insp.get_foreign_keys(table)
    )


# data-rewrite-ack: table=oe_bim_model,oe_bim_element_group,oe_bim_federation,oe_bim_quantity_map growth=bounded rows=delete rows whose project no longer exists, once
# boot-repair: gap - the boot heal adds missing constraints only on a clean table; orphan rows would make it fail, so they are cleared here first
def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())
    for table in TABLES:
        if table not in existing:
            continue
        n = bind.execute(
            sa.text(
                f"DELETE FROM {table} x WHERE x.project_id IS NOT NULL "
                f"AND NOT EXISTS (SELECT 1 FROM {PROJECT} p WHERE p.id = x.project_id)"
            )
        ).rowcount
        if n:
            log.info("v73 %s: %d row(s) pointing at no project removed", table, n)
        if not _has_project_fk(sa.inspect(bind), table):
            op.create_foreign_key(_fk_name(table), table, PROJECT, ["project_id"], ["id"], ondelete="CASCADE")
            log.info("v73 %s: foreign key to %s added (ON DELETE CASCADE)", table, PROJECT)


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for table in TABLES:
        for fk in insp.get_foreign_keys(table):
            if fk.get("name") == _fk_name(table):
                op.drop_constraint(_fk_name(table), table, type_="foreignkey")
