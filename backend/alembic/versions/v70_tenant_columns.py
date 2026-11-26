# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""accounts: ``tenant_id`` on the project and every non-project business table (audit phase 3).

Security audit 2026-11-26 §2c. The set of tables and each table's backfill
source come from ONE rule over the ORM metadata
(``app.modules.accounts.scope.tenant_scoped_tables``), the same rule the app
uses at boot to map the column, so the database and the models cannot
disagree about which tables are scoped:

  * ``project``  - ``oe_projects_project``: account of ``owner_id``, then NOT NULL
  * ``owner``    - tables with an owner/creator column: account of that user
  * ``rekey``    - tables that already carried a user-keyed ``tenant_id``:
                   user -> that user's account (rows that do not name a user
                   are left as they are)
  * ``root``     - company-wide roots with no owner (equipment, supplier
                   catalogs, fx, ...): the sole existing account when exactly
                   one exists, else left NULL (= shared) and reported

Idempotent: columns, FKs and indexes are added only when missing; the
backfills only touch rows whose ``tenant_id`` is still NULL (or, for rekey,
still equals a user id).

Revision ID: v70_tenant_columns
Revises: v69_accounts_and_platform_admin
Create Date: 2026-11-26
"""
from __future__ import annotations

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v70_tenant_columns"
down_revision: Union[str, Sequence[str], None] = "v69_accounts_and_platform_admin"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.v70")

ACCOUNT = "oe_accounts_account"
MEMBERSHIP = "oe_accounts_membership"
PROJECT = "oe_projects_project"
COL = "tenant_id"


def _insp():
    return sa.inspect(op.get_bind())


def _has_column(table: str, column: str) -> bool:
    insp = _insp()
    return table in insp.get_table_names() and any(c["name"] == column for c in insp.get_columns(table))


def _has_index(table: str, name: str) -> bool:
    return any(ix["name"] == name for ix in _insp().get_indexes(table))


def _plan():
    """The scoped-table plan from the ORM metadata, computed BEFORE augmentation."""
    from app.database import Base
    from app.modules.accounts.scope import import_all_models, tenant_scoped_tables

    import_all_models()
    return tenant_scoped_tables(Base.metadata)


# data-rewrite-ack: table=<rule-selected business tables> growth=bounded rows=one UPDATE per existing row, once, NULL-guarded
# boot-repair: gap - the boot heal adds the columns from the augmented metadata but never backfills; the runtime stamp covers new rows, this migration covers existing ones
def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing_tables = set(insp.get_table_names())

    plan = [s for s in _plan() if s.name in existing_tables]
    accounts = bind.execute(sa.text(f"SELECT id FROM {ACCOUNT}")).fetchall()
    sole_account = str(accounts[0][0]) if len(accounts) == 1 else None

    # 1. columns + FKs + indexes
    for s in plan:
        if not _has_column(s.name, COL):
            op.add_column(s.name, sa.Column(COL, sa.String(36), nullable=True))
        fk_name = f"fk_{s.name}_tenant_account"
        fks = {fk["name"] for fk in insp.get_foreign_keys(s.name)}
        if fk_name not in fks and s.rule != "rekey":
            # Pre-existing user-keyed columns may hold values that are not
            # account ids until re-keyed; add their FK only after the rekey.
            op.create_foreign_key(fk_name, s.name, ACCOUNT, [COL], ["id"])
        ix_name = f"ix_{s.name}_{COL}"
        if not _has_index(s.name, ix_name):
            op.create_index(ix_name, s.name, [COL])

    # 2. backfills
    report: dict[str, tuple[int, int]] = {}
    acct_of_user = f"(SELECT m.account_id FROM {MEMBERSHIP} m WHERE m.user_id::text = {{src}}::text LIMIT 1)"
    for s in plan:
        t = s.name
        if s.rule in ("project", "owner") and s.owner_column:
            n = bind.execute(
                sa.text(
                    f"UPDATE {t} SET {COL} = {acct_of_user.format(src=t + '.' + s.owner_column)} "
                    f"WHERE {COL} IS NULL AND {s.owner_column} IS NOT NULL"
                )
            ).rowcount
        elif s.rule == "rekey":
            n = bind.execute(
                sa.text(
                    f"UPDATE {t} SET {COL} = {acct_of_user.format(src=t + '.' + COL)} "
                    f"WHERE {COL} IS NOT NULL AND {COL}::text IN (SELECT user_id::text FROM {MEMBERSHIP})"
                )
            ).rowcount
            fk_name = f"fk_{t}_tenant_account"
            insp_now = sa.inspect(bind)
            fks = {fk["name"] for fk in insp_now.get_foreign_keys(t)}
            # Only values that are account ids may carry the FK. Anything else
            # is an orphan: a user id whose user no longer exists (the purge of
            # 2026-11-26 removed 544 fixture users; tables without a FK to
            # users kept their rows). Some of these columns were declared NOT
            # NULL when "tenant" meant "user", so the orphan is nulled only
            # after the constraint is relaxed - the column is nullable in the
            # account model anyway (NULL = unattributed, read as shared).
            orphans = bind.execute(
                sa.text(
                    f"SELECT count(*) FROM {t} WHERE {COL} IS NOT NULL "
                    f"AND {COL}::text NOT IN (SELECT id::text FROM {ACCOUNT})"
                )
            ).scalar() or 0
            if orphans:
                col_info = next(c for c in insp_now.get_columns(t) if c["name"] == COL)
                if not col_info.get("nullable", True):
                    op.alter_column(t, COL, existing_type=col_info["type"], nullable=True)
                bind.execute(
                    sa.text(
                        f"UPDATE {t} SET {COL} = NULL WHERE {COL} IS NOT NULL "
                        f"AND {COL}::text NOT IN (SELECT id::text FROM {ACCOUNT})"
                    )
                )
                log.warning("v70 rekey %s: %d orphan rows (owner user no longer exists) left unattributed", t, orphans)
            if fk_name not in fks:
                op.create_foreign_key(fk_name, t, ACCOUNT, [COL], ["id"])
        elif s.rule == "root" and sole_account:
            n = bind.execute(
                sa.text(f"UPDATE {t} SET {COL} = :acc WHERE {COL} IS NULL"), {"acc": sole_account}
            ).rowcount
        else:
            n = 0
        left = bind.execute(sa.text(f"SELECT count(*) FROM {t} WHERE {COL} IS NULL")).scalar() or 0
        report[t] = (int(n or 0), int(left))

    # 3. project strict: NOT NULL once nothing is left unattributed
    proj_left = report.get(PROJECT, (0, 0))[1]
    if proj_left == 0:
        op.alter_column(PROJECT, COL, existing_type=sa.String(36), nullable=False)
    else:
        log.warning("v70: %d projects have no attributable owner account; tenant_id stays nullable", proj_left)

    for t, (n, left) in sorted(report.items()):
        if n or left:
            log.info("v70 backfill %s: updated=%d null_left=%d", t, n, left)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())
    for s in _plan():
        if s.name not in existing or not _has_column(s.name, COL):
            continue
        if s.rule == "rekey":
            continue  # pre-existing column: leave it, values may be re-keyed but the column was theirs
        fk_name = f"fk_{s.name}_tenant_account"
        if any(fk["name"] == fk_name for fk in insp.get_foreign_keys(s.name)):
            op.drop_constraint(fk_name, s.name, type_="foreignkey")
        ix_name = f"ix_{s.name}_{COL}"
        if _has_index(s.name, ix_name):
            op.drop_index(ix_name, table_name=s.name)
        op.drop_column(s.name, COL)
