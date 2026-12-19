"""One bulk writer per bill (Batch A W3, 2026-11-24).

Bulk passes that rewrite many positions of one bill - Авто-нормирай, the corpus match, bulk
confirm - used to guard only against a second pass of the SAME kind (cost_match keeps
``_ACTIVE_BOQ_JOBS`` / ``_ACTIVE_CONFIRM_JOBS``; Авто-нормирай had no guard at all). Two different
kinds on one bill wrote the same positions' metadata at once: 14 deadlocks on 2026-11-17 05:47
(a confirm job and a second writer) and whole-row metadata writes that can drop each other's keys.

This registry lets exactly one bulk pass hold a bill. A second bulk pass of any kind gets
:class:`BillBusy` (HTTP 409, naming what is running) instead of racing it. Single-line edits by the
operator are not bulk passes and never take the lock.

In-process by design: the app runs as one process (``_serve7100.py`` -> ``openestimate serve``, no
uvicorn workers), locally and on the VM. A multi-process deployment would need a database-side lock.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException, status

KIND_LABELS: dict[str, str] = {
    "auto_norm": "Авто-нормирай",
    "match": "корпусно съпоставяне",
    "confirm": "масово потвърждаване",
    "price_suggestions": "ценови предложения",
    "tender_package": "генериране на тръжен пакет",
}

_HELD: dict[str, dict[str, Any]] = {}


class BillBusy(Exception):
    def __init__(self, boq_id: str, holder: dict[str, Any]) -> None:
        super().__init__(f"bill {boq_id} busy: {holder['kind']}")
        self.boq_id = boq_id
        self.holder = holder


def holder(boq_id: uuid.UUID | str) -> dict[str, Any] | None:
    return _HELD.get(str(boq_id))


def acquire(boq_id: uuid.UUID | str, kind: str) -> str:
    """Take the bill for one bulk pass; returns the release token. Raises BillBusy when any bulk
    pass (this kind included) already holds it. No await between check and set - atomic on the
    single event loop."""
    key = str(boq_id)
    cur = _HELD.get(key)
    if cur is not None:
        raise BillBusy(key, cur)
    token = uuid.uuid4().hex
    _HELD[key] = {"kind": kind, "token": token, "since": time.time()}
    return token


def release(boq_id: uuid.UUID | str, token: str) -> None:
    key = str(boq_id)
    cur = _HELD.get(key)
    if cur is not None and cur["token"] == token:
        _HELD.pop(key, None)


def busy_http(exc: BillBusy) -> HTTPException:
    kind = exc.holder["kind"]
    label = KIND_LABELS.get(kind, kind)
    since = int(time.time() - float(exc.holder.get("since") or time.time()))
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "detail": f"За тази КСС вече тече {label} (от {since} с) - изчакайте да завърши.",
            "bill_busy": kind,
            "busy_for_s": since,
        },
    )


@asynccontextmanager
async def hold(boq_id: uuid.UUID | str, kind: str) -> AsyncIterator[None]:
    """Hold the bill for the duration of one request; 409 when another bulk pass holds it."""
    try:
        token = acquire(boq_id, kind)
    except BillBusy as exc:
        raise busy_http(exc) from None
    try:
        yield
    finally:
        release(boq_id, token)
