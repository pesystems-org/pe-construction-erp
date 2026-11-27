"""No table may be indexed twice on exactly the same columns (audit 2026-11-27).

108 groups of identical indexes had piled up on the live database: a column
flagged ``index=True`` beside an explicit ``Index(...)`` or unique constraint
on the same column, or an explicit index beside a unique constraint on the
same columns. Every write paid for both. This reads the ORM metadata the boot
heal builds from, so a new duplicate fails here before it reaches a database.
"""

from __future__ import annotations

from collections import Counter

from sqlalchemy import PrimaryKeyConstraint, UniqueConstraint


def _keyed(table):
    """Every index-like structure on ``table`` as (columns, unique-ness irrelevant) keys."""
    keys = []
    for ix in table.indexes:
        if ix.expressions and any(not hasattr(e, "name") for e in ix.expressions):
            continue  # functional index: not comparable by column names
        if ix.dialect_options.get("postgresql", {}).get("where") is not None:
            continue  # partial index: a different structure
        keys.append((tuple(c.name for c in ix.columns), ix.name))
    for con in table.constraints:
        if isinstance(con, (UniqueConstraint, PrimaryKeyConstraint)) and len(con.columns):
            keys.append((tuple(c.name for c in con.columns), con.name or type(con).__name__))
    for c in table.columns:
        if c.unique and not any(k[0] == (c.name,) for k in keys):
            keys.append(((c.name,), f"{c.name} unique=True"))
    return keys


def test_no_table_is_indexed_twice_on_the_same_columns():
    from app.database import Base
    from app.modules.accounts.scope import import_all_models

    import_all_models()
    problems = []
    for table in Base.metadata.tables.values():
        keys = _keyed(table)
        counts = Counter(k[0] for k in keys)
        for cols, n in counts.items():
            if n > 1:
                names = sorted(k[1] for k in keys if k[0] == cols)
                problems.append(f"{table.name}{list(cols)}: {names}")
    assert not problems, "indexed twice on the same columns:\n" + "\n".join(sorted(problems))
