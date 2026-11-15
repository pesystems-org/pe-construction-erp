# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Boot-path data repairs owned by the cost_match module.

Imported by :func:`app.core.data_repairs.discover_data_repairs`, which is what
makes the registration below take effect. Nothing else imports this file, and
nothing needs to.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.data_repairs import DataRepair, register_data_repair

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def _run_pattern_query_hash(session: AsyncSession) -> int:
    """Create the hash index on ``oe_cost_match_pattern.query_text``.

    ``_semantic_patterns`` equality-filters that column once per scored
    line. The auto-migrator's index heal skips dialect-kwarg indexes on
    purpose (it cannot reconstruct the USING clause), so an install that
    never walked ``v51_pattern_query_hash`` would carry the model without
    the index. A hash index is required here, not a preference: pasted
    bill lines can exceed the ~2700-byte btree entry limit and would fail
    INSERT on a plain index.
    """
    from sqlalchemy import text

    if session.bind.dialect.name != "postgresql":
        return 0
    await session.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_cost_match_pattern_query_hash "
            "ON oe_cost_match_pattern USING hash (query_text)"
        )
    )
    return 0


#: Nature ``always_wrong``: a table carrying an equality-filtered TEXT
#: column with no index was never a valid state. The index ships in
#: ``v51_pattern_query_hash`` but migration bodies do not walk on an
#: existing database, and the schema healer deliberately skips
#: ``postgresql_using`` indexes - without this repair the install would
#: never have received it at all.
COST_MATCH_PATTERN_QUERY_HASH = register_data_repair(
    DataRepair(
        repair_id="cost_match_pattern_query_hash",
        revision="v51_pattern_query_hash",
        summary="Create the hash index on oe_cost_match_pattern.query_text where the alembic body never ran",
        run=_run_pattern_query_hash,
        nature="always_wrong",
    )
)
