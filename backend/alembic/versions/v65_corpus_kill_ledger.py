# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: corpus kill-ledger on oe_costs_item.

Law (operator decree 2026-10-29, extended): every row that dies must say
why. 153k inactive corpus rows were found carrying NO provenance for the
deactivation — post-ingest kill waves (Oct 19 ~30k, Oct 24 ~23k, Oct 27
~25k) left no marker on the corpse, so legal collapse/dedupe sweeps are
indistinguishable from accidental kills.

Mechanism: ``oe_corpus_write_gate`` (v64) gains a second clause. An
UPDATE that flips ``is_active`` true -> false must run inside a
transaction that declared ``app.corpus_kill_reason`` (see
``costs.corpus_gate.declare_corpus_kill``); the trigger then stamps
``metadata->'deactivated' = {reason, actor, basis, at}`` on the row
itself, so the evidence stays with the corpse forever. Unmarked kills
are REJECTED, same as unarmed writes already are.

INSERTs landing ``is_active=false`` (dead-on-arrival rows — 54k existed
with no explanation) are never rejected but always stamped: the declared
reason if present, else ``doa_insert`` — making the DOA population
self-describing forever after.

UPDATEs on already-inactive rows and re-activations are unaffected.
``declare_corpus_kill`` uses ``set_config(..., is_local=true)`` so the
declaration is transaction-scoped like the write arm.

Revision ID: v65_corpus_kill_ledger
Revises: v64_corpus_write_gate
Create Date: 2026-10-29
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op


revision: str = "v65_corpus_kill_ledger"
down_revision: Union[str, Sequence[str], None] = "v64_corpus_write_gate"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION oe_corpus_write_gate()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            v_reason text;
        BEGIN
            IF current_setting('app.corpus_write', true) IS DISTINCT FROM 'on' THEN
                RAISE EXCEPTION
                    'corpus write-freeze: oe_costs_item write rejected - '
                    'transaction did not arm app.corpus_write (corpus changes '
                    'only through seeds or admin edits)';
            END IF;
            IF TG_OP = 'UPDATE'
               AND OLD.is_active IS DISTINCT FROM false
               AND NEW.is_active IS DISTINCT FROM true THEN
                v_reason := nullif(current_setting('app.corpus_kill_reason', true), '');
                IF v_reason IS NULL THEN
                    RAISE EXCEPTION
                        'corpus kill-ledger: oe_costs_item deactivation rejected - '
                        'transaction did not declare app.corpus_kill_reason '
                        '(every deactivation must sign its reason)';
                END IF;
                NEW.metadata := COALESCE(NEW.metadata, '{}'::jsonb)
                    || jsonb_build_object('deactivated', jsonb_build_object(
                        'reason', v_reason,
                        'actor', nullif(current_setting('app.corpus_kill_actor', true), ''),
                        'basis', nullif(current_setting('app.corpus_kill_basis', true), ''),
                        'at', now()::text));
            ELSIF TG_OP = 'INSERT' AND NEW.is_active IS DISTINCT FROM true THEN
                NEW.metadata := COALESCE(NEW.metadata, '{}'::jsonb)
                    || jsonb_build_object('deactivated', jsonb_build_object(
                        'reason', COALESCE(
                            nullif(current_setting('app.corpus_kill_reason', true), ''),
                            'doa_insert'),
                        'actor', nullif(current_setting('app.corpus_kill_actor', true), ''),
                        'basis', nullif(current_setting('app.corpus_kill_basis', true), ''),
                        'at', now()::text));
            END IF;
            RETURN COALESCE(NEW, OLD);
        END
        $$
        """
    )


def downgrade() -> None:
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
