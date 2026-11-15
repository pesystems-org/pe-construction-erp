# postings.py — the derived SQL retrieval posting lane: build + heal.
#
# These tables are derived read-indexes the RAM/SQL retrieval lanes serve
# from. For their whole history they had no committed creator — ad-hoc
# waves built them, and the boot-time repair registry actively destroyed
# oe_costs_trgm (see costs/repairs.py history), which is why "nothing
# survived" a DB swap or a restart. This module is the single owner of the
# build semantics: the CLI script (scripts/build_retrieval_postings.py)
# forces a full rebuild; the boot repair calls the same code to heal only
# missing/empty tables.
#
# CORPUS-SAFETY (write-freeze contract): every builder below READS source
# tables and writes ONLY the derived posting table it owns. Nothing here
# writes oe_costs_item / oe_norm_task / oe_norm_precedent source rows.
#
# Table semantics (pinned 2026-10-29 against the wave-built originals):
#   oe_costs_trgm          : (item_id, gram) shingles of folded desc+code —
#                            verbatim the v50 migration backfill SELECT;
#                            trg_costs_trgm keeps it live afterwards.
#   oe_costs_trgm_freq     : (gram, n) = count(*) over oe_costs_trgm
#   oe_norm_task_gram      : (jifwr, gram) shingles of name_norm — v56
#   oe_norm_task_gram_freq : (gram, n) = count(*) over oe_norm_task_gram
#   oe_norm_prec_tokens    : (prec_id, tok) = _tokens(name), len>=3
#   oe_norm_token_df       : ('prec', t, df) doc-freq over prec_tokens;
#                            ('task', t, df) doc-freq over task.name UNION
#                            precedent.name token sets, len>=1
#   oe_costs_sig_terms     : via cost_match.retrieval_bg.sync_sig_terms
from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import text

_CYR_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЁІЇЄҐ"
_CYR_LOWER = "абвгдежзийклмнопрстуфхцчшщъьюяёіїєґ"

