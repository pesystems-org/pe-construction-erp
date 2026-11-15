# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""costs: extend the corpus write-freeze to DERIVED corpus tables.

Law (operator decree 2026-10-31, extending the 2026-10-29 freeze): the
gate that protects ``oe_costs_item`` must also protect every identifier
and derived artifact of existing corpus rows — signatures, the trigram
posting index + frequency table, the norm posting/token indexes, and
the kill-ledger tombstone registry. An unarmed session must not be able
to rewrite a row's signature set, rebuild or delete index postings, or
edit tombstones any more than it can edit the price itself.

Mechanism: the SAME ``oe_corpus_write_gate()`` trigger function from
v64 — now reporting the actual table via ``TG_TABLE_NAME`` — attached
to each derived table. Writers run inside already-armed transactions:

  * ``trg_costs_trgm`` maintains postings inside the armed item-write
    transaction, so item ingest keeps working untouched;
  * ``ensure_posting_tables`` rebuilds are called by the boot-heal
    repair (now explicitly armed via ``corpus_write_armed``) and by
    ``scripts/build_retrieval_postings.py`` (``corpus_write_session``);
  * ``sync_sig_terms`` rides the same armed item-write transaction;
  * tombstones are recorded inside armed soft-delete transactions;
  * norm feed lanes arm ``app.corpus_write`` on entry already.

Revision ID: v67_corpus_derived_gate
Revises: v66_kcc_dedupe_index
Create Date: 2026-10-31
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op


revision: str = "v67_corpus_derived_gate"
down_revision: Union[str, Sequence[str], None] = "v66_kcc_dedupe_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Every derived/protected corpus-adjacent table. oe_costs_item itself is
# gated by v64 and intentionally NOT repeated here.
_GATED_TABLES = (
    "oe_costs_trgm",
    "oe_costs_trgm_freq",
    "oe_costs_sig_terms",
    "oe_costs_tombstone",
    "oe_norm_task_gram",
    "oe_norm_task_gram_freq",
    "oe_norm_prec_tokens",
    "oe_norm_token_df",
)


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION oe_corpus_write_gate()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF current_setting('app.corpus_write', true) IS DISTINCT FROM 'on' THEN
                RAISE EXCEPTION
                    'corpus write-freeze: % write rejected - '
                    'transaction did not arm app.corpus_write (corpus changes '
                    'only through seeds or admin edits)', TG_TABLE_NAME;
            END IF;
            RETURN COALESCE(NEW, OLD);
        END
        $$
        """
    )
    for table in _GATED_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_corpus_write_gate ON {table}")
        op.execute(
            f"""
            CREATE TRIGGER trg_corpus_write_gate
            BEFORE INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION oe_corpus_write_gate()
            """
        )


def downgrade() -> None:
    for table in _GATED_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_corpus_write_gate ON {table}")
