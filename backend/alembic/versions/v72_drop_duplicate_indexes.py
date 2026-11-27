"""Drop indexes that exactly duplicate another index or constraint and that no model declares.

Audit 2026-11-27. 108 groups of byte-identical indexes (same table, columns,
operator classes, expressions and predicate) sat on the live database: each
write maintained two copies. Two causes: models declaring a column twice
(``index=True`` beside an explicit ``Index(...)`` / unique constraint on the
same column - 109 such flags removed from the models in the same change) and
indexes created by old migrations under a name the models no longer use.

Rule (general, decided at run time against the ORM metadata, so it behaves
the same on every database):

* only groups of EXACT duplicates are considered;
* never an index that backs a constraint (primary key / unique / exclusion);
* never an index the models declare - the boot heal would recreate it;
* only when the group keeps at least one member (a constraint-backed or a
  declared index), so coverage never drops.

Downgrade: no-op - a dropped duplicate is, by construction, still covered by
the member that stays; nothing reads the dropped name.

Revision ID: v72_drop_duplicate_indexes
Revises: v71_orphans_to_platform_account
Create Date: 2026-11-27
"""
from __future__ import annotations

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v72_drop_duplicate_indexes"
down_revision: Union[str, Sequence[str], None] = "v71_orphans_to_platform_account"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.v72")

_DUPLICATES = """
with g as (
  select indrelid, indkey::text k, indclass::text c,
         coalesce(pg_get_expr(indexprs, indrelid), '') e,
         coalesce(pg_get_expr(indpred, indrelid), '') p
  from pg_index group by 1, 2, 3, 4, 5 having count(*) > 1)
select g.indrelid::regclass::text as tbl, g.k || '|' || g.c || '|' || g.e || '|' || g.p as grp,
       ci.relname as idx, i.indisprimary,
       exists (select 1 from pg_constraint k where k.conindid = i.indexrelid) as backs
from pg_index i
join g on g.indrelid = i.indrelid and g.k = i.indkey::text and g.c = i.indclass::text
      and g.e = coalesce(pg_get_expr(i.indexprs, i.indrelid), '')
      and g.p = coalesce(pg_get_expr(i.indpred, i.indrelid), '')
join pg_class ci on ci.oid = i.indexrelid
join pg_namespace n on n.oid = ci.relnamespace
where n.nspname = 'public'
"""


def _declared_names() -> set[str]:
    from app.database import Base
    from app.modules.accounts.scope import ensure_tenant_columns, import_all_models

    import_all_models()
    ensure_tenant_columns(Base)
    names: set[str] = set()
    for table in Base.metadata.tables.values():
        names.update(ix.name for ix in table.indexes if ix.name)
        names.update(c.name for c in table.constraints if getattr(c, "name", None))
    return names


def upgrade() -> None:
    bind = op.get_bind()
    declared = _declared_names()
    groups: dict[tuple[str, str], list] = {}
    for row in bind.execute(sa.text(_DUPLICATES)):
        groups.setdefault((row.tbl, row.grp), []).append(row)
    dropped = kept_groups = 0
    for (_tbl, _grp), members in groups.items():
        keepers = [m for m in members if m.indisprimary or m.backs or m.idx in declared]
        if not keepers:
            kept_groups += 1
            continue
        for m in members:
            if m.indisprimary or m.backs or m.idx in declared:
                continue
            op.execute(sa.text(f'DROP INDEX IF EXISTS "{m.idx}"'))
            dropped += 1
    log.info(
        "v72: %d duplicate group(s), %d redundant index(es) dropped, %d group(s) left (no declared member)",
        len(groups),
        dropped,
        kept_groups,
    )


def downgrade() -> None:
    """No-op by design - see the module docstring."""
