"""BUGHUNT F24 (2026-11-23): a failed анализ-index read must never be cached. Before, the empty
index was stored under the table's real fingerprint and served until the table changed - one DB
hiccup silenced the анализ lane until a restart."""

import asyncio

from app.modules.norm_expansion import gaudi_analysis as G


class _FailingSession:
    async def execute(self, *args, **kwargs):
        raise RuntimeError("db hiccup")


def test_failed_read_is_not_cached():
    G._prec_cache = None
    G._prec_checked_at = 0.0
    idx = asyncio.run(G._prec_index(_FailingSession()))
    assert idx["post"] == {}
    assert G._prec_cache is None  # next call retries


def test_failed_read_keeps_previous_index():
    previous = {"post": {"tok": {"1"}}, "sig": (1, 1)}
    G._prec_cache = previous
    G._prec_checked_at = 0.0
    try:
        assert asyncio.run(G._prec_index(_FailingSession())) is previous
    finally:
        G._prec_cache = None
