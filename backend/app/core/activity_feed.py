# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Activity feed - aggregates recent actions from the audit log.

Usage:
    GET /api/v1/activity?project_id=X&limit=20

Returns a chronological feed of recent actions across all modules,
enriched with entity details for human-friendly display.
"""

import logging
import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEntry

logger = logging.getLogger(__name__)

# Map entity_type to human-readable labels and icon hints for the frontend
_ENTITY_META: dict[str, dict[str, str]] = {
    "project": {"icon": "folder", "url_tpl": "/projects/{entity_id}"},
    "boq": {"icon": "table", "url_tpl": "/boq/{entity_id}"},
    "position": {"icon": "list", "url_tpl": "/boq"},
    "contact": {"icon": "users", "url_tpl": "/contacts"},
    "document": {"icon": "file", "url_tpl": "/documents"},
    "rfi": {"icon": "help-circle", "url_tpl": "/rfi"},
    "task": {"icon": "check-square", "url_tpl": "/tasks"},
    "cost_item": {"icon": "database", "url_tpl": "/costs"},
    "meeting": {"icon": "calendar", "url_tpl": "/meetings"},
    "inspection": {"icon": "clipboard", "url_tpl": "/inspections"},
    "quality_inspection": {"icon": "clipboard", "url_tpl": "/inspections"},
    "ncr": {"icon": "alert-triangle", "url_tpl": "/ncr"},
    "invoice": {"icon": "receipt", "url_tpl": "/finance"},
    "submittal": {"icon": "file-text", "url_tpl": "/submittals"},
    "safety_observation": {"icon": "shield", "url_tpl": "/safety"},
    "safety_incident": {"icon": "shield", "url_tpl": "/safety"},
    "transmittal": {"icon": "send", "url_tpl": "/transmittals"},
    "variation": {"icon": "git-branch", "url_tpl": "/variations"},
    "change_order": {"icon": "git-branch", "url_tpl": "/variations"},
    "purchase_order": {"icon": "shopping-cart", "url_tpl": "/procurement"},
    "schedule": {"icon": "calendar", "url_tpl": "/schedule"},
}


def _resolve_activity_scope(payload: dict[str, Any] | None) -> tuple[bool, bool, uuid.UUID | None]:
    """Return ``(is_admin, is_platform_admin, caller_tid_uuid)`` fail-closed."""
    from app.modules.accounts.scope import current_account_id, current_scope

    is_admin = isinstance(payload, dict) and payload.get("role") == "admin"
    has_pa_claim = isinstance(payload, dict) and "is_platform_admin" in payload
    has_tid_claim = isinstance(payload, dict) and "tenant_id" in payload
    if has_pa_claim:
        is_platform_admin = payload["is_platform_admin"] is True
    else:
        scope = current_scope()
        is_platform_admin = scope is not None and scope.is_platform_admin is True
    if is_platform_admin:
        return is_admin, True, None
    caller_tid = payload["tenant_id"] if has_tid_claim else current_account_id()
    if caller_tid is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant scope required to access activity feed",
        )
    try:
        tid_uuid = caller_tid if isinstance(caller_tid, uuid.UUID) else uuid.UUID(str(caller_tid))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid tenant scope",
        ) from exc
    return is_admin, False, tid_uuid


async def _verify_project_for_activity(
    session: AsyncSession,
    project_id: str,
    *,
    user_id: str | uuid.UUID | None,
    is_admin: bool,
    is_platform_admin: bool,
    caller_tid_uuid: uuid.UUID | None,
) -> str:
    """Verify project exists, belongs to caller's tenant, and caller may view it."""
    from app.modules.projects.models import Project
    from app.modules.teams.access import is_project_member

    try:
        project_uuid = uuid.UUID(str(project_id))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found") from exc

    project = (await session.execute(select(Project).where(Project.id == project_uuid))).scalar_one_or_none()
    if project is None or project.status == "archived":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    if not is_platform_admin:
        proj_tid = getattr(project, "tenant_id", None)
        if caller_tid_uuid is None or proj_tid is None or str(proj_tid).lower() != str(caller_tid_uuid).lower():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    if is_platform_admin or (is_admin and caller_tid_uuid is not None):
        return str(project_uuid)
    if user_id is not None and str(project.owner_id) == str(user_id):
        return str(project_uuid)
    try:
        uid = uuid.UUID(str(user_id)) if user_id is not None else None
    except (ValueError, TypeError):
        uid = None
    if uid is not None and await is_project_member(session, project_uuid, uid):
        return str(project_uuid)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")


