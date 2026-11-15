# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Boot-path data repairs owned by the costs module.

Imported by :func:`app.core.data_repairs.discover_data_repairs`, which is what
makes the registration below take effect. Nothing else imports this file, and
nothing needs to.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.core.data_repairs import DataRepair, register_data_repair

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_CYR_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁІЇЄҐ"
_CYR_LOWER = "абвгдежзийклмнопрстуфхцчшщъьюяёіїєґ"


async def _run_costs_trgm_index(session: AsyncSession) -> int:
    """Heal the SQL retrieval posting lane: ensure the v50 trgm trigger pair
    exists and every derived posting table (oe_costs_trgm, _trgm_freq,
    oe_norm_task_gram(+_freq), oe_norm_prec_tokens, oe_norm_token_df,
    oe_costs_sig_terms) is populated — never truncate, never drop.

    History: this repair predates the RAM/SQL retrieval rework and did the
    OPPOSITE — it dropped ``trg_costs_trgm`` and TRUNCATEd ``oe_costs_trgm``
    on every boot because the RAM-mirror matcher never read them. After the
    rework these postings ARE the lane; the old body destroyed the index on
    each start, which is why DB swaps and restarts lost the matcher lanes.
    The heal now shares ``costs.postings.ensure_posting_tables`` semantics
    with scripts/build_retrieval_postings.py: empty/missing tables are
    rebuilt from source rows, populated lanes skip in milliseconds.
    """
    from sqlalchemy import text

    if session.bind.dialect.name != "postgresql":
        return 0

    await session.execute(
        text(
            f"""
            CREATE INDEX IF NOT EXISTS ix_oe_costs_item_spread_desc
            ON oe_costs_item (
                lower(translate(btrim(description), '{_CYR_UPPER}', '{_CYR_LOWER}'))
            )
            """
        )
    )
    from app.modules.costs.postings import ensure_posting_tables
    from app.modules.costs.corpus_gate import corpus_write_armed

    # The v67 derived-table freeze gates postings/sig_terms/norm-index
    # writes the same way v64 gated oe_costs_item: the heal IS a
    # sanctioned writer, so it arms explicitly rather than relying on an
    # outer transaction flag it cannot count on.
    async with corpus_write_armed(session):
        report = await ensure_posting_tables(session, force=False)
    rebuilt = {k: v for k, v in report.items() if v != "ok"}
    if rebuilt:
        logger.info("costs retrieval postings healed: %s", rebuilt)
    return 0


#: Nature ``always_wrong``: an empty posting table beside a populated
#: corpus was never a valid state - installs predating ``v50_costs_trgm``
#: carry it because the migration chain never walks on an existing
#: database (the boot stamps head). Not ``never_delivered``: the postings
#: are derived rows in the millions, which the delivery ledger should not
#: key-track, and a deleted item's grams cannot resurrect - the cascade
#: removes them and the backfill only ever runs while the table is empty.
COSTS_TRGM_INDEX = register_data_repair(
    DataRepair(
        repair_id="costs_trgm_index",
        revision="v50_costs_trgm",
        summary="Ensure trg_costs_trgm + backfill every derived retrieval posting table where it was stamped but never built",
        run=_run_costs_trgm_index,
        nature="always_wrong",
    )
)
