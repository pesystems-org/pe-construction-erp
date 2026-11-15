# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""``boq.update_positions_batch`` - one card, many BOQ lines (F5 of the audit).

The single-line spec forces the assistant to spam N cards for one audit's
findings (e.g. 21 unit fixes from ``audit_boq_units``). This spec takes a list
of per-line updates, shows every before→after on one card, and applies them
line-by-line under per-line savepoints so one drifting line fails alone
without taking the batch down with it.

Same guarantees as ``boq.update_position``: only description/quantity/unit/
unit_rate move, ``before_state`` conflicts refuse stale applies, undo
restores each line that still holds what was applied. A line that changed
underneath between proposal and apply is skipped honestly and reported in
the result, not silently overwritten.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, ClassVar

from app.modules.erp_chat.actions._boq import (
    get_bill,
    get_line,
    line_total,
    position_url,
    resolve_bill,
)
from app.modules.erp_chat.actions._common import load_project, resolve_project
from app.modules.erp_chat.actions.base import (
    ActionConflictError,
    ActionContext,
    ActionDraft,
    ActionNotFoundError,
    ActionSpec,
    ActionValidationError,
    AppliedResult,
    FieldErrors,
    coerce_uuid,
    decimal_str,
    make_field,
    make_note,
    parse_decimal,
    parse_text,
    same_value,
    to_number,
)
from app.modules.erp_chat.actions.boq_update_position import _update_values
from app.modules.erp_chat.schemas import ActionEntityRef, ActionField

if TYPE_CHECKING:
    from app.modules.erp_chat.models import ChatAction

EDITABLE: tuple[str, ...] = ("description", "quantity", "unit", "unit_rate")
_NUMERIC: frozenset[str] = frozenset({"quantity", "unit_rate"})
_MAX_LINES = 50


