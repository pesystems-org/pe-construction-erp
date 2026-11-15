# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: trigram inversion index for the match candidate prefilter.

``_load_candidates`` ORs ``ILIKE '%tok%'`` predicates over the folded
``description``/``code`` of every active corpus row - ~550 ms per query on
the live corpus and it grows with it. The embedded PostgreSQL build does
not ship ``pg_trgm``, so this revision builds the same machinery by hand:

* ``oe_costs_trgm`` - one row per (active item, 3-char shingle) of
  ``lower(translate(description || '\n' || code))``. If a query token is a
  substring of the folded text, every trigram of the token is present in
  the item's shingle set, so intersecting a token's most selective
  posting lists finds a superset of all true hits; the existing ILIKE
  predicates then re-check that small id set, preserving the old result
  exactly. Inactive rows carry no postings - the candidate query filters
  ``is_active`` anyway.
* ``oe_costs_grams(text)`` - set-returning shingle generator (SQL,
  IMMUTABLE) shared by the trigger, the backfill and manual rebuilds.
* ``oe_costs_trgm_refresh`` trigger on ``oe_costs_item`` - keeps the index
  truthful for every write path (ORM, bulk insert, raw SQL), because an
  app-side hook would miss scripts and hand edits.

Revision ID: v50_costs_trgm
Revises: v49_costs_region_gate
Create Date: 2026-10-12
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v50_costs_trgm"
down_revision: Union[str, Sequence[str], None] = "v49_costs_region_gate"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "oe_costs_trgm"

# Same Cyrillic fold as ``app.modules.costs.repository._folded``; kept as
# literals because migrations must not import app code (the module may
# change while the migration has to stay reproducible).
_CYR_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁІЇЄҐ"
_CYR_LOWER = "абвгдежзийклмнопрстуфхцчшщъьюяёіїєґ"


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if _TABLE in existing:
        return
    op.create_table(
        _TABLE,
        # varchar(36), not native uuid - ``create_all`` renders GUID as
        # varchar(36) and a uuid column cannot FK to it (env.py docstring
        # documents this exact chain conflict).
        sa.Column(
            "item_id",
            sa.String(36),
            sa.ForeignKey("oe_costs_item.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("gram", sa.String(3), nullable=False),
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION oe_costs_grams(t text)
        RETURNS SETOF varchar(3)
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT DISTINCT substr(t, i, 3)
            FROM generate_series(1, greatest(length(t) - 2, 0)) AS i
        $$
        """
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION oe_costs_trgm_refresh()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM {_TABLE} WHERE item_id = NEW.id;
            IF NEW.is_active THEN
                INSERT INTO {_TABLE} (item_id, gram)
                SELECT NEW.id, oe_costs_grams(
                    lower(translate(
                        coalesce(NEW.description, '') || E'\\n' ||
                        coalesce(NEW.code, ''),
                        '{_CYR_UPPER}', '{_CYR_LOWER}')));
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_costs_trgm
        AFTER INSERT OR UPDATE OF description, code, is_active
        ON oe_costs_item
        FOR EACH ROW EXECUTE FUNCTION oe_costs_trgm_refresh()
        """
    )
    # Initial backfill through the same generator the trigger uses.
    op.execute(
        f"""
        INSERT INTO {_TABLE} (item_id, gram)
        SELECT i.id, oe_costs_grams(
            lower(translate(
                coalesce(i.description, '') || E'\\n' || coalesce(i.code, ''),
                '{_CYR_UPPER}', '{_CYR_LOWER}')))
        FROM oe_costs_item i WHERE i.is_active
        """
    )
    # Indexes are built after the bulk insert - populating into live
    # indexes ran ~10x slower in practice. (gram, item_id) serves the
    # IN-list lookup index-only; (item_id) serves the trigger's
    # delete-by-item.
    op.create_index("ix_costs_trgm_gram", _TABLE, ["gram", "item_id"])
    op.create_index("ix_costs_trgm_item", _TABLE, ["item_id"])


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    op.execute("DROP TRIGGER IF EXISTS trg_costs_trgm ON oe_costs_item")
    op.execute("DROP FUNCTION IF EXISTS oe_costs_trgm_refresh()")
    op.execute("DROP FUNCTION IF EXISTS oe_costs_grams(text)")
    if _TABLE in existing:
        op.drop_table(_TABLE)
