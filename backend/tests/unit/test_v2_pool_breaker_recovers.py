"""v2 matcher pool recovers after a failure (BUGHUNT F21, 2026-11-24).

One worker crash used to set ``_pool_broken = True`` for the process lifetime: every later match ran
on the in-process fallback until the app was restarted, and nothing showed it. The breaker now opens
for a backoff window and the first call after it boots a fresh pool; the lines in flight when a pool
dies count as one failure; a worker whose code differs from the app's refuses to start.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.modules.cost_match import v2_pool


class _DeadPool:
    def shutdown(self, **_k: Any) -> None:
        pass


@pytest.fixture(autouse=True)
def _clean_breaker() -> Any:
    saved = (v2_pool._pool, v2_pool._broken_until, v2_pool._backoff_s, v2_pool._failures, v2_pool._last_error)
    v2_pool._pool, v2_pool._broken_until, v2_pool._backoff_s, v2_pool._failures = None, 0.0, 0.0, 0
    yield
    v2_pool._pool, v2_pool._broken_until, v2_pool._backoff_s, v2_pool._failures, v2_pool._last_error = saved


def test_a_failure_opens_the_breaker_for_a_window_then_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(v2_pool.time, "monotonic", lambda: clock[0])
    dead = _DeadPool()
    v2_pool._pool = dead  # type: ignore[assignment]
    v2_pool._trip("propose: BrokenProcessPool: boom", failed=dead)  # type: ignore[arg-type]
    assert v2_pool._pool is None and v2_pool._breaker_open()
    st = v2_pool.pool_state()
    assert st["state"] == "broken" and st["retry_in_s"] == 60.0 and st["failures"] == 1
    assert asyncio.run(v2_pool.get_pool()) is None  # still inside the window: no boot attempt
    clock[0] += 61
    assert not v2_pool._breaker_open() and v2_pool.pool_state()["state"] == "idle"


def test_backoff_doubles_and_caps_at_ten_minutes() -> None:
    windows = []
    for _ in range(6):
        v2_pool._trip("boot: x")
        windows.append(v2_pool._backoff_s)
    assert windows == [60.0, 120.0, 240.0, 480.0, 600.0, 600.0]


def test_lines_in_flight_on_one_dead_pool_count_once() -> None:
    dead = _DeadPool()
    v2_pool._pool = dead  # type: ignore[assignment]
    for _ in range(6):
        v2_pool._trip("propose: BrokenProcessPool", failed=dead)  # type: ignore[arg-type]
    assert v2_pool._failures == 1 and v2_pool._backoff_s == 60.0


def test_a_worker_with_different_code_on_disk_refuses_to_start() -> None:
    with pytest.raises(RuntimeError, match="code changed on disk"):
        v2_pool._worker_init("0" * 64)
