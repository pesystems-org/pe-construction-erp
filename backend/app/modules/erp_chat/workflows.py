# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""AI-Hub workflow lanes - deterministic tool sequences behind menu commands.

A menu pick arrives as ``StreamChatRequest.hub_command`` (see AIHUB_DESIGN
§6). This module maps ``mode`` to a bounded list of tool steps. The service
executes each step through ``_execute_tool_call`` - the single dispatch path
shared with model-issued calls - so RBAC, proposal storage, batch tagging
and error shaping are identical, then hands the results to the agent loop
for narration. The LLM orchestrates at the top level only: the 32-round cap
is unreachable inside a lane, and a mid-lane refusal degrades to
narration-only, never a half-run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LaneStep:
    """One tool call in a lane - ``args`` are filled before dispatch."""

    tool: str
    args: dict[str, Any]


def _boq_arg(params: dict[str, Any], ctx_boq_id: Any) -> str | None:
    """The bill a lane runs against: ``hub_command.params`` wins over the
    pinned chat context (``client_context.boq_id``)."""
    bid = params.get("boq_id") or ctx_boq_id
    return str(bid) if bid else None


def _pricing_boq_steps(
    params: dict[str, Any], ctx_boq_id: Any, tail_tool: str
) -> list[LaneStep] | None:
    """Shared prefix of both pricing lanes: enumerate, refresh, then the
    lane-specific tail (proposal cards vs evidence cards)."""
    boq_id = _boq_arg(params, ctx_boq_id)
    if not boq_id:
        return None
    # ``line_filter`` only when the caller actually names lines - an empty
    # filter is no filter (the handlers also accept boq_id alone and resolve
    # the project server-side).
    args = {"boq_id": boq_id}
    if params.get("line_filter"):
        args["line_filter"] = params["line_filter"]
    return [
        LaneStep("list_unpriced_positions", {"boq_id": boq_id}),
        LaneStep("suggest_prices", dict(args)),
        LaneStep(tail_tool, dict(args)),
    ]


def _pricing_investigate(params: dict[str, Any], ctx_boq_id: Any) -> list[LaneStep] | None:
    """Investigate-candidates lane: one position's full gate trace."""
    args: dict[str, Any] = {}
    if params.get("position_id"):
        args["position_id"] = str(params["position_id"])
    elif params.get("ordinal"):
        boq_id = _boq_arg(params, ctx_boq_id)
        if not boq_id:
            return None
        args["boq_id"] = boq_id
        args["ordinal"] = params["ordinal"]
    elif params.get("query"):
        args["query"] = str(params["query"])
        if params.get("unit"):
            args["unit"] = str(params["unit"])
    else:
        boq_id = _boq_arg(params, ctx_boq_id)
        if not boq_id:
            return None
        # No explicit target: trace the first unpriced line.
        args["boq_id"] = boq_id
        return [
            LaneStep("list_unpriced_positions", {"boq_id": boq_id, "limit": 1}),
            LaneStep("explain_price_match", args),
        ]
    return [LaneStep("explain_price_match", args)]


def _eop_load(params: dict[str, Any], _ctx_boq_id: Any) -> list[LaneStep] | None:
    """EOP dossier lane: pull → status → rules parse → project card."""
    tender_id = str(params.get("tender_id") or "").strip()
    if not tender_id:
        return None
    return [
        LaneStep("pull_eop_dossier", {"tender_id": tender_id}),
        LaneStep("eop_dossier_status", {"tender_id": tender_id}),
        LaneStep("inspect_eop_tender", {"tender_id": tender_id}),
        LaneStep("eop_project_card", {"tender_id": tender_id}),
    ]


def _audit_boq(params: dict[str, Any], ctx_boq_id: Any) -> list[LaneStep] | None:
    """Local deterministic audits first (spec §6) - language, math, norms,
    prices. The 'EOP търг ли е?' branch rides in KIMI's narration; a yes
    re-enters through ``eop.load`` as a new turn, or straight through
    ``audit.eop`` when the menu collected the tender id up front."""
    boq_id = _boq_arg(params, ctx_boq_id)
    if not boq_id:
        return None
    return [
        LaneStep("audit_boq_language", {"boq_id": boq_id}),
        LaneStep("audit_boq_math", {"boq_id": boq_id}),
        LaneStep("audit_boq_norms", {"boq_id": boq_id}),
        LaneStep("audit_boq_prices", {"boq_id": boq_id}),
    ]


def _audit_eop(params: dict[str, Any], ctx_boq_id: Any) -> list[LaneStep] | None:
    """Full tender audit - the "да" branch of 'EOP търг ли е?'.

    The eop.load chain first (pull → status → rules → project card + its
    memory write), then the bill scored against THIS tender's extracted
    rules by ``tender_readiness`` - which itself re-runs every local audit
    (coverage, units, descriptions, prices, math, norms, language) plus the
    ceilings/traps, so the four audit tools are not re-issued here - then
    the 5-file package, its commission-gate evaluation, and the submission
    ZIP. Needs both a bill and a tender id; either missing → None → the
    plain-language error, never a half-defined lane.
    """
    boq_id = _boq_arg(params, ctx_boq_id)
    if not boq_id:
        return None
    load = _eop_load(params, ctx_boq_id)
    if load is None:
        return None
    args = {"boq_id": boq_id, "tender_id": str(params["tender_id"]).strip()}
    return load + [
        LaneStep("tender_readiness", dict(args)),
        LaneStep("generate_eop_tender_package", dict(args)),
        LaneStep("evaluate_tender_package", dict(args)),
        LaneStep("export_tender_zip", dict(args)),
    ]


def _eop_eval_offers(params: dict[str, Any], _ctx_boq_id: Any) -> list[LaneStep] | None:
    """Bid-evaluation lane: dossier + submitted offers pulled, then the
    quantitative matrix/ranking/flags/correlation substrate (+ workbook)."""
    tender_id = str(params.get("tender_id") or "").strip()
    if not tender_id:
        return None
    return [
        LaneStep("pull_eop_dossier", {"tender_id": tender_id}),
        LaneStep("pull_eop_offers", {"tender_id": tender_id}),
        LaneStep("evaluate_tender_offers", {"tender_id": tender_id, "out_xlsx": True}),
    ]


_LANES = {
    "pricing.auto_apply": lambda p, b: _pricing_boq_steps(p, b, "propose_pricing_for_lines"),
    "pricing.suggest": lambda p, b: _pricing_boq_steps(p, b, "pricing_cards_for_lines"),
    "pricing.investigate": _pricing_investigate,
    "eop.load": _eop_load,
    "eop.eval_offers": _eop_eval_offers,
    "audit.boq": _audit_boq,
    "audit.eop": _audit_eop,
}


def steps_for(mode: str, params: dict[str, Any], *, ctx_boq_id: Any = None) -> list[LaneStep] | None:
    """Resolve a ``hub_command`` to its tool sequence.

    ``None`` when the mode is unknown or a required input is missing - the
    caller answers that with a plain-language error event, not a crash.
    """
    lane = _LANES.get(mode)
    if lane is None:
        return None
    try:
        return lane(dict(params or {}), ctx_boq_id)
    except Exception:
        return None


def known_mode(mode: str) -> bool:
    return mode in _LANES
