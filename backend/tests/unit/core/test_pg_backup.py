# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Unit tests for the scheduled pg_dump backup job.

The dump itself shells out to the bundled ``pg_dump`` against the live
cluster, which is an integration concern; these tests pin the pure parts -
dump naming, retention pruning, and the idempotent scheduler guard - so a
regression there can't silently stop writing or stop deleting backups.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from app.core import pg_backup


def test_next_dump_path_is_timestamped_and_inside_dir(tmp_path: Path) -> None:
    out = pg_backup._next_dump_path(tmp_path, now=datetime(2026, 10, 12, 8, 30, 15))
    assert out.parent == tmp_path
    assert out.name == "oe-20261012-083015.dump"


def test_prune_keeps_newest_n_by_name(tmp_path: Path) -> None:
    for i in range(20):
        (tmp_path / f"oe-202610{i:02d}-000000.dump").write_bytes(b"x")
    removed = pg_backup.prune_old_dumps(tmp_path, keep=14)
    assert removed == 6
    remaining = sorted(p.name for p in tmp_path.glob("oe-*.dump"))
    assert len(remaining) == 14
    # The oldest names are the ones pruned - filename sort is chronological.
    assert remaining[0] == "oe-20261006-000000.dump"
    assert remaining[-1] == "oe-20261019-000000.dump"


def test_prune_under_keep_is_a_noop(tmp_path: Path) -> None:
    for i in range(3):
        (tmp_path / f"oe-2026101{i}-000000.dump").write_bytes(b"x")
    assert pg_backup.prune_old_dumps(tmp_path, keep=14) == 0
    assert len(list(tmp_path.glob("oe-*.dump"))) == 3


def test_prune_ignores_non_dump_files(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("keep me")
    (tmp_path / "oe-20260101-000000.dump").write_bytes(b"x")
    assert pg_backup.prune_old_dumps(tmp_path, keep=14) == 0
    assert (tmp_path / "notes.txt").exists()


def test_register_jobs_is_idempotent() -> None:
    async def _run() -> None:
        first = pg_backup.register_jobs()
        second = pg_backup.register_jobs()
        assert first is not None
        assert second is None  # live task reused, no duplicate loop
        assert not first.done()
        first.cancel()

    asyncio.run(_run())
    pg_backup._ACTIVE_TASK = None


def test_next_tick_delay_before_nine_is_today(tmp_path: Path) -> None:
    now = datetime(2026, 11, 14, 8, 0, 0)
    delay = pg_backup._next_tick_delay(tmp_path, 9, 0, now=now)
    assert delay == 3600.0


def test_next_tick_delay_after_nine_with_dump_is_tomorrow(tmp_path: Path) -> None:
    now = datetime(2026, 11, 14, 10, 0, 0)
    (tmp_path / "oe-20261114-090000.dump").write_bytes(b"x")
    delay = pg_backup._next_tick_delay(tmp_path, 9, 0, now=now)
    assert delay == 23 * 3600.0


def test_next_tick_delay_after_nine_without_dump_catches_up(tmp_path: Path) -> None:
    now = datetime(2026, 11, 14, 10, 0, 0)
    delay = pg_backup._next_tick_delay(tmp_path, 9, 0, now=now)
    assert delay == pg_backup._CATCHUP_DELAY_SECONDS


def test_next_tick_delay_exactly_at_nine_fires_now(tmp_path: Path) -> None:
    now = datetime(2026, 11, 14, 9, 0, 0)
    delay = pg_backup._next_tick_delay(tmp_path, 9, 0, now=now)
    assert delay == 0.0
