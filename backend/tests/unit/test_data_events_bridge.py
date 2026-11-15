# DDC-CWICR-OE: DataDrivenConstruction - OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Data events reach a project's tabs, and only that project's tabs.

The BroadcastChannel bus covers tabs of one browser; writes from another
user or device used to sit invisible until a refetch happened to fire.
``forward_data_event_to_presence`` is the wildcard subscriber that turns a
committed domain event into a ``data_changed`` frame in the project's
presence room. These tests pin the contract: only whitelisted event
families forward, only into the owning project's room, and an event whose
project cannot be resolved is dropped rather than broadcast at large.

The idempotency store keeps the offline queue honest on the server side:
a replayed ``X-Idempotency-Key`` returns the stored response instead of
running the create a second time.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.core import idempotency
from app.core.events import Event
from app.modules.global_presence import data_events
from app.modules.global_presence.hub import GlobalPresenceHub


class _Socket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> GlobalPresenceHub:
    fresh = GlobalPresenceHub()
    monkeypatch.setattr(data_events, "global_presence_hub", fresh)
    data_events._boq_project_cache.clear()
    return fresh


@pytest.mark.asyncio
async def test_a_boq_position_update_reaches_its_project_room(hub: GlobalPresenceHub) -> None:
    boq_id, position_id = uuid.uuid4(), uuid.uuid4()
    p_a, p_b = uuid.uuid4(), uuid.uuid4()
    # The boq→project mapping is immutable, so the bridge caches it; seed
    # the cache rather than stand up a session for one lookup.
    data_events._boq_project_cache[str(boq_id)] = p_a

    mine, theirs = _Socket(), _Socket()
    await hub.join(mine, user_id=uuid.uuid4(), user_name="Me")
    await hub.join(theirs, user_id=uuid.uuid4(), user_name="Them")
    await hub.set_context(mine, route="/boq", project_id=p_a)
    await hub.set_context(theirs, route="/boq", project_id=p_b)

    await data_events.forward_data_event_to_presence(
        Event(
            name="boq.position.updated",
            data={"boq_id": str(boq_id), "position_id": str(position_id), "version": 7},
        )
    )

    assert len(mine.sent) == 1
    frame = mine.sent[0]
    assert frame["event"] == "data_changed"
    assert frame["kind"] == "boq.position.updated"
    assert frame["project_id"] == str(p_a)
    assert frame["entity_id"] == str(position_id)
    assert frame["version"] == 7
    assert theirs.sent == []


@pytest.mark.asyncio
async def test_a_match_review_carries_its_own_project(hub: GlobalPresenceHub) -> None:
    p_a = uuid.uuid4()
    mine = _Socket()
    await hub.join(mine, user_id=uuid.uuid4(), user_name="Me")
    await hub.set_context(mine, route="/review", project_id=p_a)

    await data_events.forward_data_event_to_presence(
        Event(
            name="cost.match.reviewed",
            data={
                "result_id": str(uuid.uuid4()),
                "run_id": str(uuid.uuid4()),
                "project_id": str(p_a),
                "decision": "manual",
            },
        )
    )

    assert len(mine.sent) == 1
    assert mine.sent[0]["kind"] == "cost.match.reviewed"


@pytest.mark.asyncio
async def test_an_unrelated_event_is_not_broadcast(hub: GlobalPresenceHub) -> None:
    mine = _Socket()
    await hub.join(mine, user_id=uuid.uuid4(), user_name="Me")
    await hub.set_context(mine, route="/", project_id=uuid.uuid4())

    await data_events.forward_data_event_to_presence(
        Event(name="notifications.email.sent", data={"project_id": str(uuid.uuid4())})
    )

    assert mine.sent == []


@pytest.mark.asyncio
async def test_an_event_without_a_project_goes_nowhere(hub: GlobalPresenceHub) -> None:
    mine = _Socket()
    await hub.join(mine, user_id=uuid.uuid4(), user_name="Me")
    await hub.set_context(mine, route="/boq", project_id=uuid.uuid4())

    # boq_id absent from the cache and from the database: nothing to
    # resolve against, so the frame must not leak into a wrong room.
    await data_events.forward_data_event_to_presence(
        Event(name="boq.position.deleted", data={"boq_id": str(uuid.uuid4())})
    )

    assert mine.sent == []


def test_idempotency_store_replays_the_first_response() -> None:
    idempotency.clear()
    scope = "boq.add_position:u:k-1"
    assert idempotency.idempotency_lookup(scope) == (False, None)

    idempotency.idempotency_store(scope, {"id": "p-1"})
    hit, stored = idempotency.idempotency_lookup(scope)
    assert hit is True
    assert stored == {"id": "p-1"}


def test_idempotency_store_expires_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    idempotency.clear()
    now = [1000.0]
    monkeypatch.setattr(idempotency.time, "monotonic", lambda: now[0])
    idempotency.idempotency_store("s", "r", ttl=60)
    now[0] += 61
    assert idempotency.idempotency_lookup("s") == (False, None)


def test_idempotency_begin_blocks_the_second_inflight() -> None:
    idempotency.clear()
    scope = "boq.add_position:u:k-2"
    assert idempotency.idempotency_begin(scope) is True
    # A concurrent duplicate sees the claim and must not run the create.
    assert idempotency.idempotency_begin(scope) is False
    # And while in flight, there is no stored response to replay either.
    assert idempotency.idempotency_lookup(scope) == (False, None)


def test_idempotency_release_frees_a_failed_claim() -> None:
    idempotency.clear()
    scope = "boq.add_position:u:k-3"
    assert idempotency.idempotency_begin(scope) is True
    idempotency.idempotency_release(scope)
    assert idempotency.idempotency_begin(scope) is True


def test_idempotency_release_keeps_a_stored_response() -> None:
    idempotency.clear()
    scope = "boq.add_position:u:k-4"
    assert idempotency.idempotency_begin(scope) is True
    idempotency.idempotency_store(scope, {"id": "p-9"})
    idempotency.idempotency_release(scope)
    hit, stored = idempotency.idempotency_lookup(scope)
    assert hit is True
    assert stored == {"id": "p-9"}
