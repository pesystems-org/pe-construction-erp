"""Foreign-pickle guard: a staged index baked from another corpus must be
refused by the delta lane and rebuilt honestly, never gutted and stamped
fresh (measured live 2026-11-11: a deploy shipped the sandbox's 260k-row
pickle to the VM; the id-diff would have removed every row and baked the
empty index under the VM's live fingerprint)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.modules.cost_match import v2_adapter, v2_pool


class _FakeConn:
    def __init__(self, live_ids, changed_rows):
        self._live_ids = live_ids
        self._changed = changed_rows
        self.closed = False

    async def fetch(self, query, *args):
        if "SELECT id FROM oe_costs_item" in query:
            return [{"id": i} for i in self._live_ids]
        return self._changed

    async def close(self):
        self.closed = True


class _FakeRow:
    def __init__(self, item_id):
        self.meta = {"item_id": item_id}


class _FakeIdx:
    """SignatureIndex stand-in: the delta lane touches _by_item,
    remove_by_item, add and rows()."""

    def __init__(self, item_ids):
        self._rows = [_FakeRow(i) for i in item_ids]
        self._by_item = {i: r for i, r in zip(item_ids, self._rows)}
        self.added = []

    def rows(self):
        return self._rows

    def remove_by_item(self, item_id):
        row = self._by_item.pop(str(item_id), None)
        if row is not None:
            self._rows.remove(row)
        return row is not None

    def add(self, row):
        self.added.append(row)
        self._rows.append(row)


def _patch_db(monkeypatch, conn):
    async def fake_connect(dsn):
        return conn

    monkeypatch.setattr("asyncpg.connect", fake_connect)
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(database_url="postgresql://u:p@h/db"),
    )


def test_delta_refuses_foreign_pickle(monkeypatch):
    """Staged ids disjoint from live ids -> ForeignCacheError, zero mutation."""
    conn = _FakeConn(live_ids=["vm-1", "vm-2"], changed_rows=[])
    _patch_db(monkeypatch, conn)
    idx = _FakeIdx({"sandbox-1", "sandbox-2"})

    try:
        asyncio.run(v2_adapter._apply_corpus_delta(idx, "2026-01-01 00:00:00+00"))
    except v2_adapter.ForeignCacheError:
        pass
    else:  # pragma: no cover - the assertion IS the test
        raise AssertionError("foreign pickle was not refused")

    assert set(idx._by_item) == {"sandbox-1", "sandbox-2"}
    assert conn.closed


def test_delta_still_applies_on_same_corpus(monkeypatch):
    """Overlapping ids -> normal delta: dead rows removed, updates re-added."""
    conn = _FakeConn(live_ids=["vm-1", "vm-3"], changed_rows=[])
    _patch_db(monkeypatch, conn)
    idx = _FakeIdx({"vm-1", "gone-1"})

    added, removed = asyncio.run(
        v2_adapter._apply_corpus_delta(idx, "2026-01-01 00:00:00+00")
    )

    assert (added, removed) == (0, 1)
    assert set(idx._by_item) == {"vm-1"}


def test_pool_reconcile_rebuilds_on_foreign_pickle(monkeypatch):
    """Pool boot must seat an honest rebuild, not the staged foreign rows."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as td:
        cache = Path(td) / "idx.pkl"
        cache.write_bytes(b"not-a-real-pickle")
        cache.with_suffix(".dh").write_text(
            "stamp 3 3 2026-01-01 00:00:00+00", encoding="utf-8"
        )
        monkeypatch.setenv("OE_V2_INDEX_CACHE", str(cache))
        _run_pool_reconcile(monkeypatch)


def _run_pool_reconcile(monkeypatch):
    staged_idx = _FakeIdx({"sandbox-1"})

    staged_idx = _FakeIdx({"sandbox-1"})
    fresh_idx = _FakeIdx({"vm-1", "vm-2", "vm-3"})
    calls = []

    async def fake_fp():
        return "4 2026-01-02 00:00:00+00"

    async def fake_load_db(dsn):
        calls.append(("load_db", dsn))
        return fresh_idx

    def fake_bake(idx, fp):
        calls.append(("bake", idx, fp))
        return 3

    monkeypatch.setattr(v2_adapter, "_corpus_fingerprint", fake_fp)
    monkeypatch.setattr(v2_adapter, "_load_pickle", lambda p: staged_idx)

    async def fake_delta(*a):
        raise v2_adapter.ForeignCacheError("x")

    monkeypatch.setattr(v2_adapter, "_apply_corpus_delta", fake_delta)
    monkeypatch.setattr(v2_adapter, "_load_db", fake_load_db)
    monkeypatch.setattr(v2_adapter, "_bake_pickle", fake_bake)
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(database_url="postgresql+asyncpg://u:p@h/db"),
    )

    asyncio.run(v2_pool._reconcile_disk_cache())

    assert calls[0][0] == "load_db"
    assert calls[0][1] == "postgresql://u:p@h/db"
    assert calls[1] == ("bake", fresh_idx, "4 2026-01-02 00:00:00+00")