async def get_activity_feed(
    session: AsyncSession,
    project_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
    *,
    user_id: str | uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate recent activity from the audit log.

    Returns a list of activity entries, each with:
        type, entity_type, entity_id, title, action, user_id,
        user_name, timestamp, url, icon, details
    """
    is_admin, is_platform_admin, caller_tid_uuid = _resolve_activity_scope(payload)
    stmt = select(AuditEntry).order_by(AuditEntry.created_at.desc())

    if not is_platform_admin:
        tenant_col = getattr(AuditEntry, "tenant_id", None)
        if tenant_col is None:
            return []
        stmt = stmt.where(tenant_col == caller_tid_uuid)

    if project_id is not None:
        project_id = await _verify_project_for_activity(
            session,
            project_id,
            user_id=user_id,
            is_admin=is_admin,
            is_platform_admin=is_platform_admin,
            caller_tid_uuid=caller_tid_uuid,
        )
        # Filter audit entries where details contains the project_id.
        # Since details is JSON, we check for entries that have a matching
        # project_id in the details column OR the entity_type is "project"
        # and entity_id matches.
        from sqlalchemy import Text, cast, or_

        stmt = stmt.where(
            or_(
                # Direct project entity
                (AuditEntry.entity_type == "project") & (AuditEntry.entity_id == project_id),
                # Entries that reference the project anywhere in the details JSON.
                # ``details`` is a generic JSON column → JSONB on PostgreSQL, and a
                # bare ``.contains()`` compiles to ``details LIKE '%id%'`` which PG
                # rejects ("operator does not exist: jsonb ~~ text"). Cast to text
                # first so the substring search runs on the JSON serialisation on
                # both dialects (matching the original SQLite behaviour).
                cast(AuditEntry.details, Text).contains(project_id),
            )
        )
    elif not is_platform_admin and not is_admin:
        # Unscoped feed for non-admin callers shows only their own actions.
        try:
            caller_uid = uuid.UUID(str(user_id)) if user_id is not None else None
        except (ValueError, TypeError):
            caller_uid = None
        if caller_uid is None:
            return []
        stmt = stmt.where(AuditEntry.user_id == caller_uid)

    stmt = stmt.offset(offset).limit(limit)
    result = await session.execute(stmt)
    entries = result.scalars().all()

    # Collect unique user_ids for name resolution
    user_ids = {str(e.user_id) for e in entries if e.user_id}
    user_names = await _resolve_user_names(
        session,
        user_ids,
        caller_tid_uuid=None if is_platform_admin else caller_tid_uuid,
    )

    feed: list[dict[str, Any]] = []
    for entry in entries:
        meta = _ENTITY_META.get(entry.entity_type, {})
        icon = meta.get("icon", "activity")
        url_tpl = meta.get("url_tpl", "")
        url = url_tpl.format(entity_id=entry.entity_id or "") if url_tpl else ""

        # Build a human-readable title from action + entity_type + details
        title = _build_title(entry)
        user_id_str = str(entry.user_id) if entry.user_id else None

        feed.append(
            {
                "type": entry.action,
                "entity_type": entry.entity_type,
                "entity_id": entry.entity_id,
                "title": title,
                "action": entry.action,
                "user_id": user_id_str,
                "user_name": user_names.get(user_id_str, "System") if user_id_str else "System",
                "timestamp": entry.created_at.isoformat() if entry.created_at else None,
                "url": url,
                "icon": icon,
                "details": entry.details,
            }
        )

    return feed


def _build_title(entry: AuditEntry) -> str:
    """Build a human-readable description from the audit entry."""
    action = entry.action.replace("_", " ").title()
    entity = entry.entity_type.replace("_", " ").title()

    # Try to extract a meaningful name from details
    details = entry.details or {}
    name = (
        details.get("name")
        or details.get("title")
        or details.get("subject")
        or details.get("company_name")
        or details.get("transmittal_number")
        or details.get("rfi_number")
        or details.get("ncr_number")
        or details.get("inspection_number")
        or details.get("meeting_number")
        or details.get("document_name")
        or ""
    )

    if name:
        return f"{action} {entity}: {str(name)[:100]}"
    return f"{action} {entity}"


async def _resolve_user_names(
    session: AsyncSession,
    user_ids: set[str],
    *,
    caller_tid_uuid: uuid.UUID | None = None,
) -> dict[str, str]:
    """Resolve user UUIDs to full names, scoped to ``caller_tid_uuid`` when set."""
    if not user_ids:
        return {}

    try:
        from app.modules.accounts.models import AccountMembership
        from app.modules.users.models import User

        parsed_ids = []
        for uid in user_ids:
            try:
                parsed_ids.append(uuid.UUID(uid))
            except (ValueError, AttributeError):
                continue

        if not parsed_ids:
            return {}

        stmt = select(User.id, User.full_name).where(User.id.in_(parsed_ids))
        deleted_col = getattr(User, "deleted_at", None)
        if deleted_col is not None:
            stmt = stmt.where(deleted_col.is_(None))
        if caller_tid_uuid is not None:
            stmt = stmt.join(AccountMembership, AccountMembership.user_id == User.id).where(
                AccountMembership.account_id == caller_tid_uuid
            )
        savepoint = None
        if hasattr(session, "begin_nested"):
            try:
                savepoint = session.begin_nested()
            except (AttributeError, TypeError):
                savepoint = None
        if savepoint is not None:
            async with savepoint:
                rows = (await session.execute(stmt)).all()
        else:
            rows = (await session.execute(stmt)).all()
        return {str(row[0]): row[1] for row in rows if row[1]}
    except Exception:
        logger.debug("Failed to resolve user names", exc_info=True)
        return {}
