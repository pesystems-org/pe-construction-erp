# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""``project.create`` - the assistant proposes a project, a person creates it.

Mirrors ``POST /api/v1/projects/``: that route is gated only by
authentication (``CurrentUserId``) - any signed-in user may create a project -
so ``apply_permissions`` is empty and the apply gates carry no extra check.
The write itself goes through ``ProjectService.create_project`` exactly as
the route does, with the person clicking Apply as the owner.

Typical source: ``eop_project_card`` - a pulled tender dossier yields the
name, contracting authority, tender id/number, estimated value and deadline,
and when no existing project matches, the card proposes creation with those
facts pre-filled. Tender facts land in ``custom_fields`` (they are tender
metadata, not contract facts: ``contract_value`` stays empty - an estimate
is not a signed contract). Fields the dossier did not state are left empty,
never guessed.

Undo is not offered: deleting a project cascades through every module's
data, and the card should not pretend that is a click.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, ClassVar

from app.modules.erp_chat.actions.base import (
    ActionContext,
    ActionDraft,
    ActionSpec,
    AppliedResult,
    FieldErrors,
    decimal_str,
    make_field,
    make_note,
    parse_decimal,
    parse_text,
)

if TYPE_CHECKING:
    from app.modules.erp_chat.models import ChatAction

# Tender provenance keys stored under ``custom_fields`` - kept beside the
# applied-by/requested-by stamps so a project born from a dossier always
# says which dossier.
_TENDER_KEYS: tuple[str, ...] = (
    "contracting_authority",
    "tender_id",
    "tender_number",
    "estimated_value_no_vat",
    "deadline",
)


def project_url(project_id: Any) -> str:
    """Deep link to the new project's page."""
    return f"/projects/{project_id}"


class ProjectCreateSpec(ActionSpec):
    """Propose a new project - dossier facts pre-fill the card, a person applies."""

    action_type: ClassVar[str] = "project.create"
    tool_name: ClassVar[str] = "propose_create_project"
    tool_description: ClassVar[str] = (
        "Propose creating a new project, typically from a pulled EOP tender dossier "
        "(eop_project_card). Nothing is saved: the user sees a card with the project "
        "name and the tender facts, and applies, edits or rejects it. Fill only what "
        "the dossier or the user actually stated - leave unknown fields empty rather "
        "than guessing."
    )
    input_properties: ClassVar[dict[str, Any]] = {
        "name": {"type": "string", "maxLength": 255, "description": "Project name - usually the tender's subject."},
        "description": {"type": "string", "maxLength": 5000, "description": "Scope description, optional."},
        "region": {"type": "string", "maxLength": 100, "description": "Region/market identifier (e.g. BG, DACH); optional."},
        "currency": {"type": "string", "maxLength": 10, "description": "ISO 4217 currency code, e.g. EUR, BGN."},
        "contracting_authority": {
            "type": "string",
            "maxLength": 300,
            "description": "Възложител - the tender's contracting authority, as stated in the dossier.",
        },
        "tender_id": {"type": "string", "maxLength": 40, "description": "CAIS EOP tender id, e.g. 'T610421'."},
        "tender_number": {"type": "string", "maxLength": 60, "description": "The dossier's procedure number, e.g. '00038-2026-0048'."},
        "estimated_value_no_vat": {
            "type": "number",
            "description": "Прогнозна стойност без ДДС stated in the dossier - stored as tender metadata, never as contract value.",
        },
        "deadline": {"type": "string", "maxLength": 40, "description": "Tender offer deadline, as stated (e.g. '2026-10-27 00:59')."},
    }
    required_args: ClassVar[tuple[str, ...]] = ("name",)
    entity_type: ClassVar[str] = "project"
    # POST /projects/ is gated by authentication alone - any signed-in user may
    # create a project - so there is no permission tuple to mirror.
    apply_permissions: ClassVar[tuple[str, ...]] = ()
    reversible: ClassVar[bool] = False
    modules: ClassVar[tuple[str, ...]] = ("oe_projects",)

    async def build(
        self,
        ctx: ActionContext,
        args: dict[str, Any],
        *,
        prior: ChatAction | None = None,
    ) -> ActionDraft:
        errors = FieldErrors()
        name = parse_text(args, "name", errors, required=True, max_length=255)
        description = parse_text(args, "description", errors, max_length=5000)
        region = parse_text(args, "region", errors, max_length=100)
        currency = parse_text(args, "currency", errors, max_length=10)
        tender: dict[str, Any] = {}
        for key in _TENDER_KEYS:
            if key == "estimated_value_no_vat":
                tender[key] = decimal_str(parse_decimal(args, key, errors))
            else:
                tender[key] = parse_text(args, key, errors, max_length=300)
        errors.raise_if_any()

        payload: dict[str, Any] = {
            "name": name,
            "description": description,
            "region": region,
            "currency": currency,
            **tender,
        }
        fields = [
            make_field("name", "text", name, editable=True, required=True),
            make_field("description", "longtext", description, editable=True),
            make_field("region", "text", region, editable=True),
            make_field("currency", "text", currency, editable=True),
            make_field("contracting_authority", "text", tender["contracting_authority"], editable=True),
            make_field("tender_id", "text", tender["tender_id"], editable=True),
            make_field("tender_number", "text", tender["tender_number"], editable=True),
            make_field(
                "estimated_value_no_vat",
                "number",
                tender["estimated_value_no_vat"],
                editable=True,
                currency=currency,
            ),
            make_field("deadline", "text", tender["deadline"], editable=True),
        ]
        notes = []
        if tender.get("tender_id"):
            notes.append(make_note("project_tender_source", params={"tender": tender["tender_id"]}))
        return ActionDraft(
            payload=payload,
            fields=fields,
            project_id=ctx.project_id,
            subtitle=name,
            notes=notes,
        )

    async def check_apply_gates(self, ctx: ActionContext, payload: dict[str, Any]) -> None:
        # The REST route checks authentication only; being here means signed in.
        ctx.require_permissions(self.apply_permissions)

    async def apply(self, ctx: ActionContext, action: ChatAction, draft: ActionDraft) -> AppliedResult:
        from app.config import get_settings
        from app.modules.projects.schemas import ProjectCreate
        from app.modules.projects.service import ProjectService

        payload = draft.payload
        custom_fields: dict[str, Any] = {
            key: payload[key] for key in _TENDER_KEYS if payload.get(key) not in (None, "")
        }
        custom_fields.update(
            {
                "via": "ai_assistant",
                "ai_action_id": str(action.id),
                "requested_by": str(action.requested_by),
                "approved_by": str(ctx.user_id),
            }
        )
        data = ProjectCreate(
            name=payload["name"],
            description=payload.get("description") or "",
            region=payload.get("region") or "",
            currency=payload.get("currency") or "",
            custom_fields=custom_fields or None,
        )
        service = ProjectService(ctx.session, get_settings())
        try:
            project = await service.create_project(data, owner_id=ctx.user_id)
        except Exception as exc:  # noqa: BLE001 - service raises HTTPException or a domain error
            from fastapi import HTTPException

            from app.modules.erp_chat.actions.base import error_from_http

            if isinstance(exc, HTTPException):
                raise error_from_http(exc) from exc
            raise
        after_state = {
            "name": project.name,
            "project_code": getattr(project, "project_code", None),
            "currency": getattr(project, "currency", None),
            "tender_id": payload.get("tender_id"),
            "contracting_authority": payload.get("contracting_authority"),
        }
        return AppliedResult(
            entity_type="project",
            entity_id=str(project.id),
            label=project.name,
            url=project_url(project.id),
            after_state=after_state,
            audit_action="created",
        )
