# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""``boq.assign_norm`` and ``boq.assign_norms_batch`` - Apply/Reject chat cards for assigning
a canonical СЕК/УСН norm (``jifwr``), tender precedent (``precedent_id``), or synthesized
In-House Company Analysis (``company_analysis=True``) to one or many BOQ positions.
"""

from __future__ import annotations

import copy
import json
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import select, text

from app.modules.erp_chat.actions import labels
from app.modules.erp_chat.actions._boq import (
    LineRow,
    get_bill,
    get_line,
    position_url,
    project_bills,
    resolve_bill,
    verify_bill_access,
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
    make_field,
    parse_text,
)
from app.modules.erp_chat.actions.boq_update_position import _find_by_ordinal
from app.modules.erp_chat.schemas import ActionEntityRef, ActionField

if TYPE_CHECKING:
    from app.modules.erp_chat.models import ChatAction


async def _current_norm_summary(session: Any, position_id: uuid.UUID) -> tuple[str, str, dict[str, Any]]:
    row = (
        await session.execute(
            text("SELECT metadata FROM oe_boq_position WHERE id = :id"),
            {"id": str(position_id)},
        )
    ).scalar()
    md = dict(row or {})
    na = md.get("norm_analysis") or {}
    code = str(md.get("norm_jifwr") or na.get("jifwr") or ("Анализ" if na.get("precedent") else "") or "—")
    name = str(na.get("norm_name") or (na.get("precedent") or {}).get("name") or "")
    return code, name, md


async def _apply_norm_to_line(
    ctx: ActionContext,
    position_id: uuid.UUID,
    *,
    jifwr: str | None,
    norm_name: str | None,
    precedent_id: str | None,
    company_analysis: bool,
    scale_to_kcc: bool,
) -> dict[str, Any]:
    from app.modules.boq.models import Position
    from app.modules.boq.router import NormAnalysisApplyRequest, apply_position_norm_analysis
    from app.modules.boq.service import BOQService
    from app.modules.boq.tender_package import (
        apply_inhouse_company_analysis_to_position,
        is_modern_non_sek_item,
    )

    pos_row = (
        await ctx.session.execute(
            text("SELECT id, ordinal, description, unit, unit_rate FROM oe_boq_position WHERE id = :id"),
            {"id": str(position_id)},
        )
    ).mappings().first()
    if not pos_row:
        raise ActionNotFoundError(code="position_not_found")

    desc = str(pos_row["description"] or "").strip()
    unit = str(pos_row["unit"] or "бр.").strip() or "бр."
    ordinal = str(pos_row["ordinal"] or "1")
    rate_f = float(Decimal(str(pos_row["unit_rate"] or "10.0")))

    j_clean = (jifwr or "").strip()
    is_fa = (
        company_analysis
        or j_clean.upper().startswith(("ФА-", "FA-", "РЦ", "*"))
        or (not j_clean and not precedent_id)
        or (not precedent_id and is_modern_non_sek_item(desc))
    )

    if not is_fa and j_clean:
        from app.modules.norm_expansion.gaudi_analysis import explode_norm

        exploded = await explode_norm(ctx.session, j_clean, to_unit=unit)
        if exploded and exploded.get("components"):
            norm_title = str(exploded.get("norm_name") or norm_name or j_clean)
            l_t: list[tuple[str, str, float, float]] = []
            m_t: list[tuple[str, str, float, float]] = []
            mat_t: list[tuple[str, str, float, float]] = []
            for comp in exploded["components"]:
                c_name = str(comp.get("name") or comp.get("resource_name") or "Ресурс")
                c_unit = str(comp.get("unit") or "бр.")
                c_qty = float(comp.get("quantity") or comp.get("qty") or 0.1)
                c_rate = float(comp.get("rate") or 10.0)
                gid = int(comp.get("group_id") if comp.get("group_id") is not None else 1)
                if gid == 0:
                    l_t.append((c_name, c_unit, max(0.01, c_qty), 7.50))
                elif gid == 2:
                    m_t.append((c_name, c_unit, max(0.005, c_qty), max(10.0, c_rate)))
                else:
                    mat_t.append((c_name, c_unit, max(0.01, c_qty), max(0.50, c_rate)))
            if not l_t:
                l_t.append(("Работник строително-монтажни работи", "ч.ч.", 0.25, 7.50))
            from app.modules.boq.tender_package import conform_2dec_recipe_with_params
            conformed = conform_2dec_recipe_with_params(l_t, m_t, mat_t, max(0.50, rate_f))
            await _persist_conformed_metadata(
                ctx.session, position_id, j_clean, norm_title, unit, conformed, origin="canonical_sek_norm"
            )
            return {
                "jifwr": j_clean,
                "norm_name": norm_title,
                "origin": "canonical_sek_norm",
                "scaled_to_kcc": True,
            }

    from app.modules.boq.tender_package import (
        conform_2dec_recipe_with_params,
        inhouse_recipe_rows,
    )
    # Same template as Авто-нормирай, machines the work needs included (2026-12-03).
    tpl = await inhouse_recipe_rows(ctx.session, desc, None, unit)
    fa_title, l_rows, m_rows, mat_rows = tpl["title"], tpl["labor"], tpl["machinery"], tpl["materials"]
    conformed = conform_2dec_recipe_with_params(l_rows, m_rows, mat_rows, max(0.50, rate_f))
    fa_code = j_clean if j_clean.upper().startswith(("ФА-", "РЦ")) else f"ФА-{ordinal}"
    final_title = norm_name or fa_title
    await _persist_conformed_metadata(
        ctx.session, position_id, fa_code, final_title, unit, conformed, origin="company_analysis"
    )
    return {
        "jifwr": fa_code,
        "norm_name": final_title,
        "origin": "company_analysis",
        "scaled_to_kcc": True,
    }


async def _persist_conformed_metadata(
    session: Any,
    position_id: uuid.UUID,
    code: str,
    title: str,
    unit: str,
    conformed: dict[str, Any],
    *,
    origin: str,
) -> None:
    """Write norm_jifwr, resources, norm_analysis, and sec_price_breakdown via flush() (savepoint-safe)."""
    resources: list[dict[str, Any]] = []
    idx = 0
    src_tag = "gaudi_norm" if origin == "canonical_sek_norm" else "company_analysis"
    for cls_k, rows_c in (("labor", conformed["l_out"]), ("material", conformed["mat_out"]), ("machinery", conformed["m_out"])):
        for it in rows_c:
            idx += 1
            resources.append({
                "kod": f"R-{idx:02d}",
                "name": it[0],
                "unit": it[1],
                "qty": str(it[2]),
                "koef": "1",
                "qty_norm": str(it[2]),
                "kind": cls_k,
                "type": cls_k,
                "rate": str(it[4]),
                "unit_rate": float(it[4]),
                "line_total": str(it[5]),
                "total": float(it[5]),
                "source": src_tag,
            })
    cur_md = (
        await session.execute(
            text("SELECT metadata FROM oe_boq_position WHERE id = :id"),
            {"id": str(position_id)},
        )
    ).scalar()
    md = dict(cur_md or {})
    md["norm_jifwr"] = code
    md["resources"] = resources
    md["norm_analysis"] = {
        "jifwr": code,
        "origin": origin,
        "norm_name": title,
        "unit": unit,
        "scaled_to_kcc": True,
        "charges": {
            "labor_extra_pct": "100",
            "machinery_extra_pct": "30",
            "materials_extra_pct": "8",
            "profit_pct": "10",
        },
        "totals": {
            "labor": str(conformed["l_sum"]),
            "material": str(conformed["mat_sum"]),
            "machinery": str(conformed["m_sum"]),
            "direct": str(conformed["direct"]),
        },
        "derived_unit_rate": str(conformed["final_rate"]),
    }
    md["sec_price_breakdown"] = {
        "labor_total": conformed["l_sum"],
        "materials_total": conformed["mat_sum"],
        "machinery_total": conformed["m_sum"],
        "direct_cost": conformed["direct"],
        "tsr_pct": 0.08,
        "tsr_amount": conformed["mat_ovh"],
        "drt_pct": 1.00,
        "drt_amount": conformed["l_ovh"],
        "drm_pct": 0.30,
        "drm_amount": conformed["m_ovh"],
        "cdop": conformed["cdop"],
        "self_cost": conformed["self_cost"],
        "profit_pct": 0.10,
        "profit_amount": conformed["profit"],
        "unit_price": conformed["final_rate"],
    }
    await session.execute(
        text("UPDATE oe_boq_position SET metadata = CAST(:md AS jsonb) WHERE id = :id"),
        {"md": json.dumps(md, ensure_ascii=False), "id": str(position_id)},
    )
    await session.flush()


class BOQAssignNormSpec(ActionSpec):
    """Propose assigning a СЕК/УСН norm or In-House Фирмен анализ to a single BOQ position."""

    action_type: ClassVar[str] = "boq.assign_norm"
    tool_name: ClassVar[str] = "propose_assign_boq_norm"
    tool_description: ClassVar[str] = (
        "Propose assigning a production norm (СЕК/УСН шифър `jifwr`, tender `precedent_id`, or "
        "synthesized In-House `company_analysis=true`) to a single BOQ position as an Apply/Reject "
        "card in chat. Identify the line by `position_id` or `ordinal` + `boq_id`. When `scale_to_kcc` "
        "is true (default), the recipe conforms to the position's KCC unit rate."
    )
    input_properties: ClassVar[dict[str, Any]] = {
        "project_id": {"type": "string", "description": "Project UUID. Omit to use the open project."},
        "boq_id": {"type": "string", "description": "UUID of the BOQ."},
        "boq": {"type": "string", "description": "Name of the BOQ when boq_id is omitted."},
        "position_id": {"type": "string", "description": "UUID of the BOQ position."},
        "ordinal": {"type": "string", "description": "Position ordinal (e.g. '1.1', '12')."},
        "jifwr": {"type": "string", "description": "Canonical СЕК/УСН norm code (e.g. '0202010100401') or Фирмен анализ code ('ФА-1')."},
        "norm_name": {"type": "string", "description": "Human-readable norm title shown on the card."},
        "precedent_id": {"type": "string", "description": "Optional UUID of a tender precedent analysis."},
        "company_analysis": {"type": "boolean", "description": "Set true when the line is outside the СЕК books and needs a synthesized In-House Фирмен анализ."},
        "scale_to_kcc": {"type": "boolean", "description": "Conform the norm recipe to the position's KCC unit rate (default true)."},
    }
    required_args: ClassVar[tuple[str, ...]] = ()
    entity_type: ClassVar[str] = "position"
    apply_permissions: ClassVar[tuple[str, ...]] = ("boq.update",)
    revert_permissions: ClassVar[tuple[str, ...]] = ("boq.update",)
    reversible: ClassVar[bool] = True
    modules: ClassVar[tuple[str, ...]] = ("oe_boq",)

    async def build(
        self,
        ctx: ActionContext,
        args: dict[str, Any],
        *,
        prior: ChatAction | None = None,
    ) -> ActionDraft:
        errors = FieldErrors()
        raw_id = args.get("position_id")
        if raw_id not in (None, ""):
            position_id = coerce_uuid(raw_id)
            line = await get_line(ctx, position_id) if position_id is not None else None
            if line is None:
                raise ActionValidationError(code="position_not_found")
        else:
            line = await _find_by_ordinal(ctx, args, errors)
        bill = await get_bill(ctx, line.boq_id)
        if bill is None:
            raise ActionValidationError(code="position_not_found")
        await ctx.require_project_access(bill.project_id)
        if line.is_section:
            raise ActionValidationError(code="position_is_section")
        if bill.is_locked:
            raise ActionConflictError(code="locked", params={"boq": bill.name})

        old_code, old_name, old_md = await _current_norm_summary(ctx.session, line.id)
        jifwr = (args.get("jifwr") or "").strip() or (f"ФА-{line.ordinal}" if args.get("company_analysis") else "ФА-Анализ")
        norm_name = (args.get("norm_name") or "").strip() or ("Фирмен анализ (извън СЕК)" if args.get("company_analysis") else "УСН / СЕК Норма")
        precedent_id = (args.get("precedent_id") or "").strip() or None
        company_analysis = bool(args.get("company_analysis", False))
        scale_to_kcc = bool(args.get("scale_to_kcc", True))

        fields: list[ActionField] = [
            make_field("ordinal", "text", str(line.ordinal or ""), editable=False),
            make_field("description", "longtext", str(line.description or ""), editable=False),
            make_field("norm_jifwr", "text", jifwr, before=old_code, editable=True, required=True),
            make_field("norm_name", "text", norm_name, before=old_name or "—", editable=True),
        ]
        payload = {
            "project_id": str(bill.project_id),
            "boq_id": str(bill.id),
            "position_id": str(line.id),
            "jifwr": jifwr,
            "norm_name": norm_name,
            "precedent_id": precedent_id,
            "company_analysis": company_analysis,
            "scale_to_kcc": scale_to_kcc,
        }
        return ActionDraft(
            payload=payload,
            fields=fields,
            project_id=bill.project_id,
            subtitle=bill.name,
            target=ActionEntityRef(
                entity_type=self.entity_type,
                entity_id=str(line.id),
                label=f"{line.ordinal} {(line.description or '')[:60]}".strip(),
                url=position_url(bill.id, line.id),
            ),
            before_state={"norm_jifwr": old_code, "norm_name": old_name, "metadata": copy.deepcopy(old_md)},
            notes=[],
        )

    async def check_apply_gates(self, ctx: ActionContext, payload: dict[str, Any]) -> None:
        ctx.require_permissions(self.apply_permissions)
        pid = coerce_uuid(payload.get("position_id"))
        line = await get_line(ctx, pid) if pid is not None else None
        if line is None:
            raise ActionNotFoundError(code="position_not_found")
        await verify_bill_access(ctx, line.boq_id)

    async def apply(self, ctx: ActionContext, action: ChatAction, draft: ActionDraft) -> AppliedResult:
        position_id = uuid.UUID(draft.payload["position_id"])
        line = await get_line(ctx, position_id)
        if line is None:
            raise ActionNotFoundError(code="position_not_found")
        res = await _apply_norm_to_line(
            ctx,
            position_id,
            jifwr=draft.payload.get("jifwr"),
            norm_name=draft.payload.get("norm_name"),
            precedent_id=draft.payload.get("precedent_id"),
            company_analysis=bool(draft.payload.get("company_analysis")),
            scale_to_kcc=bool(draft.payload.get("scale_to_kcc", True)),
        )
        return AppliedResult(
            entity_type=self.entity_type,
            entity_id=str(position_id),
            label=f"{line.ordinal} -> [{res['jifwr']}] {res['norm_name'][:50]}".strip(),
            url=position_url(line.boq_id, position_id),
            after_state={"norm_jifwr": res["jifwr"], "norm_name": res["norm_name"], "origin": res["origin"]},
            audit_action="norm_assigned",
            before_state={"norm_jifwr": (draft.before_state or {}).get("norm_jifwr")},
        )

    async def check_revert_gates(self, ctx: ActionContext, action: ChatAction) -> None:
        ctx.require_permissions(self.revert_permissions)
        pid = coerce_uuid(action.applied_entity_id)
        line = await get_line(ctx, pid) if pid is not None else None
        if line is None:
            raise ActionConflictError(code="target_missing")
        await verify_bill_access(ctx, line.boq_id)

    async def revert(self, ctx: ActionContext, action: ChatAction) -> dict[str, Any] | None:
        pid = coerce_uuid(action.applied_entity_id)
        if pid is None:
            raise ActionConflictError(code="target_missing")
        old_md = (action.before_state or {}).get("metadata") or {}
        await ctx.session.execute(
            text("UPDATE oe_boq_position SET metadata = CAST(:md AS jsonb) WHERE id = :id"),
            {"md": json.dumps(old_md, ensure_ascii=False), "id": str(pid)},
        )
        await ctx.session.flush()
        return {"norm_jifwr": (action.before_state or {}).get("norm_jifwr") or "—"}


class BOQAssignNormsBatchSpec(ActionSpec):
    """Propose assigning СЕК/УСН norms or In-House Фирмени анализи to up to 50 BOQ positions on a single Apply/Reject card."""

    action_type: ClassVar[str] = "boq.assign_norms_batch"
    tool_name: ClassVar[str] = "propose_assign_boq_norms"
    tool_description: ClassVar[str] = (
        "Propose assigning production norms (СЕК/УСН `jifwr` or In-House `company_analysis=true`) "
        "to MANY BOQ positions (up to 50 lines per card) as one reviewable Apply/Reject card in chat. "
        "Use this when the user asks for per-line norm proposals across a BOQ section or whole KCC."
    )
    input_properties: ClassVar[dict[str, Any]] = {
        "project_id": {"type": "string", "description": "Project UUID. Omit to use the open project."},
        "boq_id": {"type": "string", "description": "UUID of the BOQ."},
        "boq": {"type": "string", "description": "Name of the BOQ when boq_id is omitted."},
        "reason": {"type": "string", "maxLength": 300, "description": "Summary rationale for this norm batch."},
        "assignments": {
            "type": "array",
            "maxItems": 50,
            "items": {
                "type": "object",
                "properties": {
                    "position_id": {"type": "string"},
                    "ordinal": {"type": "string"},
                    "jifwr": {"type": "string", "description": "Canonical СЕК/УСН norm code or 'ФА-...' code."},
                    "norm_name": {"type": "string", "description": "Norm title."},
                    "precedent_id": {"type": "string"},
                    "company_analysis": {"type": "boolean"},
                    "scale_to_kcc": {"type": "boolean"},
                },
            },
            "description": "List of per-line norm assignments (position_id or ordinal + jifwr / company_analysis).",
        },
    }
    required_args: ClassVar[tuple[str, ...]] = ("assignments",)
    entity_type: ClassVar[str] = "boq"
    apply_permissions: ClassVar[tuple[str, ...]] = ("boq.update",)
    revert_permissions: ClassVar[tuple[str, ...]] = ("boq.update",)
    reversible: ClassVar[bool] = True
    modules: ClassVar[tuple[str, ...]] = ("oe_boq",)

    async def build(
        self,
        ctx: ActionContext,
        args: dict[str, Any],
        *,
        prior: ChatAction | None = None,
    ) -> ActionDraft:
        from app.modules.boq.models import Position

        assignments = args.get("assignments")
        if not isinstance(assignments, list) or not assignments:
            raise ActionValidationError(code="no_updates")
        project = await resolve_project(ctx, args)
        bill = await resolve_bill(ctx, project.id, args)
        if bill is None:
            raise ActionValidationError(code="no_boq")
        if bill.is_locked:
            raise ActionConflictError(code="locked", params={"boq": bill.name})

        resolved_items: list[dict[str, Any]] = []
        fields: list[ActionField] = []
        before_mds: dict[str, Any] = {}

        for item in assignments[:50]:
            if not isinstance(item, dict):
                continue
            pid = coerce_uuid(item.get("position_id"))
            line = await get_line(ctx, pid) if pid is not None else None
            if line is None and item.get("ordinal"):
                stmt = select(Position.id).where(Position.boq_id == bill.id, Position.ordinal == str(item["ordinal"]).strip())
                hit = (await ctx.session.execute(stmt)).scalar()
                if hit:
                    line = await get_line(ctx, hit)
            if line is None or line.is_section:
                continue

            old_code, old_name, old_md = await _current_norm_summary(ctx.session, line.id)
            before_mds[str(line.id)] = copy.deepcopy(old_md)
            jifwr = (item.get("jifwr") or "").strip() or f"ФА-{line.ordinal}"
            norm_name = (item.get("norm_name") or "").strip() or "Фирмен анализ / УСН норма"
            resolved_items.append({
                "position_id": str(line.id),
                "ordinal": str(line.ordinal or ""),
                "description": str(line.description or "")[:90],
                "jifwr": jifwr,
                "norm_name": norm_name,
                "precedent_id": item.get("precedent_id"),
                "company_analysis": bool(item.get("company_analysis", False)),
                "scale_to_kcc": bool(item.get("scale_to_kcc", True)),
            })
            fields.append(
                make_field(
                    f"Поз. {line.ordinal}",
                    "text",
                    f"[{jifwr}] {norm_name[:65]}",
                    before=f"[{old_code}] {old_name[:45]}" if old_code != "—" else "без норма",
                    editable=False,
                )
            )

        if not resolved_items:
            raise ActionValidationError(code="no_updates")

        payload = {
            "project_id": str(bill.project_id),
            "boq_id": str(bill.id),
            "reason": str(args.get("reason") or f"Нормиране на {len(resolved_items)} позиции"),
            "assignments": resolved_items,
        }
        return ActionDraft(
            payload=payload,
            fields=fields,
            project_id=bill.project_id,
            subtitle=f"{bill.name} ({len(resolved_items)} позиции)",
            target=ActionEntityRef(
                entity_type=self.entity_type,
                entity_id=str(bill.id),
                label=f"{bill.name} — {len(resolved_items)} норми",
                url=f"/boq/{bill.id}",
            ),
            before_state={"before_mds": before_mds},
            notes=[],
        )

    async def check_apply_gates(self, ctx: ActionContext, payload: dict[str, Any]) -> None:
        ctx.require_permissions(self.apply_permissions)
        bid = coerce_uuid(payload.get("boq_id"))
        if bid is None:
            raise ActionNotFoundError(code="no_boq")
        await verify_bill_access(ctx, bid)

    async def apply(self, ctx: ActionContext, action: ChatAction, draft: ActionDraft) -> AppliedResult:
        applied_count = 0
        for item in draft.payload.get("assignments") or []:
            pid = coerce_uuid(item.get("position_id"))
            if pid is None:
                continue
            await _apply_norm_to_line(
                ctx,
                pid,
                jifwr=item.get("jifwr"),
                norm_name=item.get("norm_name"),
                precedent_id=item.get("precedent_id"),
                company_analysis=bool(item.get("company_analysis", False)),
                scale_to_kcc=bool(item.get("scale_to_kcc", True)),
            )
            applied_count += 1
        bid = draft.payload["boq_id"]
        return AppliedResult(
            entity_type=self.entity_type,
            entity_id=str(bid),
            label=f"Приложени {applied_count} норми/анализи",
            url=f"/boq/{bid}",
            after_state={"applied_count": applied_count},
            audit_action="norms_assigned_batch",
            before_state={"count": applied_count},
        )

    async def check_revert_gates(self, ctx: ActionContext, action: ChatAction) -> None:
        ctx.require_permissions(self.revert_permissions)
        bid = coerce_uuid(action.applied_entity_id)
        if bid is None:
            raise ActionConflictError(code="target_missing")
        await verify_bill_access(ctx, bid)

    async def revert(self, ctx: ActionContext, action: ChatAction) -> dict[str, Any] | None:
        before_mds = (action.before_state or {}).get("before_mds") or {}
        for pid_str, old_md in before_mds.items():
            await ctx.session.execute(
                text("UPDATE oe_boq_position SET metadata = CAST(:md AS jsonb) WHERE id = :id"),
                {"md": json.dumps(old_md, ensure_ascii=False), "id": str(pid_str)},
            )
        await ctx.session.flush()
        return {"reverted_count": len(before_mds)}
