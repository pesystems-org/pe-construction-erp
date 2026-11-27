"""The 180-day IP / browser-name cleanup must actually run (2026-11-27).

``core/audit_prune.py`` is the app's storage-limitation mechanism (GDPR
Art. 5(1)(e)): it blanks the IP address and user agent on activity-log rows
older than the retention window. It existed only as a Celery task, and nothing
registered that task - this stack runs no Celery worker - so the cleanup had
never run anywhere. These tests pin the three things that make it real:

* the app start-up schedules the in-process loop (and not under the fast test
  start-up, like every other background loop);
* one tick prunes through its own session and commits;
* a tick that fails does not end the loop.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from app.core import audit_prune

MAIN = Path(__file__).resolve().parents[2] / "app" / "main.py"


def test_startup_schedules_the_cleanup_loop() -> None:
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    scheduled = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "create_task"
        and node.args
        and isinstance(node.args[0], ast.Call)
        and getattr(node.args[0].func, "id", getattr(node.args[0].func, "attr", "")) == "pii_prune_loop"
    ]
    assert len(scheduled) == 1, "app start-up must start pii_prune_loop exactly once"


def test_retention_window_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(audit_prune.RETENTION_ENV, raising=False)
    assert audit_prune.retention_days() == audit_prune.DEFAULT_PII_RETENTION_DAYS
    monkeypatch.setenv(audit_prune.RETENTION_ENV, "90")
    assert audit_prune.retention_days() == 90
    # A typo or a zero must not turn into "delete everything now".
    for bad in ("0", "-5", "abc", ""):
        monkeypatch.setenv(audit_prune.RETENTION_ENV, bad)
        assert audit_prune.retention_days() == audit_prune.DEFAULT_PII_RETENTION_DAYS


class _FakeSession:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def __aenter__(self) -> _FakeSession:
        self.log.append("open")
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.log.append("close")

    async def commit(self) -> None:
        self.log.append("commit")


def test_one_tick_prunes_in_its_own_session_and_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    seen: dict[str, int] = {}

    async def fake_prune(session: object, *, retention_days: int, now: object = None) -> int:
        log.append("prune")
        seen["days"] = retention_days
        return 7

    monkeypatch.setattr(audit_prune, "prune_audit_pii", fake_prune)
    monkeypatch.setenv(audit_prune.RETENTION_ENV, "30")
    count = asyncio.run(audit_prune.prune_once(lambda: _FakeSession(log)))
    assert count == 7
    assert log == ["open", "prune", "commit", "close"]
    assert seen["days"] == 30


def test_a_failing_tick_does_not_end_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def flaky_once(session_factory: object = None) -> int:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database went away")
        if len(calls) == 3:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(audit_prune, "prune_once", flaky_once)

    async def run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await audit_prune.pii_prune_loop(interval_s=0, first_delay_s=0)

    asyncio.run(run())
    assert len(calls) == 3, "the loop must survive a failed tick and keep going"
