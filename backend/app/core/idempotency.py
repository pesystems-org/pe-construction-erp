# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""In-memory idempotency-key store for mutating endpoints.

The offline mutation queue (``offlineStore.ts``) stamps every queued
request with an ``X-Idempotency-Key`` and replays it on reconnect. The
failure this exists for: the request reached the server and committed,
but the response never made it back - the client queues it, replays on
reconnect, and the create lands twice. For PATCH/DELETE replays are
naturally idempotent; creates are not.

``submit_job`` already enforces idempotency for async jobs through the
``oe_job_run.idempotency_key`` UNIQUE column. HTTP mutations have no such
column, and adding one per table is out of proportion to the risk -
this deployment runs a single worker (the global-presence hub is
in-memory on the same assumption), so a process-local TTL store covers
the replay window. A restart between the lost response and the replay is
the residual gap: the key dies with the process and the second create
would land. Acceptable - the window is minutes against a replay that
fires seconds after reconnect, and the alternative (a dedupe column +
migration on every creatable table) buys little for a single-worker
embedded deployment.
"""

from __future__ import annotations

import threading
import time
from typing import Any

_DEFAULT_TTL_SECONDS = 24 * 60 * 60
_MAX_ENTRIES = 10_000

_lock = threading.Lock()
# scope → (expires_at_epoch, stored_response)
_entries: dict[str, tuple[float, Any]] = {}


def _sweep(now: float) -> None:
    expired = [k for k, (exp, _) in _entries.items() if exp <= now]
    for k in expired:
        del _entries[k]


_IN_FLIGHT = object()
"""Sentinel: a request reserved the key but has not produced a response yet."""


def idempotency_lookup(scope: str) -> tuple[bool, Any]:
    """Return ``(True, stored_response)`` when *scope* was already served."""
    now = time.monotonic()
    with _lock:
        _sweep(now)
        hit = _entries.get(scope)
        if hit is None or hit[1] is _IN_FLIGHT:
            return False, None
        return True, hit[1]


def idempotency_begin(scope: str) -> bool:
    """Atomically claim *scope* for an in-flight request.

    Returns ``True`` when this caller owns the key and should execute the
    mutation; ``False`` when a response is already stored (the caller can
    replay it via :func:`idempotency_lookup`) or another request holds the
    claim (the caller should answer 409 - the queued replay treats that as
    "already applied", which is true: the first request is committing).

    Check-and-set under one lock - the lookup/store pair alone left a
    window where two concurrent requests both missed the lookup and both
    created a row.
    """
    now = time.monotonic()
    with _lock:
        _sweep(now)
        if scope in _entries:
            return False
        _entries[scope] = (now + _DEFAULT_TTL_SECONDS, _IN_FLIGHT)
        return True


def idempotency_release(scope: str) -> None:
    """Drop an in-flight claim after a failed mutation.

    Only removes the ``_IN_FLIGHT`` sentinel - a stored response is left
    alone, so a late failure can never erase a completed call's answer.
    Without this a crashed request would wedge its key for the whole TTL:
    every honest replay would keep hitting the 409 branch for a create
    that never committed.
    """
    with _lock:
        if _entries.get(scope, (0, None))[1] is _IN_FLIGHT:
            del _entries[scope]


def idempotency_store(scope: str, response: Any, ttl: float = _DEFAULT_TTL_SECONDS) -> None:
    """Remember *response* for *scope* so a replay returns it instead of
    re-executing the mutation."""
    now = time.monotonic()
    with _lock:
        _sweep(now)
        if len(_entries) >= _MAX_ENTRIES:
            # Bound memory under pathological clients: drop the soonest
            # expiring entries until we fit. Correctness unaffected - a
            # dropped key just loses its replay collapse.
            for k in sorted(_entries, key=lambda k: _entries[k][0])[: _MAX_ENTRIES // 10]:
                del _entries[k]
        _entries[scope] = (now + ttl, response)


def clear() -> None:
    """Drop every stored key (tests)."""
    with _lock:
        _entries.clear()
