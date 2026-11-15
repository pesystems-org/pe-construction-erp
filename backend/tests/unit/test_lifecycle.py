"""Lifecycle registry: ownership, event-driven invalidation, observability."""

from app.core import lifecycle


def _fresh(name):
    lifecycle.unregister(name)
    return name


def test_emit_only_fires_subscribed_clears():
    hits = []
    lifecycle.register(
        name=_fresh("lc_a"), kind="cache", owner="t", invalidate_on=("corpus.write",),
        clear=lambda: hits.append("a"),
    )
    lifecycle.register(
        name=_fresh("lc_b"), kind="cache", owner="t", invalidate_on=("norm.write",),
        clear=lambda: hits.append("b"),
    )
    assert lifecycle.emit("norm.write") == ["lc_b"]
    assert hits == ["b"]
    lifecycle.unregister("lc_a")
    lifecycle.unregister("lc_b")


def test_clear_exception_does_not_block_other_subscribers():
    hits = []

    def _boom():
        raise RuntimeError("broken clear")

    lifecycle.register(
        name=_fresh("lc_x"), kind="cache", owner="t", invalidate_on=("corpus.write",),
        clear=_boom,
    )
    lifecycle.register(
        name=_fresh("lc_y"), kind="cache", owner="t", invalidate_on=("corpus.write",),
        clear=lambda: hits.append("y"),
    )
    cleared = lifecycle.emit("corpus.write")
    assert "lc_y" in cleared and "lc_x" not in cleared
    lifecycle.unregister("lc_x")
    lifecycle.unregister("lc_y")


def test_snapshot_reports_owner_ttl_stats_and_event_log():
    lifecycle.register(
        name=_fresh("lc_s"), kind="cache", owner="t",
        ttl_seconds=120, max_bytes=1024, invalidate_on=("corpus.write",),
        clear=lambda: None, stats=lambda: {"entries": 3},
    )
    lifecycle.emit("corpus.write")
    snap = lifecycle.snapshot()
    a = snap["artifacts"]["lc_s"]
    assert a["owner"] == "t" and a["ttl_seconds"] == 120 and a["stats"] == {"entries": 3}
    assert a["clear_count"] == 1 and a["cleared_at"] is not None
    assert any(e["event"] == "corpus.write" for e in snap["recent_events"])
    lifecycle.unregister("lc_s")


def test_posting_lru_is_registered_by_import():
    """The hot cache must arrive at the registry through its own import."""
    import app.modules.cost_match.retrieval_bg  # noqa: F401

    snap = lifecycle.snapshot()
    assert "posting_lru" in snap["artifacts"]
    assert snap["artifacts"]["posting_lru"]["kind"] == "cache"
