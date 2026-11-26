"""One bulk writer per bill (Batch A W3, 2026-11-24).

Different bulk passes on one bill (Авто-нормирай, corpus match, bulk confirm) used to run at the same
time - 14 deadlocks on 2026-11-17 05:47 from a confirm job and a second writer. A second bulk pass
of any kind now gets 409 naming what is running; the holder's release frees the bill.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi import HTTPException

from app.modules.boq import bulk_lock


def test_second_bulk_pass_of_another_kind_is_refused_with_409() -> None:
    boq = uuid.uuid4()
    token = bulk_lock.acquire(boq, "confirm")
    try:
        with pytest.raises(bulk_lock.BillBusy) as ei:
            bulk_lock.acquire(boq, "auto_norm")
        http = bulk_lock.busy_http(ei.value)
        assert http.status_code == 409
        assert http.detail["bill_busy"] == "confirm"
        assert "масово потвърждаване" in http.detail["detail"]
    finally:
        bulk_lock.release(boq, token)
    assert bulk_lock.holder(boq) is None


def test_release_with_a_stale_token_never_frees_someone_elses_hold() -> None:
    boq = uuid.uuid4()
    t1 = bulk_lock.acquire(boq, "match")
    bulk_lock.release(boq, "not-the-token")
    assert bulk_lock.holder(boq)["kind"] == "match"
    bulk_lock.release(boq, t1)
    assert bulk_lock.holder(boq) is None


def test_other_bills_are_independent() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    ta = bulk_lock.acquire(a, "match")
    tb = bulk_lock.acquire(b, "auto_norm")
    bulk_lock.release(a, ta)
    bulk_lock.release(b, tb)


def test_hold_releases_on_error_and_maps_busy_to_409() -> None:
    boq = uuid.uuid4()

    async def _go() -> None:
        with pytest.raises(RuntimeError):
            async with bulk_lock.hold(boq, "auto_norm"):
                raise RuntimeError("boom")
        assert bulk_lock.holder(boq) is None
        async with bulk_lock.hold(boq, "auto_norm"):
            with pytest.raises(HTTPException) as ei:
                async with bulk_lock.hold(boq, "match"):
                    pass
            assert ei.value.status_code == 409
        assert bulk_lock.holder(boq) is None

    asyncio.run(_go())