class BOQUpdatePositionsBatchSpec(ActionSpec):
    """Propose edits to many BOQ lines as one reviewable card."""

    action_type: ClassVar[str] = "boq.update_positions_batch"
    tool_name: ClassVar[str] = "propose_update_boq_positions"
    tool_description: ClassVar[str] = (
        "Propose edits to MANY BOQ lines as one card - for audit-driven fixes "
        "(unit audit, price audit findings) instead of spamming one card per "
        "line. Each update names a line by position_id or ordinal plus the "
        "fields that change: description, quantity, unit, unit_rate. Max 50 "
        "lines per card; run the audit first and feed its flagged ids in. "
        "Nothing is saved: the operator reviews every before→after and applies."
    )
    input_properties: ClassVar[dict[str, Any]] = {
        "project_id": {"type": "string", "description": "Project UUID. Omit to use the open project."},
        "boq_id": {"type": "string", "description": "UUID of the bill all lines live in."},
        "boq": {"type": "string", "description": "Name of the bill, when you do not have its id."},
        "reason": {"type": "string", "maxLength": 300, "description": "Why this batch, e.g. 'unit audit findings'."},
        "updates": {
            "type": "array",
            "maxItems": _MAX_LINES,
            "items": {
                "type": "object",
                "properties": {
                    "position_id": {"type": "string"},
                    "ordinal": {"type": "string"},
                    "description": {"type": "string", "maxLength": 5000},
                    "quantity": {"type": "number", "minimum": 0},
                    "unit": {"type": "string", "maxLength": 20},
                    "unit_rate": {"type": "number", "minimum": 0},
                },
            },
            "description": "Per-line updates; each entry identifies one line and its changed fields.",
        },
    }
    required_args: ClassVar[tuple[str, ...]] = ("updates",)
    entity_type: ClassVar[str] = "position"
    apply_permissions: ClassVar[tuple[str, ...]] = ("boq.update",)
    revert_permissions: ClassVar[tuple[str, ...]] = ("boq.update",)
    reversible: ClassVar[bool] = True
    modules: ClassVar[tuple[str, ...]] = ("oe_boq",)

    async def _resolve_line(self, ctx: ActionContext, entry: dict[str, Any], bill_ids: set[uuid.UUID]) -> Any:
        """One update entry -> its line, constrained to the bill when known."""
        from sqlalchemy import select

        from app.modules.boq.models import Position

        raw_id = entry.get("position_id")
        if raw_id not in (None, ""):
            pid = coerce_uuid(raw_id)
            line = await get_line(ctx, pid) if pid is not None else None
            if line is None or line.boq_id not in bill_ids:
                raise ActionValidationError(code="position_not_found", params={"ordinal": str(raw_id)[:12]})
            return line
        ordinal = (entry.get("ordinal") or "").strip()
        if not ordinal:
            raise ActionValidationError(code="position_not_found", params={"ordinal": "?"})
        stmt = select(Position.id).where(Position.boq_id.in_(list(bill_ids)), Position.ordinal == ordinal)
        hits = (await ctx.session.execute(stmt)).scalars().all()
        if len(hits) != 1:
            raise ActionValidationError(
                code="position_not_found" if not hits else "position_ambiguous",
                params={"ordinal": ordinal},
            )
        line = await get_line(ctx, hits[0])
        if line is None:
            raise ActionValidationError(code="position_not_found", params={"ordinal": ordinal})
        return line

    async def build(
        self,
        ctx: ActionContext,
        args: dict[str, Any],
        *,
        prior: ChatAction | None = None,
    ) -> ActionDraft:
        errors = FieldErrors()
        updates = args.get("updates")
        if not isinstance(updates, list) or not updates:
            raise ActionValidationError(code="no_updates")
        if len(updates) > _MAX_LINES:
            raise ActionValidationError(code="too_many_updates", params={"max": _MAX_LINES})

        project = await resolve_project(ctx, args)
        bills = [await resolve_bill(ctx, project.id, args)]
        bill = bills[0]
        if bill is None:
            raise ActionValidationError(code="no_boq")
        if bill.is_locked:
            raise ActionConflictError(code="locked", params={"boq": bill.name})
        try:
            await ctx.require_project_access(bill.project_id)
        except ActionNotFoundError as exc:
            raise ActionNotFoundError(code="position_not_found") from exc
        bill_ids = {bill.id}

        per_line: list[dict[str, Any]] = []
        before_lines: dict[str, dict[str, Any]] = {}
        fields: list[ActionField] = []
        seen: set[str] = set()
        for i, entry in enumerate(updates):
            if not isinstance(entry, dict):
                raise ActionValidationError(code="no_updates")
            line = await self._resolve_line(ctx, entry, bill_ids)
            key = str(line.id)
            if key in seen:
                continue
            seen.add(key)
            if line.is_section:
                raise ActionValidationError(code="position_is_section", params={"ordinal": line.ordinal})
            changes: dict[str, Any] = {}
            for field_name in EDITABLE:
                if field_name not in entry or entry.get(field_name) is None:
                    continue
                if field_name in _NUMERIC:
                    number = parse_decimal(entry, field_name, errors, required=True)
                    if number is not None:
                        changes[field_name] = decimal_str(number)
                else:
                    limit = 5000 if field_name == "description" else 20
                    text = parse_text(entry, field_name, errors, required=field_name == "unit", max_length=limit)
                    if text is not None:
                        changes[field_name] = text
            errors.raise_if_any()
            state = line.state()
            changes = {k: v for k, v in changes.items() if not same_value(v, state.get(k))}
            if not changes:
                continue
            before_lines[key] = state
            per_line.append({"position_id": key, **changes})
            parts = ", ".join(f"{k}: {state.get(k)} → {v}" for k, v in changes.items())
            fields.append(make_field(f"line_{i}", "text", f"поз. {line.ordinal} — {parts}", editable=False))
        if not per_line:
            raise ActionValidationError(code="no_change")

        project_obj = await load_project(ctx, bill.project_id)
        reason = (args.get("reason") or "").strip()
        payload = {
            "project_id": str(bill.project_id),
            "boq_id": str(bill.id),
            "updates": per_line,
        }
        if reason:
            payload["reason"] = reason[:300]
        notes = [make_note("batch_line_count", params={"count": len(per_line)}, tone="info")]
        return ActionDraft(
            payload=payload,
            fields=fields[:40],
            project_id=bill.project_id,
            subtitle=f"{bill.name} — {len(per_line)} lines",
            target=ActionEntityRef(entity_type="boq", entity_id=str(bill.id), label=bill.name, url=None),
            before_state={"lines": before_lines, "currency": project_obj.currency or None},
            notes=notes,
        )

    async def check_apply_gates(self, ctx: ActionContext, payload: dict[str, Any]) -> None:
        ctx.require_permissions(self.apply_permissions)
        bill = await get_bill(ctx, coerce_uuid(payload.get("boq_id")))
        if bill is None:
            raise ActionNotFoundError(code="position_not_found")
        if bill.is_locked:
            raise ActionConflictError(code="locked", params={"boq": bill.name})
        await ctx.require_project_access(bill.project_id)

    async def apply(self, ctx: ActionContext, action: ChatAction, draft: ActionDraft) -> AppliedResult:
        from app.modules.boq.schemas import PositionUpdate
        from app.modules.boq.service import BOQService

        before_lines = (draft.before_state or {}).get("lines") or {}
        applied: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        svc = BOQService(ctx.session)
        for upd in draft.payload.get("updates") or []:
            position_id = coerce_uuid(upd.get("position_id"))
            line = await get_line(ctx, position_id)
            entry = {"position_id": str(position_id), "ordinal": getattr(line, "ordinal", None)}
            if line is None:
                skipped.append({**entry, "reason": "missing"})
                continue
            wanted = {k: upd[k] for k in EDITABLE if k in upd}
            current = line.state()
            expected = before_lines.get(str(position_id)) or {}
            drifted = [k for k in wanted if k in expected and not same_value(current.get(k), expected.get(k))]
            if drifted:
                skipped.append({**entry, "reason": f"target_changed: {', '.join(drifted)}"})
                continue
            try:
                async with ctx.session.begin_nested():
                    position = await svc.update_position(
                        position_id,
                        PositionUpdate(**_update_values(wanted)),
                        actor_id=ctx.user_id,
                    )
                applied.append(
                    {
                        **entry,
                        "changes": wanted,
                        "before": {k: expected.get(k) for k in wanted},
                        "unit_rate": str(position.unit_rate),
                    }
                )
            except Exception as exc:  # one bad line must not sink the batch
                skipped.append({**entry, "reason": f"apply_failed: {exc}"})
        if not applied and skipped:
            raise ActionConflictError(code="all_lines_skipped", params={"count": len(skipped)})
        last = applied[-1]
        return AppliedResult(
            entity_type=self.entity_type,
            entity_id=last["position_id"],
            label=f"{len(applied)} lines updated, {len(skipped)} skipped",
            url=position_url(coerce_uuid(draft.payload.get("boq_id")), coerce_uuid(last["position_id"])),
            after_state={"applied": applied, "skipped": skipped},
            audit_action="updated",
            before_state={"lines": before_lines},
        )

    async def check_revert_gates(self, ctx: ActionContext, action: ChatAction) -> None:
        ctx.require_permissions(self.revert_permissions)
        result = (action.result or {}).get("after_state") or {}
        if not (result.get("applied")):
            raise ActionConflictError(code="target_missing")
        bill = await get_bill(ctx, coerce_uuid((action.payload or {}).get("boq_id")))
        if bill is not None and bill.is_locked:
            raise ActionConflictError(code="locked", params={"boq": bill.name})

    async def revert(self, ctx: ActionContext, action: ChatAction) -> dict[str, Any] | None:
        from app.modules.boq.schemas import PositionUpdate
        from app.modules.boq.service import BOQService

        result = (action.result or {}).get("after_state") or {}
        applied = result.get("applied") or []
        svc = BOQService(ctx.session)
        restored = 0
        for entry in reversed(applied):
            position_id = coerce_uuid(entry.get("position_id"))
            line = await get_line(ctx, position_id)
            if line is None:
                continue
            wanted_before = entry.get("before") or {}
            current = line.state()
            if any(not same_value(current.get(k), (entry.get("changes") or {}).get(k)) for k in wanted_before):
                continue  # someone touched it after apply - leave it alone
            await svc.update_position(
                position_id,
                PositionUpdate(**_update_values(wanted_before)),
                actor_id=ctx.user_id,
            )
            restored += 1
        return {"restored": restored}