# DDL for the tables no committed migration owns (the posting side of the
# lane; oe_costs_trgm / oe_norm_task_gram / oe_costs_trgm_freq come from
# v50 / v56 / metadata.create_all respectively).
_DDL = [
    """
    CREATE TABLE IF NOT EXISTS oe_costs_sig_terms (
        item_id character varying(36) NOT NULL
            REFERENCES oe_costs_item(id) ON DELETE CASCADE,
        cls character(1) NOT NULL,
        term text NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_costs_sig_terms_item ON oe_costs_sig_terms (item_id)",
    "CREATE INDEX IF NOT EXISTS ix_costs_sig_terms_term ON oe_costs_sig_terms (term, item_id)",
    """
    CREATE TABLE IF NOT EXISTS oe_norm_task_gram_freq (
        gram character varying(3) NOT NULL PRIMARY KEY,
        n integer NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oe_norm_prec_tokens (
        prec_id text NOT NULL,
        token text NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_norm_prec_tokens_id ON oe_norm_prec_tokens (prec_id)",
    "CREATE INDEX IF NOT EXISTS ix_norm_prec_tokens_tok ON oe_norm_prec_tokens (token, prec_id)",
    """
    CREATE TABLE IF NOT EXISTS oe_norm_token_df (
        source text NOT NULL,
        token text NOT NULL,
        df integer NOT NULL,
        PRIMARY KEY (source, token)
    )
    """,
]

# v50's trigger pair — recreated verbatim when an install lost them (the
# old boot repair dropped the trigger on every start).
_TRGM_FUNCTION_SQL = """
    CREATE OR REPLACE FUNCTION oe_costs_grams(t text)
    RETURNS SETOF varchar(3)
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
        SELECT DISTINCT substr(t, i, 3)
        FROM generate_series(1, greatest(length(t) - 2, 0)) AS i
    $$
"""

_TRGM_REFRESH_SQL = """
    CREATE OR REPLACE FUNCTION oe_costs_trgm_refresh()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        DELETE FROM oe_costs_trgm WHERE item_id = NEW.id;
        IF NEW.is_active THEN
            INSERT INTO oe_costs_trgm (item_id, gram)
            SELECT NEW.id, oe_costs_grams(
                lower(translate(
                    coalesce(NEW.description, '') || E'\\n' ||
                    coalesce(NEW.code, ''),
                    '%s', '%s')));
        END IF;
        RETURN NEW;
    END
    $$
""" % (_CYR_UPPER, _CYR_LOWER)

_TRGM_TRIGGER_SQL = """
    CREATE TRIGGER trg_costs_trgm
    AFTER INSERT OR UPDATE OF description, code, is_active
    ON oe_costs_item
    FOR EACH ROW EXECUTE FUNCTION oe_costs_trgm_refresh()
"""

_TRGM_BACKFILL_SQL = """
    INSERT INTO oe_costs_trgm (item_id, gram)
    SELECT i.id, oe_costs_grams(
        lower(translate(
            coalesce(i.description, '') || E'\\n' || coalesce(i.code, ''),
            '%s', '%s')))
    FROM oe_costs_item i WHERE i.is_active
""" % (_CYR_UPPER, _CYR_LOWER)


async def _table_populated(session: Any, table: str) -> bool:
    return bool(
        (
            await session.execute(
                text(f"SELECT 1 FROM {table} LIMIT 1")  # noqa: S608 - const
            )
        ).first()
    )


async def _build_costs_trgm(session: Any) -> None:
    await session.execute(text("DELETE FROM oe_costs_trgm"))
    await session.execute(text(_TRGM_BACKFILL_SQL))


async def _build_trgm_freq(session: Any) -> None:
    await session.execute(text("DELETE FROM oe_costs_trgm_freq"))
    await session.execute(
        text(
            "INSERT INTO oe_costs_trgm_freq (gram, n) "
            "SELECT gram, count(*) FROM oe_costs_trgm GROUP BY gram"
        )
    )


async def _build_task_gram(session: Any) -> None:
    await session.execute(text("DELETE FROM oe_norm_task_gram"))
    await session.execute(
        text(
            "INSERT INTO oe_norm_task_gram (jifwr, gram) "
            "SELECT t.jifwr, oe_costs_grams(t.name_norm) FROM oe_norm_task t"
        )
    )


async def _build_task_gram_freq(session: Any) -> None:
    await session.execute(text("DELETE FROM oe_norm_task_gram_freq"))
    await session.execute(
        text(
            "INSERT INTO oe_norm_task_gram_freq (gram, n) "
            "SELECT gram, count(*) FROM oe_norm_task_gram GROUP BY gram"
        )
    )


async def _build_norm_vocab(session: Any) -> None:
    """prec_tokens + token_df share one pass over the precedent names."""
    from app.modules.norm_expansion.gaudi_analysis import _tokens

    prec_rows = (
        await session.execute(text("SELECT id, name FROM oe_norm_precedent"))
    ).all()
    prec_token_map: dict[str, set[str]] = {}
    batch: list[dict] = []
    await session.execute(text("DELETE FROM oe_norm_prec_tokens"))
    for prec_id, name in prec_rows:
        toks = {t for t in _tokens(name or "") if len(t) >= 3}
        prec_token_map[str(prec_id)] = toks
        for tok in toks:
            batch.append({"p": str(prec_id), "t": tok})
        if len(batch) >= 20000:
            await session.execute(
                text(
                    "INSERT INTO oe_norm_prec_tokens (prec_id, token) "
                    "VALUES (:p, :t)"
                ),
                batch,
            )
            batch.clear()
    if batch:
        await session.execute(
            text(
                "INSERT INTO oe_norm_prec_tokens (prec_id, token) "
                "VALUES (:p, :t)"
            ),
            batch,
        )

    df_prec: Counter = Counter()
    for toks in prec_token_map.values():
        for tok in toks:
            df_prec[tok] += 1

    task_names = [
        r[0] or ""
        for r in (
            await session.execute(text("SELECT name FROM oe_norm_task"))
        ).all()
    ]
    df_task: Counter = Counter()
    for nm in task_names:
        for tok in _tokens(nm):
            df_task[tok] += 1
    for _pid, nm in prec_rows:
        for tok in _tokens(nm or ""):
            df_task[tok] += 1

    await session.execute(text("DELETE FROM oe_norm_token_df"))
    rows = (
        [{"s": "task", "t": tok, "d": n} for tok, n in df_task.items()]
        + [{"s": "prec", "t": tok, "d": n} for tok, n in df_prec.items()]
    )
    for i in range(0, len(rows), 20000):
        await session.execute(
            text(
                "INSERT INTO oe_norm_token_df (source, token, df) "
                "VALUES (:s, :t, :d)"
            ),
            rows[i : i + 20000],
        )


async def _build_sig_terms(session: Any) -> int:
    from app.modules.cost_match.retrieval_bg import sync_sig_terms

    return await sync_sig_terms(session)


async def ensure_posting_tables(session: Any, *, force: bool = False) -> dict[str, str]:
    """Ensure every derived retrieval posting table exists and is populated.

    ``force=False`` heals only missing/empty tables (boot path: populated
    lanes skip in ~ms). ``force=True`` rebuilds all unconditionally (CLI).
    Returns per-table status lines for logging.
    """
    report: dict[str, str] = {}
    for ddl in _DDL:
        await session.execute(text(ddl))

    # The trgm trigger pair — ensure present; never drop, never truncate.
    await session.execute(text(_TRGM_FUNCTION_SQL))
    await session.execute(text(_TRGM_REFRESH_SQL))
    await session.execute(text("DROP TRIGGER IF EXISTS trg_costs_trgm ON oe_costs_item"))
    await session.execute(text(_TRGM_TRIGGER_SQL))

    async def _need(table: str) -> bool:
        return force or not await _table_populated(session, table)

    if await _need("oe_costs_trgm"):
        await _build_costs_trgm(session)
        report["oe_costs_trgm"] = "rebuilt"
    else:
        report["oe_costs_trgm"] = "ok"
    if await _need("oe_costs_trgm_freq"):
        await _build_trgm_freq(session)
        report["oe_costs_trgm_freq"] = "rebuilt"
    else:
        report["oe_costs_trgm_freq"] = "ok"
    if await _need("oe_norm_task_gram"):
        await _build_task_gram(session)
        report["oe_norm_task_gram"] = "rebuilt"
    else:
        report["oe_norm_task_gram"] = "ok"
    if await _need("oe_norm_task_gram_freq"):
        await _build_task_gram_freq(session)
        report["oe_norm_task_gram_freq"] = "rebuilt"
    else:
        report["oe_norm_task_gram_freq"] = "ok"
    if await _need("oe_norm_prec_tokens") or await _need("oe_norm_token_df"):
        await _build_norm_vocab(session)
        report["oe_norm_prec_tokens"] = "rebuilt"
        report["oe_norm_token_df"] = "rebuilt"
    else:
        report["oe_norm_prec_tokens"] = "ok"
        report["oe_norm_token_df"] = "ok"
    if await _need("oe_costs_sig_terms"):
        n = await _build_sig_terms(session)
        report["oe_costs_sig_terms"] = f"rebuilt:{n}"
    else:
        report["oe_costs_sig_terms"] = "ok"
    return report
