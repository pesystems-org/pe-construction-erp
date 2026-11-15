# AGPL-3.0 License · DDC-CWICR-OE-2026
"""Lifecycle registry — one place where every long-lived artifact declares
itself, or it does not get to exist long-lived.

Every ghost this app has produced was the same shape: a mechanism that
outlived its authority (a service-worker bundle generation, a cache nobody
invalidated, a one-release stub still armed months later, a process whose
owner died). The contract here is the same one the matcher already enforces
on data - nothing lives unowned, unexpired, or unreaped:

- every registered artifact carries an ``owner`` (the module answerable for
  it), an optional ``ttl_seconds``, an optional ``max_bytes`` hint, and the
  list of events that invalidate it;
- ``emit(event)`` fires the ``clear`` callback of every artifact subscribed
  to that event, so the call site that already knows "the corpus changed"
  says so once and every dependent cache resets - instead of each writer
  hand-wiring every cache it happens to remember;
- ``snapshot()`` is the observability surface: ``/api/version`` and the boot
  log can show what lives where, how big it thinks it is, and when it was
  last cleared.

Registration is deliberately cheap and synchronous - caches are built and
cleared on the event loop and in worker threads alike, so the registry keeps
its own lock instead of borrowing anyone's event loop.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

_LOCK = threading.Lock()
_ENTRIES: dict[str, dict[str, Any]] = {}
_RECENT_EVENTS: list[dict[str, Any]] = []
_MAX_EVENTS = 50


def register(
    *,
    name: str,
    kind: str,
    owner: str,
    ttl_seconds: float | None = None,
    max_bytes: int | None = None,
    invalidate_on: tuple[str, ...] | list[str] = (),
    clear: Callable[[], Any] | None = None,
    stats: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Register a long-lived artifact and return its entry.

    ``clear`` is invoked by :func:`emit` whenever an event listed in
    ``invalidate_on`` fires. ``stats`` is invoked by :func:`snapshot` - it
    must be cheap and side-effect free.
    """
    entry = {
        "name": name,
        "kind": kind,
        "owner": owner,
        "ttl_seconds": ttl_seconds,
        "max_bytes": max_bytes,
        "invalidate_on": tuple(invalidate_on),
        "clear": clear,
        "stats": stats,
        "registered_at": time.time(),
        "cleared_at": None,
        "clear_count": 0,
    }
    with _LOCK:
        _ENTRIES[name] = entry
    return entry


def unregister(name: str) -> bool:
    with _LOCK:
        return _ENTRIES.pop(name, None) is not None


def emit(event: str) -> list[str]:
    """Fire every clear subscribed to ``event``; return the names cleared.

    A clear that raises is logged-and-skipped, never propagated: the writer
    announcing "the corpus changed" must not die because one cache's reset
    is broken - the remaining subscribers still deserve their reset.
    """
    with _LOCK:
        subs = [e for e in _ENTRIES.values() if event in e["invalidate_on"]]
        _RECENT_EVENTS.append({"event": event, "at": time.time()})
        del _RECENT_EVENTS[:-_MAX_EVENTS]
    cleared: list[str] = []
    for e in subs:
        cb = e["clear"]
        if cb is None:
            continue
        try:
            cb()
        except Exception:  # pragma: no cover - defensive; logged by caller
            continue
        e["cleared_at"] = time.time()
        e["clear_count"] += 1
        cleared.append(e["name"])
    return cleared


def snapshot() -> dict[str, Any]:
    """Every registered artifact + its self-reported stats, for /api/version."""
    with _LOCK:
        entries = list(_ENTRIES.values())
        events = list(_RECENT_EVENTS)
    out: dict[str, Any] = {}
    for e in entries:
        info: dict[str, Any] = {
            "kind": e["kind"],
            "owner": e["owner"],
            "ttl_seconds": e["ttl_seconds"],
            "max_bytes": e["max_bytes"],
            "invalidate_on": list(e["invalidate_on"]),
            "clear_count": e["clear_count"],
            "cleared_at": e["cleared_at"],
        }
        if e["stats"] is not None:
            try:
                info["stats"] = e["stats"]()
            except Exception:
                info["stats"] = "unavailable"
        out[e["name"]] = info
    return {"artifacts": out, "recent_events": events}
