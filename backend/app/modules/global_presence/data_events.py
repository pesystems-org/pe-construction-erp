# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Bridge domain events onto the global-presence WebSocket channel.

BroadcastChannel (``crossTabSync.ts``) only reaches tabs of the same
browser on the same origin: another estimator's write, a match run
finishing on someone else's machine, a price set from a second device -
none of those reach this tab's react-query cache, so a pending-review
panel can keep showing "pending" long after the ruling landed.

The event bus already emits the writes that matter after commit
(``boq.position.*``, ``cost.match.*``), and the presence hub already keeps
one WebSocket per tab grouped into per-project rooms. This subscriber is
the wire between them: a ``data_changed`` frame carries the event kind,
the project, and the entity id, and every tab in the room invalidates its
cache against the now-durable write.

Scoped deliberately to data events with a visible cache: domain events
without a project (system notices, webhooks) never leave this function,
and the room scoping of ``GlobalPresenceHub.broadcast`` means a tab in a
different project learns nothing it could not already open.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from app.core.events import Event
from app.modules.global_presence.hub import global_presence_hub

logger = logging.getLogger(__name__)

# Event-name prefixes that change data visible in the SPA cache. Kept as a
# whitelist rather than "forward everything": an event the frontend has no
# surface for is a free invalidation storm for every open tab. All of
# ``boq.*`` qualifies - those events already exist to drive the activity
# log and the vector index (``boq/events.py``), i.e. they are exactly the
# "data changed" set by definition: positions, sections, markups, quantity
# links, rate propagation, whole-BOQ lifecycle.
_FORWARD_PREFIXES: tuple[str, ...] = (
    "boq.",
    "cost.match.",
)

# ``boq`` rows never change project once created, so the boq_id →
# project_id resolution is cached for the life of the process. Dict size
# is bounded by the number of BOQs in the install - modest by definition.
_boq_project_cache: dict[str, uuid.UUID] = {}


async def _project_id_for(data: dict[str, Any]) -> uuid.UUID | None:
    """Resolve the project an event belongs to.

    Events carry ``project_id`` (cost_match payloads) or only ``boq_id``
    (boq.* payloads). The latter needs one lookup - cached, since the
    mapping is immutable.
    """
    raw = data.get("project_id")
    if raw:
        try:
            return uuid.UUID(str(raw))
        except (TypeError, ValueError):
            pass
    boq_id = data.get("boq_id")
    if not boq_id:
        return None
    key = str(boq_id)
    if key in _boq_project_cache:
        return _boq_project_cache[key]
    try:
        from app.database import async_session_factory
        from app.modules.boq.models import BOQ

        async with async_session_factory() as session:
            boq = await session.get(BOQ, uuid.UUID(key))
            if boq is None or boq.project_id is None:
                return None
            _boq_project_cache[key] = boq.project_id
            return boq.project_id
    except Exception:  # noqa: BLE001 - resolution must never fail an event
        logger.debug("data-events: boq %s project lookup failed", key)
        return None


async def forward_data_event_to_presence(event: Event) -> None:
    """Wildcard event-bus subscriber pushing ``data_changed`` to the room.

    Runs detached after commit (``publish_after_commit`` publishers) or
    detached from the request path, so a slow room never stalls the write
    it describes. Failures are swallowed - the write already committed;
    a missed invalidation only means a stale cache, never a lost change.
    """
    try:
        if not event.name.startswith(_FORWARD_PREFIXES):
            return
        data = event.data or {}
        project_id = await _project_id_for(data)
        if project_id is None:
            return
        entity_id = (
            data.get("position_id")
            or data.get("result_id")
            or data.get("run_id")
            or data.get("boq_id")
            or data.get("section_id")
        )
        await global_presence_hub.broadcast(
            project_id,
            {
                "event": "data_changed",
                "kind": event.name,
                "project_id": str(project_id),
                "entity_id": str(entity_id) if entity_id else None,
                "version": data.get("version"),
            },
        )
    except Exception:  # noqa: BLE001 - broadcast is best-effort by contract
        logger.debug("data-events: forward of %s failed", event.name)
