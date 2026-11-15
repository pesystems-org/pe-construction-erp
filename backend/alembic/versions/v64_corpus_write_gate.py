# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: corpus write-freeze gate on oe_costs_item.

Law (operator decree 2026-10-29): CORPUS CHANGES ONLY thru seeds or admin
edits. Nothing may mint, edit, reactivate, or delete a price row as a
side-effect — no learn lanes, no AI/apply echoes, no "operator typed a
rate so the corpus grows" logic.

Mechanism: a BEFORE INSERT/UPDATE/DELETE trigger that raises unless the
current transaction explicitly armed itself with
``SET LOCAL app.corpus_write = 'on'``. The flag is transaction-scoped and
can only be set by code that chose to (``costs.corpus_gate`` helpers);
it is physically impossible for an unarmed session — ORM, raw SQL, psql,
future code — to write the corpus. Derived-index triggers
(``trg_costs_trgm``) run after this gate by alphabetical order, so a
blocked write cannot leak into the trigram index either.

Sanctioned writers (documented in ``costs.corpus_gate``): seed scripts via
``corpus_write_session``, admin CRUD via ``arm_corpus_write``, narrow
repository helpers via ``corpus_write_armed``.

Note for future migrations: any migration writing oe_costs_item rows must
``SET LOCAL app.corpus_write = 'on'`` inside its transaction first.

Revision ID: v64_corpus_write_gate
Revises: v63_costs_tombstones
Create Date: 2026-10-29
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op


revision: str = "v64_corpus_write_gate"
down_revision: Union[str, Sequence[str], None] = "v63_costs_tombstones"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION oe_corpus_write_gate()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF current_setting('app.corpus_write', true) IS DISTINCT FROM 'on' THEN
                RAISE EXCEPTION
                    'corpus write-freeze: oe_costs_item write rejected - '
                    'transaction did not arm app.corpus_write (corpus changes '
                    'only through seeds or admin edits)';
            END IF;
            RETURN COALESCE(NEW, OLD);
        END
        $$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_corpus_write_gate ON oe_costs_item")
    op.execute(
        """
        CREATE TRIGGER trg_corpus_write_gate
        BEFORE INSERT OR UPDATE OR DELETE ON oe_costs_item
        FOR EACH ROW EXECUTE FUNCTION oe_corpus_write_gate()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_corpus_write_gate ON oe_costs_item")
    op.execute("DROP FUNCTION IF EXISTS oe_corpus_write_gate()")
