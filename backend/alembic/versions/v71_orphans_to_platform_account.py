"""Unattributed owner-keyed rows go to the platform administrator's account.

Security audit 2026-11-26, follow-up. After v70 a row whose owner no longer
exists carries ``tenant_id IS NULL``. The read rule treats NULL as "shared",
which is right for company-wide reference rows (the ``root`` rule) and wrong
for history that belonged to somebody: on the first install 73k audit-log
rows, 107k activity-log rows, 381 contacts and the EAC rule sets of purged
users were readable by every account.

Rule (general, no table literal picks a row):

* only tables whose backfill rule is ``project`` / ``owner`` / ``rekey`` -
  i.e. rows that always had an owner. ``root`` tables stay NULL (shared by
  design), as do the shared-when-NULL families (FX rates, price catalogues)
  and every corpus table, which no migration here may write;
* only when the install has EXACTLY ONE platform administrator - then "the
  operator" is unambiguous and their account receives the rows. With zero or
  several the migration changes nothing and says so;
* afterwards, a ``tenant_id`` column the model declares NOT NULL is tightened
  again wherever no NULL is left (v70 had to relax six EAC columns to null
  their orphans).

Idempotent: every UPDATE is ``WHERE tenant_id IS NULL``, one savepoint per
table (a table whose unique key includes the tenant and would collide is
skipped and named). Downgrade is a
deliberate no-op: which rows were orphans is not recoverable from the data,
and loosening the constraints again would only re-create the divergence.

Revision ID: v71_orphans_to_platform_account
Revises: v70_tenant_columns
Create Date: 2026-11-27
"""
from __future__ import annotations

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v71_orphans_to_platform_account"
down_revision: Union[str, Sequence[str], None] = "v70_tenant_columns"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.v71")

USERS = "oe_users_user"
MEMBERSHIP = "oe_accounts_membership"
COL = "tenant_id"

#: Never written here: shared-when-NULL families and the corpus (write-fenced).
_NEVER_PREFIXES = ("oe_fx_", "oe_costs_", "oe_norm_", "oe_catalog_", "oe_regional_")
_OWNED_RULES = frozenset({"project", "owner", "rekey"})


def _plan():
    from app.database import Base
    from app.modules.accounts.scope import import_all_models, tenant_scoped_tables

    import_all_models()
    return tenant_scoped_tables(Base.metadata), Base.metadata


# data-rewrite-ack: table=<owner-keyed business tables> growth=bounded rows=one UPDATE per unattributed row, once, NULL-guarded
# boot-repair: gap - the boot heal never assigns rows; this migration is the only place unattributed history gets an account
def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())
    if MEMBERSHIP not in existing:
        log.warning("v71: %s missing - nothing to do", MEMBERSHIP)
        return

    accounts = [
        r[0]
        for r in bind.execute(
            sa.text(
                f"SELECT m.account_id FROM {MEMBERSHIP} m JOIN {USERS} u ON u.id = m.user_id "
                "WHERE u.is_platform_admin AND u.is_active"
            )
        )
    ]
    plan, metadata = _plan()
    if len(accounts) != 1:
        log.warning(
            "v71: %d active platform administrators - unattributed rows are left as they are "
            "(the rule needs exactly one to know whose they become)",
            len(accounts),
        )
    else:
        account = str(accounts[0])
        total = 0
        for s in plan:
            t = s.name
            if s.rule not in _OWNED_RULES or t.startswith(_NEVER_PREFIXES) or t not in existing:
                continue
            col = next((c for c in insp.get_columns(t) if c["name"] == COL), None)
            if col is None:
                continue
            value = ":a" if isinstance(col["type"], (sa.String, sa.Text)) else "CAST(:a AS uuid)"
            # One savepoint per table. Where the tenant is part of a unique key
            # (per-account defaults), an unattributed row can collide with a row
            # the account already has: that table is left as it is and named,
            # the rest still move.
            try:
                with bind.begin_nested():
                    n = bind.execute(
                        sa.text(f"UPDATE {t} SET {COL} = {value} WHERE {COL} IS NULL"), {"a": account}
                    ).rowcount
            except sa.exc.IntegrityError as exc:
                log.warning("v71 skip %s: unattributed rows collide with the account's own (%s)", t, type(exc.orig).__name__)
                continue
            if n:
                total += n
                log.info("v71 assign %s: %d row(s)", t, n)
        log.info("v71: %d unattributed row(s) assigned to the platform administrator's account", total)

    # Tighten what the models declare NOT NULL, wherever the data now allows it.
    insp = sa.inspect(bind)
    for name, table in metadata.tables.items():
        declared = table.c.get(COL)
        if declared is None or declared.nullable or name not in existing:
            continue
        col = next((c for c in insp.get_columns(name) if c["name"] == COL), None)
        if col is None or not col.get("nullable", True):
            continue
        left = bind.execute(sa.text(f"SELECT count(*) FROM {name} WHERE {COL} IS NULL")).scalar() or 0
        if left:
            log.warning("v71: %s.%s keeps accepting NULL - %d unattributed row(s) remain", name, COL, left)
            continue
        op.alter_column(name, COL, existing_type=col["type"], nullable=False)
        log.info("v71: %s.%s is NOT NULL again", name, COL)


def downgrade() -> None:
    """No-op by design - see the module docstring."""
