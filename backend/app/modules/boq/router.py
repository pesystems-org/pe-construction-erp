# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""BOQ API routes.

Endpoints:
    POST   /boqs/                              - Create a new BOQ
    GET    /boqs/?project_id=xxx               - List BOQs for a project
    POST   /boqs/by-projects/                  - List BOQs for several projects in one call
    GET    /boqs/templates                     - List available BOQ templates
    POST   /boqs/from-template                 - Create a BOQ from a template
    GET    /boqs/{boq_id}                      - Get BOQ with all positions
    PATCH  /boqs/{boq_id}                      - Update BOQ metadata
    DELETE /boqs/{boq_id}                      - Delete BOQ and all positions
    GET    /boqs/{boq_id}/structured           - Full BOQ with sections + markups
    GET    /boqs/{boq_id}/activity             - Activity log for a BOQ
    POST   /boqs/{boq_id}/positions            - Add a position to a BOQ
    POST   /boqs/{boq_id}/positions/bulk      - Bulk insert multiple positions
    PATCH  /boqs/{boq_id}/positions/bulk-update - v3.12 Stream A: bulk field/factor/find-replace update
    POST   /boqs/{boq_id}/positions/{position_id}/restore-field - v3.12 Stream A: restore one field from a log entry
    PATCH  /positions/{position_id}            - Update a position
    PATCH  /positions/{position_id}/resources/{resource_idx}/variant/
                                               - Re-pick variant on a resource row
    DELETE /positions/{position_id}            - Delete a position
    POST   /boqs/{boq_id}/positions/reorder   - Reorder positions via drag-and-drop
    POST   /boqs/{boq_id}/sections             - Create a section header
    POST   /boqs/{boq_id}/markups              - Add a markup line
    PATCH  /boqs/{boq_id}/markups/{markup_id}  - Update a markup
    DELETE /boqs/{boq_id}/markups/{markup_id}  - Delete a markup
    POST   /boqs/{boq_id}/markups/apply-defaults - Apply regional default markups
    POST   /boqs/{boq_id}/duplicate            - Duplicate a BOQ with all data
    POST   /boqs/{boq_id}/scenarios/           - Create a what-if scenario from a baseline BOQ
    POST   /positions/{position_id}/duplicate  - Duplicate a single position
    POST   /boqs/{boq_id}/lock                 - Lock BOQ (prevent edits)
    POST   /boqs/{boq_id}/unlock               - Unlock BOQ (admin/manager only)
    POST   /boqs/{boq_id}/recalculate-rates    - Recalculate unit_rates from resources
    POST   /boqs/{boq_id}/validate             - Validate a BOQ against rule sets
    GET    /boqs/{boq_id}/export/csv           - Export BOQ as CSV
    GET    /boqs/{boq_id}/export/excel         - Export BOQ as Excel (xlsx)
    GET    /boqs/{boq_id}/export/pdf           - Export BOQ as PDF report
    GET    /boqs/{boq_id}/export/gaeb          - Export BOQ as GAEB XML 3.3 (X83)
    POST   /boqs/{boq_id}/import/excel         - Import positions from Excel/CSV
    POST   /boqs/{boq_id}/import/smart         - Smart import: any file via AI (incl. CAD/BIM)
    POST   /import/preview                     - Preview a BOQ file without importing
    GET    /boqs/{boq_id}/resource-summary    - Aggregated resource summary across positions
    GET    /boqs/{boq_id}/cost-breakdown     - Cost breakdown by resource category
    GET    /boqs/{boq_id}/sensitivity       - Sensitivity analysis (tornado chart)
    GET    /boqs/{boq_id}/cost-risk        - Monte Carlo cost risk simulation
    GET    /positions/{id}/quantity-links     - List model→position quantity links
    POST   /positions/{id}/quantity-links     - Bind a position quantity to BIM elements
    DELETE /positions/{id}/quantity-links/{lid} - Delete a quantity link
    POST   /boqs/{id}/quantity-links/refresh  - Re-pull bound quantities (review only)
    POST   /boqs/{id}/quantity-links/apply    - Apply re-pulled quantities (confirm)
    GET    /boqs/{id}/compare/{other_id}      - Line-level compare of two BOQs
    GET    /projects/{project_id}/activity     - Activity log for a project
    POST   /boqs/classify                    - AI: suggest classification codes
    POST   /boqs/suggest-rate                - AI: suggest market rate
    POST   /boqs/{boq_id}/check-anomalies   - AI: detect pricing anomalies
"""

import asyncio
import contextvars
import copy
import csv
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import uuid
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from app.modules.boq.copilot_service import BOQCopilotService
    from app.modules.boq.importers import ImportedBOQ
    from app.modules.boq.models import BOQ, BOQSnapshot

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.content_disposition import attachment_disposition
from app.core.csv_safety import neutralise_formula
from app.core.file_signature import detect as detect_signature
from app.core.i18n import get_locale
from app.core.idempotency import (
    idempotency_begin,
    idempotency_lookup,
    idempotency_release,
    idempotency_store,
)
from app.core.upload_guards import reject_if_xlsx_bomb
from app.core.validation.messages import translate
from app.dependencies import (
    RequirePlatformAdmin,
    CurrentUserId,
    CurrentUserPayload,
    RequirePermission,
    SessionDep,
    verify_project_access,
)
from app.modules.boq import cost_risk_engine as cre
from app.modules.boq.copilot_schemas import (
    CopilotApplyRequest,
    CopilotApplyResponse,
    CopilotChatRequest,
    CopilotChatResponse,
    CopilotMessageOut,
    CopilotPendingGroup,
    CopilotReviewRequest,
    CopilotReviewResponse,
)
from app.modules.boq.exchange_formats import ExchangeCatalogue, build_catalogue
from app.modules.boq.importers.excel import (
    _parse_csv,
    _parse_rows_from_csv,
    _parse_rows_from_excel,
    _rows_to_positions,
    partition_summary_rows,
    summary_row_warning,
)
from app.modules.boq.markup_templates import DEFAULT_MARKUP_TEMPLATES
from app.modules.boq.resource_review_router import resource_review_router
from app.modules.boq.roundtrip import (
    ID_COLUMN_HEADER,
    RoundTripRow,
    diff_import_rows,
    normalise_id,
)
from app.modules.boq.schemas import (
    ActivityLogList,
    AIChatRequest,
    AIChatResponse,
    AnomalyCheckResponse,
    AnomalyResponse,
    BOQCompareResponse,
    BOQCreate,
    BOQFromTemplateRequest,
    BOQListByProjectsRequest,
    BOQListItem,
    BOQResponse,
    BOQStatisticsResponse,
    BOQUpdate,
    BOQWithPositions,
    BOQWithSections,
    BulkPositionUpdate,
    BulkUpdateResult,
    CheckScopeRequest,
    CheckScopeResponse,
    ClassificationSuggestion,
    ClassifiedElement,
    ClassifyElementsRequest,
    ClassifyElementsResponse,
    ClassifyRequest,
    ClassifyResponse,
    CO2AssignRequest,
    CO2EnrichResponse,
    CO2MaterialBreakdown,
    CostBreakdownResponse,
    CostItemSearchRequest,
    CostItemSearchResponse,
    CostItemSearchResult,
    CostRiskCdfPoint,
    CostRiskDriver,
    CostRiskHistogramBin,
    CostRiskPercentiles,
    CostRiskResponse,
    CostRollupItem,
    EnhanceDescriptionRequest,
    EnhanceDescriptionResponse,
    EscalateRateRequest,
    EscalateRateResponse,
    EscalationFactors,
    EstimateClassificationResponse,
    LineItemResponse,
    MarkupCreate,
    MarkupListResponse,
    MarkupResponse,
    MarkupUpdate,
    NormAnalysisApplyRequest,
    NormRecipeApplyRequest,
    NormAutoApplyRequest,
    NormAutoJobResolveRequest,
    NormCreateRequest,
    NormDraftEditRequest,
    NormParamsUpdate,
    NormResourceUpdate,
    NormUpdateRequest,
    PositionCO2Detail,
    PositionCreate,
    PositionLinksResponse,
    PositionResponse,
    PositionUpdate,
    PrerequisiteItem,
    PricingAnomaly,
    PropagateCostItemRateRequest,
    PropagateCostItemRateResult,
    PropagationCandidatesResponse,
    QuantityLinkApplyRequest,
    QuantityLinkApplyResponse,
    QuantityLinkCreate,
    QuantityLinkRefreshResponse,
    QuantityLinkResponse,
    RateMatch,
    ResourceCodeLookupResponse,
    ResourcePositionRef,
    ResourceSummaryItem,
    ResourceSummaryResponse,
    ResourceTypeSummary,
    RestoreFieldRequest,
    RestoreFieldResponse,
    ScenarioCreate,
    ScopeMissingItem,
    SectionCreate,
    SensitivityItem,
    SensitivityResponse,
    SnapshotCompareRequest,
    SnapshotCompareResponse,
    SnapshotCreate,
    SnapshotDetail,
    SnapshotPositionDiff,
    SnapshotResponse,
    SuggestPrerequisitesRequest,
    SuggestPrerequisitesResponse,
    SuggestRateRequest,
    SuggestRateResponse,
    SustainabilityResponse,
    TemplateInfo,
)
from app.modules.boq.service import (
    MAX_NESTING_DEPTH,
    SECTION_UNITS,
    BOQService,
    build_position_response,
    exportable_positions,
    resource_fx_factor,
)
from app.modules.boq.units import is_lump_sum_unit, to_gaeb_unit_code
from app.modules.cost_match.source_labels import extract_tender_id
from app.modules.costs.repository import CostItemRepository
from app.modules.norm_expansion.machinery import machinery_demand
from app.modules.measurement.presets import PRESETS as MEASUREMENT_PRESETS
from app.modules.price_breakdown.presets import PRESETS as PRICE_BREAKDOWN_PRESETS

router = APIRouter(tags=["boq"])

# The module loader mounts exactly one router per module, this one. Sub-routers
# that live in their own files answer nowhere until they are included here.
router.include_router(resource_review_router)
_log = logging.getLogger(__name__)


def _get_service(session: SessionDep) -> BOQService:
    return BOQService(session)


_BOQ_OWNER_TTL_CACHE: dict[tuple[str, str, str], float] = {}


async def _verify_boq_owner(
    session: SessionDep,
    boq_id: uuid.UUID,
    user_id: str,
    payload: dict | None = None,
) -> None:
    """Load a BOQ, then its project, and verify the user has access.

    Loads BOQ -> Project before any admin check so account scoping on
    ``Project`` (and the explicit ``tenant_id`` match below) applies to
    account admins as well; only platform admins bypass tenant scoping.
    Falls back to the bound ``RequestScope`` when a caller payload omits
    ``tenant_id`` / ``is_platform_admin`` (e.g. ``erp_chat``). Fails closed
    when ``Project.tenant_id`` is non-NULL and the caller has no matching
    tenant claim or platform-admin flag.
    Grants access to same-tenant admins, the project owner, and to any
    user who is a team member of the project (added via add_project_member).
    Raises 404 (not 403) on denial to keep 'missing' and 'denied'
    indistinguishable, matching verify_project_access.
    """
    from app.modules.accounts.scope import current_account_id, is_platform_admin_request

    is_admin = bool(payload and payload.get("role") == "admin")
    has_pa_claim = bool(payload and "is_platform_admin" in payload)
    has_tid_claim = bool(payload and "tenant_id" in payload)
    is_platform_admin = bool(payload["is_platform_admin"]) if has_pa_claim else is_platform_admin_request()
    caller_tid = payload["tenant_id"] if has_tid_claim else current_account_id()
    import time as _time
    cache_k = (str(boq_id), str(user_id), str(caller_tid or ""))
    now_m = _time.monotonic()
    if not is_admin and now_m - _BOQ_OWNER_TTL_CACHE.get(cache_k, -999.0) < 15.0:
        return
    from sqlalchemy import select

    from app.modules.boq.models import BOQ
    from app.modules.projects.models import Project

    # Two scalar reads. Loading the BOQ object loaded every position and
    # markup of the bill (both collections are ``selectin``) to read one
    # column, and this guard stands in front of nearly every BOQ endpoint,
    # the single-position price edit included.
    boq_row = (await session.execute(select(BOQ.project_id).where(BOQ.id == boq_id))).first()
    if boq_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BOQ not found")
    project_id = boq_row[0]
    proj_tenant_col = getattr(Project, "tenant_id", None)
    if proj_tenant_col is not None:
        owner_row = (
            await session.execute(select(Project.owner_id, proj_tenant_col).where(Project.id == project_id))
        ).first()
    else:
        owner_row = (await session.execute(select(Project.owner_id).where(Project.id == project_id))).first()
    if owner_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BOQ not found")
    if proj_tenant_col is not None and not is_platform_admin:
        proj_tenant_id = owner_row[1]
        if proj_tenant_id is not None:
            if caller_tid is None or str(proj_tenant_id).lower() != str(caller_tid).lower():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BOQ not found")
        elif caller_tid is not None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BOQ not found")
    if is_admin and (is_platform_admin or caller_tid is not None or proj_tenant_col is None):
        return
    if str(owner_row[0]) == user_id:
        _BOQ_OWNER_TTL_CACHE[cache_k] = now_m
        return
    from app.modules.teams.access import is_project_member

    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        uid = None
    if uid is not None and await is_project_member(session, project_id, uid):
        return
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="BOQ not found",
    )


async def _verify_project_owner_for_boq(
    session: SessionDep,
    project_id: uuid.UUID,
    user_id: str,
    payload: dict | None = None,
) -> None:
    """Verify the current user has access to the given project.

    Grants access to: admins, the project owner, and team members.
    Treats archived (soft-deleted) projects as 404 - no operations on
    archived projects are permitted via this gateway.
    """
    from app.modules.accounts.scope import current_account_id, is_platform_admin_request
    from app.modules.projects.repository import ProjectRepository

    is_admin = bool(payload and payload.get("role") == "admin")
    has_pa_claim = bool(payload and "is_platform_admin" in payload)
    has_tid_claim = bool(payload and "tenant_id" in payload)
    is_platform_admin = (payload["is_platform_admin"] is True) if has_pa_claim else is_platform_admin_request()
    caller_tid = payload["tenant_id"] if has_tid_claim else current_account_id()

    project_repo = ProjectRepository(session)
    project = await project_repo.get_by_id(project_id)
    if project is None or project.status == "archived":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.project_not_found", locale=get_locale())
        )
    if not is_platform_admin:
        proj_tenant_id = getattr(project, "tenant_id", None)
        if proj_tenant_id is not None:
            if caller_tid is None or str(proj_tenant_id).lower() != str(caller_tid).lower():
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=translate("errors.project_not_found", locale=get_locale()),
                )
        elif caller_tid is not None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=translate("errors.project_not_found", locale=get_locale()),
            )
    if is_admin and (is_platform_admin or caller_tid is not None):
        return
    if str(project.owner_id) == user_id:
        return
    from app.modules.teams.access import is_project_member

    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        uid = None
    if uid is not None and await is_project_member(session, project_id, uid):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You do not have access to this project",
    )


async def _readable_projects_for_boq(
    session: SessionDep,
    project_ids: list[uuid.UUID],
    user_id: str,
    payload: dict | None = None,
) -> list[uuid.UUID]:
    """The projects among ``project_ids`` whose bills the caller may read.

    The rule is :func:`_verify_project_owner_for_boq`, project by project: an
    archived project is not readable (for an admin too), and neither is one
    the caller neither owns nor is a team member of. Those are left out of the
    answer rather than refusing it. The bill register asks for exactly the
    projects its project list showed, so such a project is one archived or
    unshared since the page loaded; refusing the whole register for it left
    the reader with no estimates at all. The client compares what it asked for
    with what came back and says which projects are missing, so a total across
    the rest is never shown as complete.

    An id that names no project at all is different. The page cannot have been
    shown it, so it is a client error, and it still refuses the whole request.

    It costs one statement for the projects and, only when the caller is not an
    admin and does not own every live project asked about, one more for the
    team memberships, however many projects there are.

    Returns:
        The readable ids, in request order.

    Raises:
        HTTPException: 404 when any id names no project. The detail carries
            ``error``, an English ``message`` naming the ids, and the ids
            themselves: ``project_ids`` and ``not_found`` (both every unknown
            id, in request order) and ``forbidden`` (always empty, kept so the
            body keeps its shape).
    """
    if not project_ids:
        return []
    from sqlalchemy import select

    from app.modules.accounts.scope import current_account_id, current_scope
    from app.modules.projects.models import Project

    is_admin = isinstance(payload, dict) and payload.get("role") == "admin"
    has_pa_claim = isinstance(payload, dict) and "is_platform_admin" in payload
    has_tid_claim = isinstance(payload, dict) and "tenant_id" in payload
    if has_pa_claim:
        is_platform_admin = payload["is_platform_admin"] is True
    else:
        scope = current_scope()
        is_platform_admin = scope is not None and scope.is_platform_admin is True
    caller_tid = payload["tenant_id"] if has_tid_claim else current_account_id()

    stmt = select(Project.id, Project.owner_id, Project.status, Project.tenant_id).where(Project.id.in_(project_ids))
    caller_tid_uuid: uuid.UUID | None = None
    if not is_platform_admin:
        if caller_tid is None:
            rows: list[Any] = []
        else:
            try:
                caller_tid_uuid = caller_tid if isinstance(caller_tid, uuid.UUID) else uuid.UUID(str(caller_tid))
            except (ValueError, TypeError):
                rows = []
            else:
                stmt = stmt.where(Project.tenant_id == caller_tid_uuid)
                rows = list((await session.execute(stmt)).all())
    else:
        rows = list((await session.execute(stmt)).all())
    if not is_platform_admin and rows:
        rows = [
            row
            for row in rows
            if row[3] is not None and caller_tid_uuid is not None and str(row[3]).lower() == str(caller_tid_uuid).lower()
        ]
    known = {row[0] for row in rows}
    not_found = [pid for pid in project_ids if pid not in known]
    if not_found:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": "projects_not_found",
                "message": (
                    f"{translate('errors.project_not_found', locale=get_locale())}: "
                    f"{', '.join(str(p) for p in not_found)}."
                ),
                "project_ids": [str(p) for p in not_found],
                "not_found": [str(p) for p in not_found],
                "forbidden": [],
            },
        )
    owner_by_project = {row[0]: row[1] for row in rows if row[2] != "archived"}

    forbidden: list[uuid.UUID] = []
    can_bypass_owner = is_admin and (is_platform_admin or caller_tid_uuid is not None)
    foreign = [pid for pid in project_ids if pid in owner_by_project and str(owner_by_project[pid]) != str(user_id)]
    if foreign and not can_bypass_owner:
        try:
            uid: uuid.UUID | None = uuid.UUID(str(user_id))
        except (ValueError, TypeError):
            uid = None
        member_of: set[uuid.UUID] = set()
        if uid is not None:
            from app.modules.teams.access import member_project_ids_subquery

            # Fails closed like ``is_project_member``: a membership lookup that
            # cannot run answers "not a member", never "a member".
            try:
                member_of = set(
                    (
                        await session.execute(
                            select(Project.id).where(
                                Project.id.in_(foreign),
                                Project.id.in_(member_project_ids_subquery(uid)),
                            ),
                        )
                    ).scalars()
                )
            except Exception:  # noqa: BLE001
                _log.debug("Team membership lookup failed for the bill register", exc_info=True)
        forbidden = [pid for pid in foreign if pid not in member_of]

    unreadable = set(forbidden)
    return [pid for pid in project_ids if pid in owner_by_project and pid not in unreadable]


async def _log_activity(
    service: BOQService,
    *,
    user_id: uuid.UUID,
    action: str,
    target_type: str,
    description: str,
    project_id: uuid.UUID | None = None,
    boq_id: uuid.UUID | None = None,
    target_id: uuid.UUID | None = None,
    changes: dict | None = None,
) -> None:
    """Fire-and-forget activity logging - never fails the request."""
    try:
        # Resolve project_id from boq if not provided
        if project_id is None and boq_id is not None:
            try:
                boq = await service.get_boq(boq_id)
                project_id = boq.project_id
            except Exception:
                _log.debug("Activity log: failed to resolve project_id from boq_id", exc_info=True)
        await service.log_activity(
            user_id=user_id,
            action=action,
            target_type=target_type,
            description=description,
            project_id=project_id,
            boq_id=boq_id,
            target_id=target_id,
            changes=changes,
        )
    except Exception:
        _log.debug("Activity log write failed (non-critical)", exc_info=True)


def _position_to_response(position: object) -> PositionResponse:
    """Build a PositionResponse from a Position ORM object.

    Issue #457. This was a second builder that constructed the response itself,
    and it and the service's builder had drifted apart in both directions: this
    one alone set ``cost_item_id`` and ``version``, the service's alone set
    ``risk_dispersion``, ``price_basis``, ``norm_id`` and ``norm_work_key``. So
    ``GET /boqs/{boq_id}`` and ``GET /positions/{position_id}`` gave different
    answers about the same row, and the norm provenance shipped answering null
    on every endpoint a client would ask it from. It now delegates, and there is
    one builder again: the union of what the two of them used to set.

    Kept as a function rather than replaced at its thirteen call sites because
    the router's name for it reads at those sites and because the router, not
    the service, is where a response is a response.

    Args:
        position: The position to render, typed loosely because several call
            sites pass rows built by importers rather than by the ORM.

    Returns:
        The position as the API returns it.
    """
    return build_position_response(position)  # type: ignore[arg-type]


async def _position_to_response_with_links(
    service: BOQService,
    position: object,
) -> PositionResponse:
    """Issue #127: like ``_position_to_response`` but, for a master,
    populate ``linked_instance_count`` via a single project-wide query.

    Used only by the single-position endpoints (GET / PATCH / add /
    unlink) - the grid/list endpoints stay on the cheap sync builder so
    they don't pay a per-row link query.
    """
    resp = _position_to_response(position)
    if getattr(position, "link_role", None) == "master":
        try:
            links = await service.list_links(position.id)  # type: ignore[attr-defined]
            resp.linked_instance_count = links.instance_count
        except Exception:  # noqa: BLE001 - count is advisory, never break
            _log.debug("linked_instance_count enrichment failed", exc_info=True)
    # Issue #127: merge the transient propagation/unlink outcome (set by
    # the service on a NON-mapped attribute so it never hits the DB).
    info = getattr(position, "_link_propagation_info", None)
    if isinstance(info, dict):
        merged = dict(resp.metadata) if isinstance(resp.metadata, dict) else {}
        merged["link_propagation"] = info
        resp.metadata = merged
    # Issue #157 (skolodi): missing-FX warnings - stashed by
    # ``update_position`` when a resource is priced in a currency the
    # project has no rate for. Surfaced as ``metadata.fx_warnings: list[str]``
    # so the UI can render a yellow badge + "Add USD" CTA.
    fx_warnings = getattr(position, "_fx_warnings", None)
    if isinstance(fx_warnings, list) and fx_warnings:
        merged = dict(resp.metadata) if isinstance(resp.metadata, dict) else {}
        merged["fx_warnings"] = list(fx_warnings)
        resp.metadata = merged
    return resp


def _markup_to_response(markup: object) -> MarkupResponse:
    """Build a MarkupResponse from a BOQMarkup ORM object."""
    from decimal import Decimal as _Decimal
    from decimal import InvalidOperation as _InvOp

    raw_amount = getattr(markup, "fixed_amount", "0")
    try:
        fixed_amount = _Decimal(str(raw_amount or "0"))
        if not fixed_amount.is_finite():
            fixed_amount = _Decimal("0")
    except (_InvOp, ValueError):
        fixed_amount = _Decimal("0")

    return MarkupResponse(
        id=markup.id,  # type: ignore[attr-defined]
        boq_id=markup.boq_id,  # type: ignore[attr-defined]
        name=markup.name,  # type: ignore[attr-defined]
        markup_type=markup.markup_type,  # type: ignore[attr-defined]
        category=markup.category,  # type: ignore[attr-defined]
        percentage=float(markup.percentage),  # type: ignore[attr-defined]
        fixed_amount=fixed_amount,  # v3 §10 - Decimal
        apply_to=markup.apply_to,  # type: ignore[attr-defined]
        sort_order=markup.sort_order,  # type: ignore[attr-defined]
        is_active=markup.is_active,  # type: ignore[attr-defined]
        scope_position_id=getattr(markup, "scope_position_id", None),
        overrides_id=getattr(markup, "overrides_id", None),
        metadata_=markup.metadata_,  # type: ignore[attr-defined]
        created_at=markup.created_at,  # type: ignore[attr-defined]
        updated_at=markup.updated_at,  # type: ignore[attr-defined]
    )


# ── BOQ CRUD ──────────────────────────────────────────────────────────────────


@router.post(
    "/boqs/",
    response_model=BOQResponse,
    status_code=201,
    summary="Create BOQ",
    description="Create a new Bill of Quantities for a project. Verifies project ownership.",
    dependencies=[Depends(RequirePermission("boq.create"))],
)
async def create_boq(
    data: BOQCreate,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Create a new Bill of Quantities."""
    await _verify_project_owner_for_boq(session, data.project_id, _user_id, payload)
    boq = await service.create_boq(data)
    await _log_activity(
        service,
        user_id=_user_id,
        action="boq_created",
        target_type="boq",
        description=f"Created BOQ '{boq.name}'",
        project_id=data.project_id,
        boq_id=boq.id,
        target_id=boq.id,
    )
    return BOQResponse.model_validate(boq)


@router.get(
    "/boqs/",
    response_model=list[BOQListItem],
    summary="List BOQs",
    description="List all BOQs for a project with computed grand totals and position counts.",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_boqs(
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    project_id: uuid.UUID = Query(..., description="Filter BOQs by project"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    service: BOQService = Depends(_get_service),
) -> list[BOQListItem]:
    """List all BOQs for a given project with computed grand totals."""
    await _verify_project_owner_for_boq(session, project_id, _user_id, payload)
    boqs, _ = await service.list_boqs_for_project(project_id, offset=offset, limit=limit)
    return await _boq_list_items(service, boqs)


@router.post(
    "/boqs/by-projects/",
    response_model=dict[str, list[BOQListItem]],
    summary="List BOQs of several projects",
    description=(
        "The bill register of every project in the body, in one call, keyed by project id. Each "
        "project's list is exactly what GET /boqs/?project_id= returns for it with the same offset "
        "and limit, which apply per project. Every readable project appears as a key, with an empty "
        "list when it has no bills. A project that is archived, or that the caller may not read, is "
        "left out of the answer, so the client can tell it apart from a project with no bills by the "
        "missing key. If any id names no project at all the request answers 404, the detail names "
        "every such id, and nothing is answered for the others."
    ),
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_boqs_by_projects(
    body: BOQListByProjectsRequest,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    service: BOQService = Depends(_get_service),
) -> dict[str, list[BOQListItem]]:
    """List the BOQs of many projects at once, for the bill register page.

    The page used to ask ``GET /boqs/?project_id=`` once per project. A browser
    runs six requests to a host at a time over HTTP/1.1, and the desktop app
    has nothing better, so on a workspace with forty projects most of the wait
    was queueing rather than work. This answers the same question in one
    request, with a statement count that does not grow with the number of
    projects (the money rollup takes one pass per hundred bills, as one
    project's largest page already did).
    """
    project_ids = await _readable_projects_for_boq(session, list(dict.fromkeys(body.project_ids)), _user_id, payload)
    if not project_ids:
        return {}
    by_project = await service.list_boqs_for_projects(project_ids, offset=offset, limit=limit)
    items = await _boq_list_items(service, [boq for pid in project_ids for boq in by_project.get(pid, [])])
    register: dict[str, list[BOQListItem]] = {str(pid): [] for pid in project_ids}
    for item in items:
        register[str(item.project_id)].append(item)
    return register


#: Most BOQs one pass of the list rollup reads the positions of. It is the most
#: a single project's page can hold (``limit`` is capped at 100), so the one
#: project listing is always one pass, exactly as before, and the many project
#: listing never holds more positions in memory at once than one project's
#: largest page already did.
_LIST_ROLLUP_CHUNK = 100


async def _boq_list_items(service: BOQService, boqs: "Sequence[BOQ]") -> list[BOQListItem]:
    """Build the list rows of a page of BOQs, with their money and line counts.

    Shared by the one project and the many projects listing, so the two cannot
    report different figures for the same bill.
    """
    boq_ids = [b.id for b in boqs]
    breakdown: dict[uuid.UUID, dict[str, Any]] = {}
    pos_counts: dict[uuid.UUID, int] = {}
    for start in range(0, len(boq_ids), _LIST_ROLLUP_CHUNK):
        chunk = boq_ids[start : start + _LIST_ROLLUP_CHUNK]
        # ``compute_boq_totals`` returns the full breakdown so list and detail
        # endpoints stay in lockstep (BUG-008) AND converts every foreign-currency
        # position into the project base before summing (Issue #111 sibling), so a
        # mixed-currency BOQ no longer reports a blended, meaningless grand total.
        breakdown.update(await service.compute_boq_totals(chunk))
        # Position counts per BOQ. The service owns the definition of a section
        # header; this endpoint used to open-code it as ``unit != ""`` and so
        # counted the headers of every imported bill, which spell it "section",
        # as priced lines.
        pos_counts.update(await service.count_line_items(chunk))

    results: list[BOQListItem] = []
    for b in boqs:
        money = breakdown.get(b.id, {"direct_cost": 0.0, "markups_total": 0.0, "grand_total": 0.0})
        item = BOQListItem(
            id=b.id,
            project_id=b.project_id,
            name=b.name,
            description=b.description,
            status=b.status,
            metadata=b.metadata_,
            created_at=b.created_at,
            updated_at=b.updated_at,
            direct_cost_total=money["direct_cost"],
            markups_total=money["markups_total"],
            grand_total=money["grand_total"],
            position_count=pos_counts.get(b.id, 0),
        )
        results.append(item)
    return results


# ── Exchange formats ─────────────────────────────────────────────────────────


@router.get(
    "/boqs/exchange-formats/",
    response_model=ExchangeCatalogue,
    summary="List the BOQ exchange formats by market, with what we can do with each",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_exchange_formats(
    country: str | None = Query(
        None,
        description=(
            "ISO 3166-1 alpha-2 code of the market the caller is working in. "
            "Decides default_format_id and nothing else: the format list is "
            "the same for everybody, because a surveyor in one country is "
            "regularly sent a file from another."
        ),
        max_length=8,
    ),
) -> ExchangeCatalogue:
    """The catalogue of market documents this product can read or write.

    Every row says which countries it belongs to, so a client can fly the
    right flags, and how well we handle it in each direction. Those two
    verdicts are computed from the importer and exporter registries on
    each call rather than stored, so a row cannot outlive the code that
    justified it.

    ``country`` is optional. Supplying it does not filter anything, it
    only picks the row the caller should start on, which is that market's
    own document where we can read one and their document anyway where we
    cannot yet, so the answer is never silently a different market's.
    """
    return build_catalogue(country)


# ── Templates ────────────────────────────────────────────────────────────────


@router.get(
    "/boqs/templates/",
    response_model=list[TemplateInfo],
    summary="List BOQ templates",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_templates(
    service: BOQService = Depends(_get_service),
) -> list[TemplateInfo]:
    """List all available BOQ templates.

    Returns summary information for each built-in template: name, description,
    icon, section count, and total position count.

    Templates cover common building types:
    - **residential** - Multi-family apartments, 3-5 floors
    - **office** - Commercial office, 4-8 floors
    - **warehouse** - Logistics warehouse, single-story
    - **school** - Primary/secondary school, 2-3 floors
    - **hospital** - General hospital or clinic
    - **hotel** - 3-5 star hotel with conference
    - **retail** - Shopping mall, 1-3 floors
    - **infrastructure** - Bridge / overpass
    """
    return service.list_templates()


@router.post(
    "/boqs/from-template/",
    response_model=BOQResponse,
    status_code=201,
    summary="Create BOQ from template",
    dependencies=[Depends(RequirePermission("boq.create"))],
)
async def create_boq_from_template(
    data: BOQFromTemplateRequest,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Create a complete BOQ from a built-in template.

    Provide the template ID, gross floor area (m2), and optionally a custom
    name.  The endpoint creates:
    - A new BOQ
    - Section headers for each trade group
    - All positions with quantities derived from ``area_m2 * qty_factor``

    Use ``GET /boqs/templates`` to discover available template IDs.
    """
    # IDOR guard: the global boq.create role is not project-scoped, so verify the
    # caller may access the target project before seeding a BOQ into it. Without
    # this any role holder could create BOQs in a project/tenant they cannot
    # access (and a bogus project_id would surface as a raw FK 500 instead of 404).
    await _verify_project_owner_for_boq(session, data.project_id, _user_id, payload)
    boq = await service.create_boq_from_template(data)
    return BOQResponse.model_validate(boq)


# ── AI-powered Classification ─────────────────────────────────────────────
# NOTE: These POST routes with literal paths (/boqs/classify, /boqs/suggest-rate)
# MUST be defined BEFORE GET /boqs/{boq_id}, otherwise FastAPI matches "classify"
# and "suggest-rate" as {boq_id} path parameters and returns 405 Method Not Allowed.


@router.post(
    "/boqs/classify/",
    response_model=ClassifyResponse,
    summary="AI: Suggest classification codes",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def classify_position(
    data: ClassifyRequest,
    service: BOQService = Depends(_get_service),
) -> ClassifyResponse:
    """Suggest classification codes for a BOQ position description.

    Uses vector similarity search against the cost database to find items
    with similar descriptions, then aggregates their classification codes
    ranked by frequency weighted by similarity score.

    Returns 3-5 suggestions ordered by confidence (highest first).
    Gracefully returns an empty list if the vector database is unavailable.

    Args:
        data: ClassifyRequest with description, unit, and project_standard.

    Returns:
        ClassifyResponse with a list of ClassificationSuggestion.
    """
    try:
        raw_suggestions = await service.classify_position(
            description=data.description,
            unit=data.unit,
            project_standard=data.project_standard,
        )
    except HTTPException:
        raise
    except Exception as exc:
        _log.exception("classify_position failed")
        # Return a structured error so the frontend can show a clear message
        # instead of an empty suggestion list that looks like "no matches".
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Classification service unavailable: {exc}",
        )

    suggestions = [
        ClassificationSuggestion(
            standard=s["standard"],
            code=s["code"],
            label=s["label"],
            confidence=s["confidence"],
        )
        for s in raw_suggestions
    ]

    return ClassifyResponse(suggestions=suggestions)


# ── Deterministic CAD Element Classification ──────────────────────────────


@router.post(
    "/boqs/classify-elements/",
    response_model=ClassifyElementsResponse,
    summary="Map CAD elements to classification codes",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def classify_elements(
    data: ClassifyElementsRequest,
) -> ClassifyElementsResponse:
    """Map CAD/BIM element categories to classification codes.

    Uses deterministic lookup tables to map Revit/IFC category names
    (e.g. ``"Walls"``, ``"Doors"``) to classification codes in the
    requested standard (DIN 276, NRM, or MasterFormat).

    This is a fast, offline operation - no AI or database access required.
    Useful for initial classification of CAD-extracted elements before
    importing them into a BOQ.

    Args:
        data: ClassifyElementsRequest with elements list and standard.

    Returns:
        ClassifyElementsResponse with classified elements and counts.
    """
    from app.modules.cad.classification_mapper import map_category_to_standard

    classified: list[ClassifiedElement] = []
    mapped_count = 0

    for elem in data.elements:
        code = map_category_to_standard(elem.category, data.standard)
        # Merge existing classification with the new mapping
        merged_classification = dict(elem.classification)
        was_mapped = False
        if code:
            merged_classification[data.standard] = code
            was_mapped = True
            mapped_count += 1

        classified.append(
            ClassifiedElement(
                id=elem.id,
                category=elem.category,
                classification=merged_classification,
                mapped=was_mapped,
            )
        )

    total = len(data.elements)
    return ClassifyElementsResponse(
        elements=classified,
        standard=data.standard,
        total=total,
        mapped_count=mapped_count,
        unmapped_count=total - mapped_count,
    )


# ── AI Cost Finder (vector search) ────────────────────────────────────────


@router.post(
    "/boqs/search-cost-items/",
    response_model=CostItemSearchResponse,
    summary="AI: Search cost items",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def search_cost_items(
    data: CostItemSearchRequest,
    service: BOQService = Depends(_get_service),
) -> CostItemSearchResponse:
    """Search cost items using AI vector similarity.

    Performs semantic search against the cost database using text embeddings.
    Returns ranked results with similarity scores, enriched with full item
    details (components, classification) from the SQL database.

    Filters: unit (exact match), region, min_score threshold.
    Gracefully returns empty results if vector DB is unavailable.
    """
    try:
        result = await service.search_cost_items(
            query=data.query,
            unit=data.unit,
            region=data.region,
            limit=data.limit,
            min_score=data.min_score,
        )
    except Exception:
        _log.exception("search_cost_items failed")
        result = {
            "results": [],
            "total_found": 0,
            "query_embedding_ms": 0,
            "search_ms": 0,
        }

    items = [
        CostItemSearchResult(
            id=r["id"],
            code=r["code"],
            description=r["description"],
            unit=r["unit"],
            rate=r["rate"],
            region=r["region"],
            score=r["score"],
            classification=r.get("classification", {}),
            components=r.get("components", []),
            currency=r.get("currency", ""),
        )
        for r in result.get("results", [])
    ]

    return CostItemSearchResponse(
        results=items,
        total_found=result.get("total_found", 0),
        query_embedding_ms=result.get("query_embedding_ms", 0),
        search_ms=result.get("search_ms", 0),
    )


# ── AI-powered Rate Suggestion ─────────────────────────────────────────────


@router.post(
    "/boqs/suggest-rate/",
    response_model=SuggestRateResponse,
    summary="AI: Suggest market rate",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def suggest_rate(
    data: SuggestRateRequest,
    service: BOQService = Depends(_get_service),
) -> SuggestRateResponse:
    """Suggest a market rate for a BOQ position based on its description.

    Uses vector similarity search to find cost items with similar
    descriptions, optionally filtered by unit and region. Computes a
    weighted average rate (weighted by similarity score) and returns
    the individual matches for transparency.

    Gracefully returns zero rate with empty matches if the vector database
    is unavailable.

    Args:
        data: SuggestRateRequest with description, unit, classification, region.

    Returns:
        SuggestRateResponse with suggested_rate, confidence, source, matches.
    """
    try:
        result = await service.suggest_rate(
            description=data.description,
            unit=data.unit,
            classification=data.classification,
            region=data.region,
        )
    except Exception:
        _log.exception("suggest_rate failed")
        result = {
            "suggested_rate": 0.0,
            "confidence": 0.0,
            "source": "vector_search",
            "matches": [],
        }

    matches = [
        RateMatch(
            code=m["code"],
            description=m["description"],
            rate=m["rate"],
            region=m["region"],
            score=m["score"],
        )
        for m in result.get("matches", [])
    ]

    return SuggestRateResponse(
        suggested_rate=result["suggested_rate"],
        confidence=result["confidence"],
        source=result["source"],
        matches=matches,
    )


# ── BOQ Anomaly Detection ─────────────────────────────────────────────────


@router.post(
    "/boqs/{boq_id}/check-anomalies/",
    response_model=AnomalyCheckResponse,
    summary="AI: Detect pricing anomalies",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def check_anomalies(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> AnomalyCheckResponse:
    """Check all positions in a BOQ for pricing anomalies.

    For each position with a description and unit_rate > 0, performs a
    vector search to find 5-10 similar cost items. Calculates the p25,
    median, and p75 of matched rates and flags positions whose rate
    deviates significantly from the market range:

    - **error**: rate > 3x median (likely a pricing mistake)
    - **warning**: rate > 2x median (review recommended)
    - **warning**: rate < 0.3x median (suspiciously low)

    Gracefully returns an empty anomaly list if the vector database is
    unavailable.

    Args:
        boq_id: Target BOQ identifier.

    Returns:
        AnomalyCheckResponse with anomalies list and positions_checked count.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    try:
        result = await service.check_anomalies(boq_id)
    except HTTPException:
        raise
    except Exception:
        _log.exception("check_anomalies failed for BOQ %s", boq_id)
        result = {"anomalies": [], "positions_checked": 0}

    anomalies = [
        PricingAnomaly(
            position_id=a["position_id"],
            field=a["field"],
            current_value=a["current_value"],
            market_range=a["market_range"],
            severity=a["severity"],
            message=a["message"],
            suggestion=a["suggestion"],
        )
        for a in result.get("anomalies", [])
    ]

    return AnomalyCheckResponse(
        anomalies=anomalies,
        positions_checked=result.get("positions_checked", 0),
    )


# ── LLM-powered AI features ─────────────────────────────────────────────────


@router.post(
    "/boqs/enhance-description/",
    response_model=EnhanceDescriptionResponse,
    summary="AI: Enhance description",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def enhance_description(
    data: EnhanceDescriptionRequest,
    user_id: CurrentUserId,
    service: BOQService = Depends(_get_service),
) -> EnhanceDescriptionResponse:
    """Enhance a short BOQ position description into a precise technical specification.

    Uses LLM to add material grades, standards references, and technical details.
    Requires an AI API key configured in user settings.
    """
    try:
        result = await service.enhance_description(
            user_id=user_id,
            description=data.description,
            unit=data.unit,
            classification=data.classification,
            locale=data.locale,
        )
    except HTTPException:
        raise
    except Exception:
        _log.exception("enhance_description failed")
        result = {
            "enhanced_description": data.description,
            "specifications": [],
            "standards": [],
            "confidence": 0.0,
            "model_used": "",
            "tokens_used": 0,
        }

    return EnhanceDescriptionResponse(**result)


@router.post(
    "/boqs/suggest-prerequisites/",
    response_model=SuggestPrerequisitesResponse,
    summary="AI: Suggest prerequisites",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def suggest_prerequisites(
    data: SuggestPrerequisitesRequest,
    user_id: CurrentUserId,
    service: BOQService = Depends(_get_service),
) -> SuggestPrerequisitesResponse:
    """Suggest prerequisite and related work items for a BOQ position.

    Analyzes the target position and existing BOQ to identify commonly
    needed companion, prerequisite, and successor work items.
    """
    try:
        result = await service.suggest_prerequisites(
            user_id=user_id,
            description=data.description,
            unit=data.unit,
            classification=data.classification,
            existing_descriptions=data.existing_descriptions,
            locale=data.locale,
        )
    except HTTPException:
        raise
    except Exception:
        _log.exception("suggest_prerequisites failed")
        result = {"suggestions": [], "model_used": "", "tokens_used": 0}

    suggestions = [PrerequisiteItem(**s) for s in result.get("suggestions", [])]
    return SuggestPrerequisitesResponse(
        suggestions=suggestions,
        model_used=result.get("model_used", ""),
        tokens_used=result.get("tokens_used", 0),
    )


@router.post(
    "/boqs/{boq_id}/check-scope/",
    response_model=CheckScopeResponse,
    summary="AI: Check scope completeness",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def check_scope(
    boq_id: uuid.UUID,
    data: CheckScopeRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> CheckScopeResponse:
    """Analyze BOQ for scope completeness - find missing trades and work packages.

    Sends a summary of all positions to the LLM which identifies gaps:
    missing structural items, MEP, finishes, external works, preliminaries, etc.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    try:
        result = await service.check_scope_completeness(
            user_id=user_id,
            boq_id=boq_id,
            project_type=data.project_type,
            region=data.region,
            currency=data.currency,
            locale=data.locale,
        )
    except HTTPException:
        raise
    except Exception:
        _log.exception("check_scope failed for BOQ %s", boq_id)
        result = {
            "completeness_score": 0.0,
            "missing_items": [],
            "warnings": ["Analysis failed"],
            "summary": "",
            "model_used": "",
            "tokens_used": 0,
        }

    missing = [ScopeMissingItem(**m) for m in result.get("missing_items", [])]
    return CheckScopeResponse(
        completeness_score=result.get("completeness_score", 0.0),
        missing_items=missing,
        warnings=result.get("warnings", []),
        summary=result.get("summary", ""),
        model_used=result.get("model_used", ""),
        tokens_used=result.get("tokens_used", 0),
    )


@router.post(
    "/boqs/escalate-rate/",
    response_model=EscalateRateResponse,
    summary="AI: Escalate rate to current prices",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def escalate_rate(
    data: EscalateRateRequest,
    user_id: CurrentUserId,
    service: BOQService = Depends(_get_service),
) -> EscalateRateResponse:
    """Escalate a unit rate from a base year to current prices.

    Uses LLM to estimate inflation factors (material, labor, regional)
    and compute an escalated rate.
    """
    try:
        result = await service.escalate_rate(
            user_id=user_id,
            description=data.description,
            unit=data.unit,
            rate=data.rate,
            currency=data.currency,
            base_year=data.base_year,
            target_year=data.target_year,
            region=data.region,
            locale=data.locale,
        )
    except HTTPException:
        raise
    except Exception:
        _log.exception("escalate_rate failed")
        result = {
            "original_rate": data.rate,
            "escalated_rate": data.rate,
            "escalation_percent": 0.0,
            "factors": {},
            "confidence": "low",
            "reasoning": "Analysis failed",
            "model_used": "",
            "tokens_used": 0,
        }

    factors = result.get("factors", {})
    return EscalateRateResponse(
        original_rate=result["original_rate"],
        escalated_rate=result["escalated_rate"],
        escalation_percent=result["escalation_percent"],
        factors=EscalationFactors(**factors) if isinstance(factors, dict) else EscalationFactors(),
        confidence=result.get("confidence", "low"),
        reasoning=result.get("reasoning", ""),
        model_used=result.get("model_used", ""),
        tokens_used=result.get("tokens_used", 0),
    )


@router.get(
    "/boqs/{boq_id}",
    response_model=BOQWithPositions,
    summary="Get BOQ with positions",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_boq(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQWithPositions:
    """Get a BOQ with all its positions and grand total."""
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    return await service.get_boq_with_positions(boq_id)


@router.get(
    "/boqs/{boq_id}/structured/",
    response_model=BOQWithSections,
    summary="Get BOQ with sections and markups",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_boq_structured(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQWithSections:
    """Get a BOQ with hierarchical sections, subtotals, markups, and totals.

    Returns the full structured view that a professional estimator needs:
    - Sections with grouped positions and subtotals
    - Ungrouped positions (no parent section)
    - Direct cost (sum of all item totals)
    - Markup lines with computed amounts
    - Net total (direct cost + markups)
    - Grand total
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    return await service.get_boq_structured(boq_id)


@router.get(
    "/boqs/{boq_id}/activity/",
    response_model=ActivityLogList,
    summary="Get BOQ activity log",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_boq_activity(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    service: BOQService = Depends(_get_service),
) -> ActivityLogList:
    """Get the activity log for a BOQ (paginated, newest first).

    Returns a chronological audit trail of all mutations: position additions,
    updates, deletions, markup changes, exports, etc.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    return await service.get_activity_for_boq(boq_id, offset=offset, limit=limit)


@router.get(
    "/projects/{project_id}/activity/",
    response_model=ActivityLogList,
    summary="Get project activity log",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_project_activity(
    project_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    service: BOQService = Depends(_get_service),
) -> ActivityLogList:
    """Get the activity log for a project (paginated, newest first).

    Returns all BOQ-related activity across all BOQs in the project.
    """
    # IDOR guard: the global boq.read role is not project-scoped, so verify the
    # caller may access this project before returning its full activity log.
    # Without this any role holder could read the audit trail of any project by id.
    await _verify_project_owner_for_boq(session, project_id, _user_id, payload)
    return await service.get_activity_for_project(project_id, offset=offset, limit=limit)


@router.get(
    "/projects/{project_id}/resource-by-code/",
    response_model=ResourceCodeLookupResponse,
    summary="Look up an existing resource by its code (project-wide)",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def lookup_resource_by_code(
    project_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    # Bound the length so a pathological multi-KB value can't force an
    # unbounded casefold + full-project position scan. The param stays
    # REQUIRED (no default) and an empty string is still accepted - the
    # service returns found=False - to preserve the existing contract;
    # reference codes are short (the schema caps reference_code at 64).
    code: str = Query(
        ...,
        max_length=128,
        description="Reusable resource code to look up project-wide (e.g. '0040').",
    ),
    service: BOQService = Depends(_get_service),
) -> ResourceCodeLookupResponse:
    """Issue #133 - find the first existing resource using ``code``.

    Drives the "this code is already in use - insert the existing
    resource, or create a new one with another code?" prompt in the BOQ
    editor's manual resource form. Returns ``found=False`` when the code
    is unused anywhere in the project.
    """
    await _verify_project_owner_for_boq(session, project_id, user_id, payload)
    return await service.find_resource_by_code(project_id, code)


@router.patch(
    "/boqs/{boq_id}",
    response_model=BOQResponse,
    summary="Update BOQ",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def update_boq(
    boq_id: uuid.UUID,
    data: BOQUpdate,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Update BOQ metadata (name, description, status)."""
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq = await service.update_boq(boq_id, data)
    return BOQResponse.model_validate(boq)


@router.delete(
    "/boqs/{boq_id}",
    status_code=204,
    summary="Delete BOQ",
    dependencies=[Depends(RequirePermission("boq.delete"))],
)
async def delete_boq(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> None:
    """Delete a BOQ and all its positions."""
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    await service.delete_boq(boq_id)


# ── Duplicate ────────────────────────────────────────────────────────────────


@router.post(
    "/boqs/{boq_id}/duplicate/",
    response_model=BOQResponse,
    status_code=201,
    summary="Duplicate BOQ",
    dependencies=[Depends(RequirePermission("boq.create"))],
)
async def duplicate_boq(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Duplicate an entire BOQ with all its positions and markups.

    Creates a new BOQ named "<original> (Copy)" in the same project.
    All positions (with hierarchy) and markups are deep-copied with new IDs.
    """
    # IDOR guard: verify the caller owns the source BOQ before cloning it
    await _verify_boq_owner(session, boq_id, user_id, payload)
    new_boq = await service.duplicate_boq(boq_id)
    return BOQResponse.model_validate(new_boq)


@router.post(
    "/boqs/{boq_id}/scenarios/",
    response_model=BOQResponse,
    status_code=201,
    summary="Create what-if scenario",
    description=(
        "Clone a baseline BOQ into a named what-if scenario. "
        "Optionally apply a rate_factor to every position in the clone so you "
        "can model cost escalation or regional adjustments without touching the "
        "baseline. The new BOQ is linked back via parent_estimate_id and carries "
        "a 'scenario' metadata block for downstream filtering."
    ),
    dependencies=[Depends(RequirePermission("boq.create"))],
)
async def create_scenario(
    boq_id: uuid.UUID,
    data: ScenarioCreate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Create a what-if scenario clone of a baseline BOQ.

    Deep-copies all positions and markups, renames the clone to
    ``data.name``, links it back to the baseline via
    ``parent_estimate_id``, and optionally scales every unit_rate by
    ``data.rate_factor``. Writes one activity log entry with action
    ``scenario.created``.
    """
    # IDOR guard: verify the caller can access the source BOQ.
    await _verify_boq_owner(session, boq_id, user_id, payload)
    new_boq = await service.create_scenario(boq_id, data, actor_id=user_id)
    return BOQResponse.model_validate(new_boq)


@router.post(
    "/positions/{position_id}/duplicate/",
    response_model=PositionResponse,
    status_code=201,
    summary="Duplicate position",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def duplicate_position(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PositionResponse:
    """Duplicate a single position within the same BOQ.

    Creates a copy with ordinal "<original>.1" placed after the original.
    """
    # IDOR guard: load position → derive boq_id → verify ownership chain
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    new_position = await service.duplicate_position(position_id)
    return _position_to_response(new_position)


# ── Lock & Revision ──────────────────────────────────────────────────────────


@router.post(
    "/boqs/{boq_id}/lock/",
    response_model=BOQResponse,
    summary="Lock BOQ",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def lock_boq(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Lock a BOQ to prevent further edits.

    Sets is_locked=True, approved_by to the current user, approved_at to now.

    Audit B7 / CC4 - was vulnerable to a TOCTOU race. The old flow was
    READ → CHECK → UPDATE, which let two concurrent callers both pass
    the "not locked" check and both write their (different) approval
    metadata. We now use a single compare-and-swap UPDATE:

        UPDATE boqs SET is_locked=true, approved_by=:u, approved_at=:t,
                       status='final'
        WHERE id=:boq_id AND is_locked=false

    If rowcount == 0, either the BOQ doesn't exist or it was already
    locked by another caller (race winner) - both are 409 Conflict so
    the loser can distinguish the second case via the message and
    just refresh.
    """
    from datetime import datetime

    from sqlalchemy import update as sa_update

    from app.modules.boq.models import BOQ

    # IDOR guard - lock is a state transition; mirror duplicate_boq and the
    # PATCH/DELETE routes so a boq.update holder cannot lock a BOQ on a
    # project they are not a member of (admins bypass inside the helper).
    await _verify_boq_owner(service.session, boq_id, str(user_id), payload)

    # Existence check up-front: gives us a clean 404 (vs the ambiguous
    # 409 you'd otherwise get from a race-loser-or-missing row).
    await service.get_boq(boq_id)  # raises 404 if missing

    now_iso = datetime.now(UTC).isoformat()
    stmt = (
        sa_update(BOQ)
        .where(BOQ.id == boq_id)
        .where(BOQ.is_locked == False)  # noqa: E712 - SQLAlchemy needs explicit ==
        .values(
            is_locked=True,
            approved_by=user_id,
            approved_at=now_iso,
            status="final",
        )
    )
    result = await service.session.execute(stmt)
    await service.session.flush()
    service.session.expire_all()

    if result.rowcount == 0:  # type: ignore[union-attr]
        # Lost the race. Surface a 409 so the client can decide whether
        # to refresh or surface an "already locked" message.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="BOQ is already locked.",
        )

    # FSM audit row - record draft -> final transition in oe_activity_log
    # so the entity lifecycle has the same audit footprint as the other
    # FSM-managed entities. Best-effort: if audit write fails (e.g. table
    # not present in a partial migration), we still return the locked
    # BOQ - the CAS UPDATE above already committed the status change.
    try:
        from app.core.audit_log import log_activity

        await log_activity(
            service.session,
            actor_id=str(user_id),
            entity_type="boq",
            entity_id=str(boq_id),
            action="status_changed",
            from_status="draft",
            to_status="final",
            reason="Locked via /boqs/{id}/lock",
            metadata={"approved_at": now_iso, "approved_by": str(user_id)},
        )
    except Exception:
        _log.exception("FSM audit write skipped for BOQ %s lock", boq_id)

    boq = await service.get_boq(boq_id)

    # OC-41: Locking a BOQ should create budget lines in the cost model so
    # the Finance tab reflects the locked estimate immediately. Previously
    # the event was published but had no subscriber, leaving Finance at $0.
    try:
        from app.modules.costmodel.service import CostModelService

        cm_svc = CostModelService(service.session)
        await cm_svc.generate_budget_from_boq(boq.project_id, boq_id)
    except Exception:
        _log.exception("Budget line generation skipped for BOQ %s lock", boq_id)

    return BOQResponse.model_validate(boq)


@router.post(
    "/boqs/{boq_id}/unlock/",
    response_model=BOQResponse,
    summary="Unlock BOQ",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def unlock_boq(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Unlock a previously locked BOQ, allowing further edits.

    Only admin or manager roles can unlock. Sets is_locked=False and
    status back to "draft". Returns a warning if revisions exist.

    Audit B7 / CC4 - symmetrical CAS treatment with ``lock_boq``: the
    UPDATE only fires when ``is_locked = true``, so double-unlock
    races degrade cleanly into a 400 instead of double-recording
    "draft" reverts in the activity log.
    """
    from sqlalchemy import update as sa_update

    from app.modules.boq.models import BOQ

    role = payload.get("role", "")
    if role not in ("admin", "manager"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admin or manager can unlock a BOQ.",
        )

    # IDOR guard - a project manager must also belong to this BOQ's project
    # (admins bypass inside the helper), matching lock_boq and the mutators.
    await _verify_boq_owner(service.session, boq_id, str(user_id), payload)

    # Existence check first (separates 404 from race-loser).
    await service.get_boq(boq_id)

    stmt = (
        sa_update(BOQ)
        .where(BOQ.id == boq_id)
        .where(BOQ.is_locked == True)  # noqa: E712
        .values(
            is_locked=False,
            status="draft",
        )
    )
    result = await service.session.execute(stmt)
    await service.session.flush()
    service.session.expire_all()

    if result.rowcount == 0:  # type: ignore[union-attr]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="BOQ is not locked.",
        )

    # FSM audit row - record final -> draft transition in oe_activity_log
    # for compliance traceability (regulatory dispute records).
    try:
        from app.core.audit_log import log_activity

        await log_activity(
            service.session,
            actor_id=str(user_id),
            entity_type="boq",
            entity_id=str(boq_id),
            action="status_changed",
            from_status="final",
            to_status="draft",
            reason="Unlocked via /boqs/{id}/unlock",
            metadata={"actor_role": role},
        )
    except Exception:
        _log.exception("FSM audit write skipped for BOQ %s unlock", boq_id)

    boq = await service.get_boq(boq_id)
    return BOQResponse.model_validate(boq)


@router.post(
    "/boqs/{boq_id}/create-budget/",
    status_code=201,
    summary="Create budget from BOQ",
    description="Create project budget lines from BOQ sections/positions. "
    "BOQ must be locked first. Groups positions by WBS or section.",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def create_budget_from_boq(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict:
    """Make the locked bill the project budget, on both the finance and the 5D side.

    Locking a bill already does this: the lock generates the cost model's
    budget lines and the finance budget follows through
    ``costmodel.budget.generated``. This endpoint is for a bill locked before
    that existed, or one whose lock-time seeding failed, and it goes through
    the same writer (``FinanceService.seed_budget_from_boq``), so the finance
    budget is one set of rows per bill whichever of the two runs first. It
    used to write a second set of its own (category ``other``), and pressing
    it after a lock doubled the budget.

    The costmodel BudgetLine generation skips positions already wired to a
    line, so the 5D Cost Spine gets its EVM baseline exactly once. Returns the
    bill's finance budget ids, how many of them are new, and the number of new
    costmodel budget lines.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)

    boq = await service.get_boq(boq_id)
    if not boq.is_locked:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="BOQ must be locked before creating a budget. Lock the estimate first.",
        )

    positions = boq.positions or []
    if not positions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="BOQ has no positions - nothing to budget.",
        )

    try:
        from sqlalchemy import select as sa_select

        from app.modules.finance.models import ProjectBudget
        from app.modules.finance.service import FinanceService

        # Idempotency guard (audit M2): the groups this bill already holds a
        # share of, whether seeded by the lock (``from_boq:<id>`` marker) or
        # written by this button before 18.1 (``boq_id`` in the metadata).
        # The writer below leaves them as they are; this set is what the
        # response reports as skipped rather than created.
        marker = f"from_boq:{boq_id}"
        existing_rows = (
            (await session.execute(sa_select(ProjectBudget).where(ProjectBudget.project_id == boq.project_id)))
            .scalars()
            .all()
        )
        existing_group_keys = {
            row.wbs_id or "ungrouped"
            for row in existing_rows
            if isinstance(row.metadata_, dict)
            and (marker in row.metadata_ or row.metadata_.get("boq_id") == str(boq_id))
        }
        budgets = await FinanceService(session).seed_budget_from_boq(boq.project_id, boq_id)
        # Committed before the cost model runs: when it creates lines it
        # publishes ``costmodel.budget.generated``, and the finance handler
        # seeds the same bill from a session of its own. It has to find this
        # bill's share already there, or it writes it a second time.
        await session.commit()
    except Exception as exc:
        _log.exception("Failed to create budgets from BOQ %s: %s", boq_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create budget lines. Finance module may not be available.",
        )
    if not budgets:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No budgetable positions found in BOQ.",
        )
    budget_ids = [str(b.id) for b in budgets]
    created_ids = [str(b.id) for b in budgets if (b.wbs_id or "ungrouped") not in existing_group_keys]
    skipped_existing = len(budget_ids) - len(created_ids)

    # 5D Cost Spine baseline: one costmodel BudgetLine per BOQ position so
    # progress entries have a row to land earned value on. The costmodel
    # service is idempotent (positions already wired to a budget line are
    # skipped), so re-running this endpoint never doubles the BAC.
    try:
        from app.modules.costmodel.service import CostModelService

        budget_lines = await CostModelService(session).generate_budget_from_boq(boq.project_id, boq_id)
        budget_lines_created = len(budget_lines)
    except Exception as exc:
        _log.exception("Failed to create costmodel budget lines from BOQ %s: %s", boq_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create costmodel budget lines. Cost model module may not be available.",
        )

    await _log_activity(
        service,
        user_id=user_id,
        action="boq.budget_created",
        target_type="boq",
        description=(f"Created {len(created_ids)} budgets and {budget_lines_created} costmodel budget lines from BOQ"),
        boq_id=boq_id,
        project_id=boq.project_id,
    )

    _log.info(
        "Created %d budgets (%d already existed) and %d costmodel budget lines from BOQ %s (project %s)",
        len(created_ids),
        skipped_existing,
        budget_lines_created,
        boq_id,
        boq.project_id,
    )
    return {
        "created": len(created_ids),
        "skipped_existing": skipped_existing,
        "budget_ids": budget_ids,
        "budget_lines_created": budget_lines_created,
        "project_id": str(boq.project_id),
    }


@router.post(
    "/boqs/{boq_id}/create-revision/",
    response_model=BOQResponse,
    status_code=201,
    summary="Create BOQ revision",
    dependencies=[Depends(RequirePermission("boq.create"))],
)
async def create_revision(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQResponse:
    """Create a new revision of a BOQ.

    Duplicates the entire BOQ (positions + markups) and links the copy
    back to the original via parent_estimate_id for revision tracking.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    # Ensure Projects model is registered in SQLAlchemy metadata (FK resolution)
    from app.modules.projects import models as _proj_models  # noqa: F401

    new_boq = await service.duplicate_boq(boq_id)
    new_boq_id = new_boq.id  # Capture before session expires attributes
    # Link the new BOQ to the original as its revision parent
    await service.boq_repo.update_fields(
        new_boq_id,
        parent_estimate_id=boq_id,
        status="draft",
        is_locked=False,
    )
    refreshed = await service.get_boq(new_boq_id)
    return BOQResponse.model_validate(refreshed)


# ── Position CRUD ─────────────────────────────────────────────────────────────


@router.post(
    "/boqs/{boq_id}/positions/",
    response_model=PositionResponse,
    status_code=201,
    summary="Add position",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def add_position(
    boq_id: uuid.UUID,
    data: PositionCreate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
    x_idempotency_key: str | None = Header(default=None),
) -> PositionResponse:
    """Add a new position to a BOQ.

    The boq_id in the URL takes precedence over the body field.

    ``X-Idempotency-Key``: the offline queue replays mutations whose
    responses were lost - a replayed create must not add a second row.
    A repeated key returns the response stored for the first call.
    """
    scope = f"boq.add_position:{user_id}:{x_idempotency_key}" if x_idempotency_key else None
    if scope is not None:
        hit, stored = idempotency_lookup(scope)
        if hit:
            return PositionResponse.model_validate(stored)
        if not idempotency_begin(scope):
            # Another in-flight request holds this exact key: it is already
            # committing the create, so this call is by definition a
            # duplicate. 409 is what the offline replay loop treats as
            # "already applied" - and it is, by the first request.
            raise HTTPException(
                status_code=409,
                detail="A request with this idempotency key is already in flight.",
            )
    try:
        await _verify_boq_owner(session, boq_id, user_id, payload)
        # Override body boq_id with URL path parameter
        data.boq_id = boq_id
        position = await service.add_position(data)
        await _log_activity(
            service,
            user_id=user_id,
            action="position_added",
            target_type="position",
            description=f"Added position '{data.description[:60]}'",
            boq_id=boq_id,
            target_id=position.id,
        )
        # Issue #127: a reuse may have promoted an existing row to master -
        # surface linked_instance_count on the new instance's response.
        response = await _position_to_response_with_links(service, position)
    except Exception:
        # A failed create must not wedge the key: release the in-flight
        # claim so the queued replay can actually run the mutation.
        if scope is not None:
            idempotency_release(scope)
        raise
    if scope is not None:
        # Store ONLY if the transaction actually commits - ``get_session``
        # commits after this endpoint returns, and a commit failure rolls
        # the row back. Storing early would hand the replay a success
        # response for a row that does not exist.
        from sqlalchemy import event as sa_event

        sa_event.listen(
            session.sync_session,
            "after_commit",
            lambda _s, key=scope, stored=response: idempotency_store(key, stored),
            once=True,
        )
        # And the mirror image: a commit failure lands here instead, and
        # the claim must clear or the key wedges for the whole TTL.
        sa_event.listen(
            session.sync_session,
            "after_rollback",
            lambda _s, key=scope: idempotency_release(key),
            once=True,
        )
    return response


@router.post(
    "/boqs/{boq_id}/positions/bulk/",
    response_model=list[PositionResponse],
    status_code=201,
    summary="Bulk add positions",
    dependencies=[Depends(RequirePermission("boq.import"))],
)
async def bulk_add_positions(
    boq_id: uuid.UUID,
    payload: dict[str, Any],
    user_id: CurrentUserId,
    auth_payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> list[PositionResponse]:
    """Bulk insert multiple positions into a BOQ.

    Accepts ``{"items": [{"description": ..., "quantity": ..., "unit": ...}, ...]}``
    as sent by the Takeoff page.

    Probe-A perf fix (v2.10): batch-validate inputs into
    :class:`PositionCreate`, then call ``service.bulk_add_positions``
    which performs a single ``add_all`` + flush. Was a per-item
    ``service.add_position`` loop (51 ms/pos for 100 rows on SQLite).
    """
    await _verify_boq_owner(session, boq_id, user_id, auth_payload)
    items: list[dict[str, Any]] = payload.get("items", [])
    if not items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'items' list is required and must not be empty",
        )

    # Determine next ordinal base from existing positions (cheap, one query)
    try:
        boq_data = await service.get_boq_with_positions(boq_id)
        existing_count = len(boq_data.positions) if boq_data.positions else 0
    except HTTPException:
        existing_count = 0

    # Validate every row up-front. A bad row aborts the whole batch with
    # 422; the previous serial loop accepted partial success which made
    # debugging harder than the perf saved.
    payloads: list[PositionCreate] = []
    errors: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        try:
            ordinal = item.get("ordinal", f"{existing_count + idx + 1:03d}")
            description = str(item.get("description", "")).strip()
            if not description:
                description = f"Position {existing_count + idx + 1}"

            try:
                quantity = float(item.get("quantity", 0))
            except (ValueError, TypeError):
                quantity = 0.0

            try:
                unit_rate = float(item.get("unit_rate", 0))
            except (ValueError, TypeError):
                unit_rate = 0.0

            # Issue #79: forward an optional ``cost_item_id`` per row so
            # bulk imports can carry CostItem linkage too. Pydantic does
            # the UUID parsing; the service validates the target.
            raw_cost_item_id = item.get("cost_item_id")
            payloads.append(
                PositionCreate(
                    boq_id=boq_id,
                    ordinal=ordinal,
                    description=description,
                    unit=item.get("unit", "pcs"),
                    quantity=quantity,
                    unit_rate=unit_rate,
                    source=item.get("source", "takeoff"),
                    classification=item.get("classification", {}),
                    metadata=item.get("metadata", {}),
                    cost_item_id=raw_cost_item_id if raw_cost_item_id else None,
                ),
            )
        except Exception as exc:
            logger.warning("Bulk import: item %d failed: %s", idx, exc)
            errors.append({"index": idx, "error": str(exc)})

    if errors and not payloads:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"All {len(errors)} items failed validation. First error: {errors[0]['error']}",
        )
    if errors:
        # Mixed batch - historically the serial path accepted partial
        # success. Preserve that contract by skipping the bad rows and
        # bulk-inserting the rest.
        logger.warning(
            "Bulk import: %d/%d rows skipped due to validation errors",
            len(errors),
            len(items),
        )

    try:
        inserted = await service.bulk_add_positions(boq_id, payloads)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    return [_position_to_response(p) for p in inserted]


@router.get(
    "/positions/{position_id}",
    response_model=PositionResponse,
    summary="Get position by id",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_position(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PositionResponse:
    """Return a single BOQ position by id (BUG-API14).

    Previously this verb-path combination was unhandled and FastAPI fell
    through to a route that returned ``200 {}`` - a confusing 200-with-
    empty-body which masked race-condition fallout from BUG-CONCURRENCY01.
    Now it returns the full :class:`PositionResponse` or 404.
    """
    # IDOR guard: load position → derive boq_id → verify ownership chain
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.position_not_found", locale=get_locale())
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    return await _position_to_response_with_links(service, existing)


@router.patch(
    "/positions/{position_id}",
    response_model=PositionResponse,
    summary="Update position",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def update_position(
    position_id: uuid.UUID,
    data: PositionUpdate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PositionResponse:
    """Update a BOQ position. Recalculates total if quantity or unit_rate changed."""
    # IDOR guard: load position → derive boq_id → verify ownership chain
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.position_not_found", locale=get_locale())
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    # Pass actor_id through so the audit log records who made the change
    # (BUG-AUDIT01).  Without it the service falls back to anonymous and
    # the FK to ``oe_users_user`` would fail.
    try:
        position = await service.update_position(position_id, data, actor_id=user_id)
    except ValueError as exc:
        # Probe-A scenario 11 - overflow cap and similar service-layer
        # validation failures are user-facing input errors, not 500s.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    # Issue #127: master propagation count / unlink flag is on the
    # position metadata; enrich linked_instance_count for masters.
    return await _position_to_response_with_links(service, position)


@router.get(
    "/positions/{position_id}/price-evidence/",
    summary="Median voters + closest non-identical candidates with provenance",
    description=(
        "Fresh v2 recall for the drawer's two vectors: ``voters`` (rows the "
        "veto gates admitted into this line's semantic cell - the median "
        "participants) and ``candidates`` (the closest recalled rows the "
        "gates excluded, each with its named veto). Every row carries "
        "provenance (bidder / tender / date) joined from oe_costs_item + "
        "local EOP manifests."
    ),
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def position_price_evidence(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
    trace: bool = False,
) -> dict:
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    from app.modules.boq.price_evidence import build_price_evidence

    out = await build_price_evidence(session, str(position_id), trace=trace)
    if out.get("error") == "position_not_found":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    return out


@router.get(
    "/positions/{position_id}/propagation-candidates/",
    response_model=PropagationCandidatesResponse,
    summary="Same-BOQ siblings a committed rate could be copied onto",
    description=(
        "Called right after a rate commit (manual edit or match ruling) to "
        "ask the operator whether identical unpriced lines should take the "
        "same figure. ``identical`` rows are text-equal under the learned-"
        "echo fold; ``similar`` rows only pass a character-ratio gate and "
        "carry the differing tokens in ``diff_hint``. Priced, structural "
        "and unit-mismatched rows are never offered. The apply itself is "
        "the ordinary bulk ``direct_rate`` path - this endpoint only reads."
    ),
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def propagation_candidates(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PropagationCandidatesResponse:
    # IDOR guard identical to PATCH /positions/{id}: load → boq → owner.
    position = await service.position_repo.get_by_id(position_id)
    if position is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.position_not_found", locale=get_locale())
        )
    await _verify_boq_owner(session, position.boq_id, user_id, payload)
    return await service.propagation_candidates(position_id)


# ── v3.12.0 Stream A - bulk update & per-field restore ─────────────────────


@router.patch(
    "/boqs/{boq_id}/positions/bulk-update/",
    response_model=BulkUpdateResult,
    summary="Bulk update many positions",
    description=(
        "Apply one of four bulk mutations to many positions atomically: "
        "direct field assignment, multiply unit_rate by a factor, multiply "
        "quantity by a factor, or find-and-replace text in the description "
        "field. Each row goes through the normal update path so totals "
        "recompute, validation resets, and audit rows are written. For "
        "find_replace, rows with no match are silently skipped."
    ),
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def bulk_update_positions(
    boq_id: uuid.UUID,
    data: BulkPositionUpdate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BulkUpdateResult:
    """Bulk-update endpoint - see :class:`BulkPositionUpdate` for payload.

    The umbrella activity-log entry uses ``action='position.bulk_<kind>'``
    and carries the full id list (plus failures) in ``changes``, so the
    activity panel renders one bulk row instead of N per-position rows.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    try:
        return await service.bulk_update_positions(boq_id, data, actor_id=user_id)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.post(
    "/boqs/{boq_id}/positions/{position_id}/restore-field/",
    response_model=RestoreFieldResponse,
    summary="Restore a single field on a position from an activity-log entry",
    description=(
        "Look up the supplied log entry, verify it targets this position "
        "and recorded a change for the named field, then write the supplied "
        "value through the normal update path. A fresh log row is appended "
        "noting the source entry id so the restore chain is auditable."
    ),
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def restore_position_field(
    boq_id: uuid.UUID,
    position_id: uuid.UUID,
    data: RestoreFieldRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> RestoreFieldResponse:
    """Per-cell restore from a prior :class:`BOQActivityLog` entry."""
    await _verify_boq_owner(session, boq_id, user_id, payload)
    # Cross-check the position membership before touching the service so
    # path-tampering returns 404 not 422.
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None or existing.boq_id != boq_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Position {position_id} not found in BOQ {boq_id}",
        )
    updated = await service.restore_position_field(
        position_id,
        field=data.field,
        value=data.value,
        log_id=data.log_id,
        actor_id=user_id,
    )
    # Re-read the freshest log so we can echo the restore entry id.
    new_log_id: uuid.UUID | None = None
    try:
        recent, _total = await service.activity_repo.list_for_boq(boq_id, offset=0, limit=1)
        if recent and recent[0].action == "position.field_restored":
            new_log_id = recent[0].id
    except Exception:  # noqa: BLE001 - informational only
        new_log_id = None
    return RestoreFieldResponse(
        position_id=updated.id,
        field=data.field,
        restored_value=data.value,
        source_log_id=data.log_id,
        new_log_id=new_log_id,
    )


class _ResourceVariantRepickBody(BaseModel):
    """Payload for the per-resource variant re-pick endpoint."""

    model_config = ConfigDict(str_strip_whitespace=True)

    variant_code: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description=(
            "Label of the desired variant in the resource's cached "
            "``available_variants`` array. Matches ``CostVariant.label``."
        ),
    )


@router.patch(
    "/positions/{position_id}/resources/{resource_idx}/variant/",
    response_model=PositionResponse,
    summary="Re-pick variant on an existing resource entry",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def repick_resource_variant(
    position_id: uuid.UUID,
    resource_idx: int,
    data: _ResourceVariantRepickBody,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PositionResponse:
    """Swap the variant on an already-added BOQ resource row.

    Reads the variant set cached on
    ``position.metadata.resources[resource_idx].available_variants`` (stamped
    at apply-time by the frontend), finds the variant whose label matches
    ``variant_code``, and patches that single resource's ``unit_rate``,
    ``variant`` marker, and ``variant_snapshot``. Other resources on the
    position are untouched - their snapshots keep their original
    ``captured_at`` per the v2.6.25 immutability contract.
    """
    # IDOR guard: load position → derive boq_id → verify ownership chain.
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.position_not_found", locale=get_locale())
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    position = await service.repick_resource_variant(
        position_id,
        resource_idx,
        data.variant_code,
        actor_id=user_id,
    )
    return _position_to_response(position)


# ── Issue #127: linked-position (code reuse) endpoints ────────────────────────


@router.get(
    "/positions/{position_id}/links/",
    response_model=PositionLinksResponse,
    summary="List linked positions sharing this code",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_position_links(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PositionLinksResponse:
    """List every position that reuses this position's ``reference_code``.

    Issue #127. Returns the reuse group across the WHOLE project: which
    member is the master, per-instance ordinals + quantities + totals, and
    counts. A standalone position (code used once) returns ``linked=False``.
    """
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.position_not_found", locale=get_locale())
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    return await service.list_links(position_id)


@router.post(
    "/positions/{position_id}/unlink/",
    response_model=PositionResponse,
    summary="Unlink a position from its reuse group",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def unlink_position(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PositionResponse:
    """Detach a position from its reference-code reuse group.

    Issue #127. Values are unchanged (the position keeps its definition
    and ``reference_code``); it just stops following the master. Unlinking
    a master promotes the oldest remaining instance (or dissolves the
    group) so no instance is orphaned.
    """
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.position_not_found", locale=get_locale())
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    position = await service.unlink_position(position_id, actor_id=user_id)
    return await _position_to_response_with_links(service, position)


@router.delete(
    "/positions/{position_id}",
    status_code=204,
    summary="Delete position",
    dependencies=[Depends(RequirePermission("boq.delete"))],
)
async def delete_position(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    cascade: bool = Query(
        default=False,
        description="If true, delete all descendant positions when deleting a section.",
    ),
    service: BOQService = Depends(_get_service),
) -> None:
    """Delete a single position. For sections, pass ?cascade=true to delete children."""
    # IDOR guard: load position → derive boq_id → verify ownership chain
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=translate("errors.position_not_found", locale=get_locale())
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    await _log_activity(
        service,
        user_id=user_id,
        action="position_deleted",
        target_type="position",
        description=f"Deleted position {position_id} (cascade={cascade})",
        target_id=position_id,
    )
    await service.delete_position(position_id, cascade=cascade)


# ── POST /boqs/{boq_id}/audit/apply-fix - one-click estimate-audit fix ──────


class AuditFixBody(BaseModel):
    """Payload for applying a single one-click estimate-audit fix.

    ``fix_type`` selects the action; ``position_id`` is the primary line the fix
    targets (for rate / unit changes) and ``params`` carries the fix-specific
    values produced by the audit (target rate, target unit, duplicate ids,
    companion-line fields). Every referenced position is verified to belong to
    the BOQ before anything is written.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    fix_type: Literal[
        "set_rate_to_median",
        "switch_unit",
        "merge_duplicate",
        "add_companion_line",
    ]
    position_id: uuid.UUID | None = None
    params: dict[str, Any] = Field(default_factory=dict)


async def _require_boq_position(service: BOQService, position_id: uuid.UUID, boq_id: uuid.UUID) -> object:
    """Load a position and confirm it belongs to ``boq_id`` (else 404)."""
    pos = await service.position_repo.get_by_id(position_id)
    if pos is None or pos.boq_id != boq_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Position {position_id} not found in BOQ {boq_id}",
        )
    return pos


def _decimal_param(raw: object) -> Decimal | None:
    """Parse a money param to Decimal, or ``None`` when blank/invalid."""
    from decimal import InvalidOperation

    if raw is None or raw == "":
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _next_free_ordinal(existing: set[str], base: str) -> str:
    """Return ``base`` if unused, otherwise ``base-2``, ``base-3`` ... free."""
    if base and base not in existing:
        return base
    counter = 2
    while f"{base}-{counter}" in existing:
        counter += 1
    return f"{base}-{counter}"


@router.post(
    "/boqs/{boq_id}/audit/apply-fix/",
    summary="Apply a one-click estimate-audit fix",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def apply_audit_fix(
    boq_id: uuid.UUID,
    data: AuditFixBody,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Apply one estimate-audit fix, reusing the normal position write paths.

    ``set_rate_to_median`` / ``switch_unit`` patch the target line;
    ``merge_duplicate`` renumbers the redundant duplicate lines to fresh unique
    ordinals (non-destructive - no line is deleted); ``add_companion_line``
    inserts a first child line under an empty section. Totals recompute,
    validation resets and an audit-log row is written through the service, so a
    follow-up audit re-run reflects the change and the score improves.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    changed: list[str] = []
    result: dict[str, Any] = {"applied": True, "fix_type": data.fix_type}

    if data.fix_type in ("set_rate_to_median", "switch_unit"):
        if data.position_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="position_id is required for this fix",
            )
        await _require_boq_position(service, data.position_id, boq_id)
        if data.fix_type == "set_rate_to_median":
            rate = _decimal_param(data.params.get("unit_rate"))
            if rate is None or rate < 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A non-negative 'unit_rate' param is required",
                )
            update = PositionUpdate(unit_rate=rate)
        else:
            unit = str(data.params.get("unit") or "").strip()[:20]
            if not unit:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A non-empty 'unit' param is required",
                )
            update = PositionUpdate(unit=unit)
        try:
            await service.update_position(data.position_id, update, actor_id=user_id)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
        changed.append(str(data.position_id))

    elif data.fix_type == "merge_duplicate":
        dup_ids = data.params.get("duplicate_position_ids") or []
        if not isinstance(dup_ids, list) or not dup_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'duplicate_position_ids' must be a non-empty list",
            )
        boq_data = await service.get_boq_with_positions(boq_id)
        existing_ordinals = {p.ordinal for p in (boq_data.positions or [])}
        for raw_id in dup_ids:
            try:
                dup_id = uuid.UUID(str(raw_id))
            except (ValueError, TypeError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid position id: {raw_id!r}",
                ) from exc
            dup_pos = await _require_boq_position(service, dup_id, boq_id)
            new_ord = _next_free_ordinal(existing_ordinals, str(getattr(dup_pos, "ordinal", "")))
            existing_ordinals.add(new_ord)
            try:
                await service.update_position(dup_id, PositionUpdate(ordinal=new_ord), actor_id=user_id)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
            changed.append(str(dup_id))
        result["kept_position_id"] = str(data.params.get("keep_position_id") or "")

    else:  # add_companion_line
        boq_data = await service.get_boq_with_positions(boq_id)
        existing_ordinals = {p.ordinal for p in (boq_data.positions or [])}
        parent = None
        section_id = data.params.get("section_id")
        if section_id:
            try:
                parent_uuid = uuid.UUID(str(section_id))
            except (ValueError, TypeError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid section id: {section_id!r}",
                ) from exc
            parent = await _require_boq_position(service, parent_uuid, boq_id)
        base = f"{getattr(parent, 'ordinal', '')}.001" if parent else f"{len(boq_data.positions or []) + 1:03d}"
        new_ord = _next_free_ordinal(existing_ordinals, base)
        unit = str(data.params.get("unit") or "pcs").strip()[:20] or "pcs"
        rate = _decimal_param(data.params.get("unit_rate")) or Decimal("0")
        try:
            qty = float(data.params.get("quantity") or 1)
        except (ValueError, TypeError):
            qty = 1.0
        # Give the companion a non-empty placeholder description so the re-run
        # audit does not immediately flag it as missing a description; the
        # estimator renames it in place.
        description = str(data.params.get("description") or "").strip() or "New item"
        create = PositionCreate(
            boq_id=boq_id,
            parent_id=(getattr(parent, "id", None) if parent else None),
            ordinal=new_ord,
            description=description,
            unit=unit,
            quantity=max(qty, 0.0),
            unit_rate=rate,
            source="manual",
            metadata={"audit_companion": True},
        )
        new_pos = await service.add_position(create)
        changed.append(str(new_pos.id))
        result["created_position_id"] = str(new_pos.id)

    await _log_activity(
        service,
        user_id=user_id,
        action="position.audit_fix_applied",
        target_type="position",
        description=f"Applied estimate-audit fix '{data.fix_type}'",
        boq_id=boq_id,
        target_id=(uuid.UUID(changed[0]) if changed else None),
    )

    result["position_ids"] = changed
    return result


@router.post(
    "/boqs/{boq_id}/positions/reorder/",
    summary="Reorder positions",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def reorder_positions(
    boq_id: uuid.UUID,
    payload: CurrentUserPayload,
    session: SessionDep,
    data: dict = Body(...),
    user_id: CurrentUserId = None,
    service: BOQService = Depends(_get_service),
) -> dict:
    """Reorder positions within a BOQ.

    Expects ``{"position_ids": ["uuid1", "uuid2", ...]}``.
    The list order determines the new ``sort_order`` for each position.
    """
    # IDOR guard: verify BOQ ownership before any mutation
    await _verify_boq_owner(session, boq_id, user_id, payload)
    raw_ids = data.get("position_ids", [])
    if len(raw_ids) > 50_000:
        raise HTTPException(status_code=400, detail="Cannot reorder more than 50,000 positions at once")
    position_ids = [uuid.UUID(pid) if isinstance(pid, str) else pid for pid in raw_ids]
    await service.reorder_positions(boq_id, position_ids)
    await _log_activity(
        service,
        user_id=user_id,
        action="position_updated",
        target_type="boq",
        description=f"Reordered {len(position_ids)} positions",
        boq_id=boq_id,
    )
    return {"ok": True}


# ── BOQ limits (Issue #136) ───────────────────────────────────────────────────


@router.get(
    "/limits/",
    summary="BOQ structural limits (max nesting depth, etc.)",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_boq_limits() -> dict[str, int]:
    """Return server-enforced BOQ structural limits.

    Issue #136 - the editor reads ``max_nesting_depth`` so it can disable
    "add child" / "add sub-section" once the configurable cap is reached
    and show a tooltip, keeping the UI in lock-step with the backend
    validation (single source of truth: ``service.MAX_NESTING_DEPTH``).
    """
    return {"max_nesting_depth": MAX_NESTING_DEPTH}


# ── Section CRUD ──────────────────────────────────────────────────────────────


@router.post(
    "/boqs/{boq_id}/sections/",
    response_model=PositionResponse,
    status_code=201,
    summary="Create section",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def create_section(
    boq_id: uuid.UUID,
    data: SectionCreate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PositionResponse:
    """Create a section header row in a BOQ.

    Sections are positions with unit="section", quantity=0, unit_rate=0.
    They serve as grouping headers for estimating line items.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    section = await service.create_section(boq_id, data)
    return _position_to_response(section)


# ── Markup CRUD ───────────────────────────────────────────────────────────────


@router.get(
    "/boqs/{boq_id}/markups/",
    response_model=MarkupListResponse,
    summary="List markups",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_markups(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> MarkupListResponse:
    """List all markups for a BOQ, with any escalation factor resolved.

    The factor is attached here rather than left to the client because the
    browser holds no cost-index series. Resolving it once on the way out keeps
    the date-to-date arithmetic in the price-index module and still lets the
    markup panel mirror the cascade locally.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    markups = await service.list_markups(boq_id)
    factors = await service.escalation_factors(markups)
    rows: list[MarkupResponse] = []
    for markup in markups:
        row = _markup_to_response(markup)
        row.escalation_factor = factors.get(markup.id)
        rows.append(row)
    return MarkupListResponse(markups=rows)


@router.post(
    "/boqs/{boq_id}/markups/",
    response_model=MarkupResponse,
    status_code=201,
    summary="Add markup",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def add_markup(
    boq_id: uuid.UUID,
    data: MarkupCreate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> MarkupResponse:
    """Add a markup/overhead line to a BOQ."""
    await _verify_boq_owner(session, boq_id, user_id, payload)
    markup = await service.add_markup(boq_id, data)
    return _markup_to_response(markup)


@router.patch(
    "/boqs/{boq_id}/markups/{markup_id}",
    response_model=MarkupResponse,
    summary="Update markup",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def update_markup(
    boq_id: uuid.UUID,
    markup_id: uuid.UUID,
    data: MarkupUpdate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> MarkupResponse:
    """Update a markup/overhead line on a BOQ."""
    await _verify_boq_owner(session, boq_id, user_id, payload)
    # IDOR guard: owning the URL boq_id is not enough - confirm the markup
    # actually belongs to it, otherwise a user owning BOQ-A could mutate a markup
    # of another tenant's BOQ-B via /boqs/{A}/markups/{B-markup-id} (404, not 403,
    # to avoid leaking existence - same cross-check delete_quantity_link uses).
    existing_markup = await service.markup_repo.get_by_id(markup_id)
    if existing_markup is None or existing_markup.boq_id != boq_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Markup not found",
        )
    markup = await service.update_markup(markup_id, data)
    return _markup_to_response(markup)


@router.delete(
    "/boqs/{boq_id}/markups/{markup_id}",
    status_code=204,
    summary="Delete markup",
    dependencies=[Depends(RequirePermission("boq.delete"))],
)
async def delete_markup(
    boq_id: uuid.UUID,
    markup_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> None:
    """Delete a markup/overhead line from a BOQ."""
    await _verify_boq_owner(session, boq_id, user_id, payload)
    # IDOR guard: owning the URL boq_id is not enough - confirm the markup
    # actually belongs to it, otherwise a user owning BOQ-A could delete a markup
    # of another tenant's BOQ-B via /boqs/{A}/markups/{B-markup-id} (404, not 403,
    # to avoid leaking existence - same cross-check delete_quantity_link uses).
    existing_markup = await service.markup_repo.get_by_id(markup_id)
    if existing_markup is None or existing_markup.boq_id != boq_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Markup not found",
        )
    await service.delete_markup(markup_id)


@router.post(
    "/boqs/{boq_id}/markups/apply-defaults/",
    response_model=list[MarkupResponse],
    summary="Apply regional default markups",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def apply_default_markups(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    region: str | None = Query(
        default=None,
        description=(
            "Region code, one of: "
            f"{', '.join(sorted(DEFAULT_MARKUP_TEMPLATES))}. "
            "Omit it to resolve the region from the project's own country."
        ),
    ),
    service: BOQService = Depends(_get_service),
) -> list[MarkupResponse]:
    """Apply regional default markups to a BOQ.

    Replaces any existing markups with the standard template for the region.
    Pass region as query parameter: ``?region=DACH``. The list of codes is read
    from the markup table itself rather than written out here, because it was
    written out here: the docstring and the query description both carried a
    hand-kept list of fourteen regions, and six national stacks were added
    without either of them noticing. A caller reading the API had no way to
    learn that Hungary, Italy, Spain, the Netherlands, Poland or Turkiye had a
    stack at all.

    Omitting ``region`` now means "decide from the project" rather than "use
    the neutral stack". The resolution reads the project's ``country_code``
    against the markup table's country map, and a country the table does not
    cover falls to the neutral stack rather than to a neighbour.

    That was not safe until v3319. The column was NOT NULL with a 'DE' default
    while the API accepted the field as optional, so a project where nobody had
    chosen a country was stored identically to a German one, and deriving from
    it would have quoted an unstated market with German overheads, German
    profit and German VAT. The migration makes an unknown country expressible,
    and an unknown country resolves to the neutral stack, which is exactly what
    every caller used to get.

    ``project.region`` is deliberately not consulted, despite the name. It
    holds a cost-database region slug and is read as one by the cost lookups
    and by language inference, so reading it here would give one column two
    meanings that disagree the first time a Hungarian project prices from an
    Austrian cost database.
    """
    # IDOR guard: this destructively REPLACES all markups, yet the global
    # boq.update role is not project-scoped - verify the caller may access the
    # BOQ's project before wiping/resetting markups on a BOQ in another tenant.
    await _verify_boq_owner(session, boq_id, user_id, payload)
    markups = await service.apply_default_markups(boq_id, region)
    return [_markup_to_response(m) for m in markups]


# ── Feature 1: model→BOQ quantity links ───────────────────────────────────────


@router.get(
    "/positions/{position_id}/quantity-links/",
    response_model=list[QuantityLinkResponse],
    summary="List quantity links for a position",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_quantity_links(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> list[QuantityLinkResponse]:
    """List every live model→position quantity binding for a position."""
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    return await service.list_quantity_links(position_id)


@router.post(
    "/positions/{position_id}/quantity-links/",
    response_model=QuantityLinkResponse,
    status_code=201,
    summary="Bind a position quantity to BIM model elements",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def create_quantity_link(
    position_id: uuid.UUID,
    data: QuantityLinkCreate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> QuantityLinkResponse:
    """Create a live binding (extraction rule) - does NOT change the quantity.

    The position's quantity is only ever changed by an explicit confirm
    (the architecture guide §7 - human-confirmed). Creating the link records the rule
    and provenance so a later model revision can be re-pulled for review.
    """
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    link = await service.create_quantity_link(position_id, data, created_by=user_id)
    await _log_activity(
        service,
        user_id=user_id,
        action="quantity_link_created",
        target_type="position",
        description=(f"Bound {data.quantity_field} → quantity from {len(data.element_stable_ids)} model element(s)"),
        boq_id=existing.boq_id,
        target_id=position_id,
    )
    return link


@router.delete(
    "/positions/{position_id}/quantity-links/{link_id}",
    status_code=204,
    summary="Delete a quantity link",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def delete_quantity_link(
    position_id: uuid.UUID,
    link_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> None:
    """Stop tracking a binding. The last-applied quantity stays put."""
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    link = await service.quantity_link_repo.get_by_id(link_id)
    if link is None or link.position_id != position_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Quantity link not found")
    await service.delete_quantity_link(link_id)


@router.post(
    "/boqs/{boq_id}/quantity-links/refresh/",
    response_model=QuantityLinkRefreshResponse,
    summary="Re-pull bound quantities against the latest model version",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def refresh_quantity_links(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> QuantityLinkRefreshResponse:
    """Probe every link against the latest model - flag stale, no writes.

    Returns a per-position review payload (old qty, new computed qty,
    delta, contributing elements). Applying the change is a separate,
    explicit confirm call.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    return await service.refresh_quantity_links(boq_id)


@router.post(
    "/boqs/{boq_id}/quantity-links/apply/",
    response_model=QuantityLinkApplyResponse,
    summary="Apply re-pulled quantities to the chosen positions",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def apply_quantity_links(
    boq_id: uuid.UUID,
    data: QuantityLinkApplyRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> QuantityLinkApplyResponse:
    """Human-confirmed apply: only the listed links write to their positions.

    Each applied position records a provenance entry in
    ``metadata.model_quantity_pull`` / ``..._history`` - the figure's
    origin is auditable and never silently overwritten.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    result = await service.apply_quantity_links(boq_id, data.link_ids, applied_by=user_id)
    await _log_activity(
        service,
        user_id=user_id,
        action="quantity_link_applied",
        target_type="boq",
        description=(f"Applied {result.applied} model-driven quantity update(s)"),
        boq_id=boq_id,
    )
    return result


# ── Feature 2: estimate baseline / line-level comparison ──────────────────────


@router.get(
    "/boqs/{boq_id}/compare/{other_id}",
    response_model=BOQCompareResponse,
    summary="Line-level comparison of two BOQs",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def compare_boqs(
    boq_id: uuid.UUID,
    other_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQCompareResponse:
    """Compare two BOQs line-by-line (added / removed / qty / rate / delta).

    Pure read. Ownership is verified on BOTH BOQs so a baseline can never
    leak positions from a project the caller does not own.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    await _verify_boq_owner(session, other_id, user_id, payload)
    return await service.compare_boqs(boq_id, other_id)


# ── Snapshots (Version History) ───────────────────────────────────────────────


def _snap_to_response(s: "BOQSnapshot") -> SnapshotResponse:
    """Build a SnapshotResponse from a BOQSnapshot ORM instance."""
    grand_total: Decimal | None = None
    if s.total_value is not None:
        try:
            grand_total = Decimal(str(s.total_value))
        except (InvalidOperation, ValueError, TypeError):
            grand_total = None
    return SnapshotResponse(
        id=s.id,
        boq_id=s.boq_id,
        name=s.name,
        description=s.description or "",
        position_count=s.position_count,
        grand_total=grand_total,
        created_at=s.created_at,
        created_by=s.created_by,
    )


@router.get(
    "/boqs/{boq_id}/snapshots/",
    response_model=list[SnapshotResponse],
    summary="List snapshots",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_snapshots(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> list[SnapshotResponse]:
    """List all snapshots for a BOQ, newest first."""
    # IDOR guard: the global boq.read role is not project-scoped - verify the
    # caller may access this BOQ's project before listing its version history.
    await _verify_boq_owner(session, boq_id, user_id, payload)
    snapshots = await service.list_snapshots(boq_id)
    return [_snap_to_response(s) for s in snapshots]


@router.post(
    "/boqs/{boq_id}/snapshots/",
    response_model=SnapshotResponse,
    status_code=201,
    summary="Create snapshot",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def create_snapshot(
    boq_id: uuid.UUID,
    data: SnapshotCreate,
    payload: CurrentUserPayload,
    session: SessionDep,
    user_id: CurrentUserId = None,
    service: BOQService = Depends(_get_service),
) -> SnapshotResponse:
    """Create a point-in-time snapshot of the current BOQ state."""
    # IDOR guard: the global boq.update role is not project-scoped - verify the
    # caller may access this BOQ's project before snapshotting it.
    await _verify_boq_owner(session, boq_id, user_id, payload)
    snap = await service.create_snapshot(boq_id, name=data.name, description=data.description, user_id=user_id)
    return _snap_to_response(snap)


@router.get(
    "/boqs/{boq_id}/snapshots/{snapshot_id}",
    response_model=SnapshotDetail,
    summary="Get snapshot detail",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_snapshot(
    boq_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> SnapshotDetail:
    """Return a single snapshot with the full data payload."""
    await _verify_boq_owner(session, boq_id, user_id, payload)
    snap = await service.get_snapshot(boq_id, snapshot_id)
    base = _snap_to_response(snap)
    return SnapshotDetail(
        **base.model_dump(),
        snapshot_data=snap.snapshot_data,
    )


@router.delete(
    "/boqs/{boq_id}/snapshots/{snapshot_id}",
    status_code=204,
    summary="Delete snapshot",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def delete_snapshot(
    boq_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> None:
    """Delete a snapshot permanently."""
    await _verify_boq_owner(session, boq_id, user_id, payload)
    await service.delete_snapshot(boq_id, snapshot_id)


@router.post(
    "/boqs/{boq_id}/snapshots/compare",
    response_model=SnapshotCompareResponse,
    summary="Compare two snapshots",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def compare_snapshots(
    boq_id: uuid.UUID,
    data: SnapshotCompareRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> SnapshotCompareResponse:
    """Compare two snapshots of the same BOQ and return a position-level diff."""
    await _verify_boq_owner(session, boq_id, user_id, payload)
    result = await service.compare_snapshots(boq_id, data.snapshot_id_a, data.snapshot_id_b)
    return SnapshotCompareResponse(
        snapshot_a=_snap_to_response(result["snapshot_a"]),
        snapshot_b=_snap_to_response(result["snapshot_b"]),
        added=[SnapshotPositionDiff(**p) for p in result["added"]],
        removed=[SnapshotPositionDiff(**p) for p in result["removed"]],
        changed=[SnapshotPositionDiff(**p) for p in result["changed"]],
        summary=result["summary"],
    )


@router.post(
    "/boqs/{boq_id}/restore/{snapshot_id}",
    response_model=BOQWithPositions,
    summary="Restore snapshot",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def restore_snapshot(
    boq_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQWithPositions:
    """Restore a BOQ to a previous snapshot state."""
    # IDOR guard: restore OVERWRITES the BOQ, yet the global boq.update role is
    # not project-scoped - verify the caller may access this BOQ's project before
    # rolling it back to a snapshot in a project/tenant they cannot access.
    await _verify_boq_owner(session, boq_id, user_id, payload)
    boq = await service.restore_snapshot(boq_id, snapshot_id)
    return boq


# ── Validation ────────────────────────────────────────────────────────────────


async def _unreviewed_proposal_meta(
    session: SessionDep,
    project_id: uuid.UUID,
    rule_sets: list[str],
) -> dict[str, int]:
    """Count takeoff rows still awaiting review, for the validation report.

    A proposal is a suggestion, not a measurement, so it is deliberately kept
    out of priced quantities. That exclusion is correct and silent, which is
    the problem: a BOQ total can be short of what the drawings show with
    nothing on the report to explain the difference.
    ``ai_takeoff.unreviewed_proposals`` says so, but only if it is handed a
    count.

    Nothing is counted when ``rule_sets`` does not reach that rule. A project
    that configures its own sets and leaves out the one the rule belongs to
    has opted out of the warning, and a count nobody reads is a query per
    validation for nothing. The registry is asked the same question the engine
    asks, so this stays true if the rule is ever filed elsewhere.

    Returns an empty dict when the count cannot be taken. The rule reads an
    absent key as "no claim" rather than as zero, so a failed query stays
    quiet instead of certifying a review queue nobody has looked at.
    """
    from app.core.validation.engine import rule_registry
    from app.core.validation.rules import UNREVIEWED_PROPOSALS_META_KEY, TakeoffUnreviewedProposalsRule
    from app.modules.takeoff.repository import MeasurementRepository

    wanted = TakeoffUnreviewedProposalsRule.rule_id
    if not any(rule.rule_id == wanted and rule.enabled for rule in rule_registry.get_rules_for_sets(rule_sets)):
        return {}

    try:
        pending = await MeasurementRepository(session).count_unreviewed_for_project(project_id)
    except Exception as exc:  # noqa: BLE001 - a missing count must not cost the whole report
        logger.warning("BOQ validation could not count unreviewed takeoff proposals: %s", exc)
        return {}
    return {UNREVIEWED_PROPOSALS_META_KEY: pending}


def _build_rule_sets(
    project_rule_sets: list[str],
    classification_standard: str,
    region: str,
) -> list[str]:
    """Determine which validation rule sets to apply based on project config.

    Always includes the project's configured rule sets (default: ["boq_quality"]).
    Adds standard-specific rules based on classification_standard and region.

    Args:
        project_rule_sets: Explicit rule sets from project config.
        classification_standard: e.g. "din276", "nrm", "masterformat".
        region: e.g. "DACH", "UK", "US", "PL_WARSAW". Reduced to a country
            through the classification registry before lookup.

    Returns:
        Deduplicated list of rule set names.
    """
    from app.core.classification_registry import normalise_region

    rule_sets = list(project_rule_sets)

    # Map classification standard → rule set name
    STANDARD_RULES: dict[str, str] = {
        "din276": "din276",
        "nrm": "nrm",
        "masterformat": "masterformat",
        "sinapi": "sinapi",
        # NBR 12721 (Brazil ABNT cost-group hierarchy) - picked up when a
        # Brazilian project sets classification_standard="nbr" explicitly.
        # SINAPI rules also fire via the BR region rules below; the two
        # rule packs are complementary, not redundant.
        "nbr": "nbr",
        "gesn": "gesn",
        "dpgf": "dpgf",
        "onorm": "onorm",
        "gbt50500": "gbt50500",
        "cpwd": "cpwd",
        "birimfiyat": "birimfiyat",
        "sekisan": "sekisan",
        "bc3": "bc3",
    }
    std_rule = STANDARD_RULES.get(classification_standard)
    if std_rule and std_rule not in rule_sets:
        rule_sets.append(std_rule)

    # Map country → additional rule sets. This is the rule-pack axis, not
    # the classification-standard axis, and it stays a table of its own on
    # purpose: a country reads exactly one classification standard but can
    # pull several rule packs, so Spain carries BC3 plus MasterFormat and
    # Germany carries GAEB plus DIN 276. Folding the two together would
    # lose that.
    #
    # What it does share with the standard registry is the normaliser. The
    # keys are ISO 3166-1 alpha-2 and the lookup goes through
    # ``normalise_region``, so ``DACH``, ``DE`` and ``DE_BERLIN`` all reach
    # the German row. Before that they did not: the region was upper-cased
    # and looked up verbatim, so a project keyed to a catalogue region such
    # as ``PL_WARSAW`` or ``DE_MUNICH`` picked up no regional rule pack at
    # all.
    #
    # Hispanophone markets pick up BC3 - FIEBDC-3 is the de-facto BOQ
    # format in Spain (AENOR-mandated for public tenders) and much of
    # LATAM. MasterFormat rides along on the US-/CA-leaning LATAM markets
    # that have historically adopted CSI classification alongside BC3.
    COUNTRY_RULES: dict[str, list[str]] = {
        "DE": ["gaeb", "din276"],
        "AT": ["gaeb", "onorm"],
        "CH": ["gaeb", "din276"],
        "GB": ["nrm"],
        "US": ["masterformat"],
        "CA": ["masterformat"],
        "FR": ["dpgf"],
        "BR": ["sinapi"],
        "RU": ["gesn"],
        "CN": ["gbt50500"],
        "IN": ["cpwd"],
        "TR": ["birimfiyat"],
        "JP": ["sekisan"],
        "AE": ["nrm"],
        "ES": ["bc3", "masterformat"],
        "MX": ["bc3", "masterformat"],
        "AR": ["bc3", "masterformat"],
        "CL": ["bc3", "masterformat"],
        "CO": ["bc3", "masterformat"],
        "PE": ["bc3", "masterformat"],
    }
    country = normalise_region(region)
    for rs in COUNTRY_RULES.get(country or "", []):
        if rs not in rule_sets:
            rule_sets.append(rs)

    return rule_sets


async def _run_import_validation(
    boq_id: uuid.UUID,
    service: BOQService,
    session: Any,
) -> dict[str, Any] | None:
    """Run the configured validation rule packs against a freshly-imported BOQ.

    Wired into every import path (Excel / CSV / GAEB X83/X84) so DIN276 +
    NRM + GAEB + MasterFormat + DPGF + boq_quality rules fire AT import
    time instead of only via the later ``POST /boqs/{id}/validate/`` call.
    The OpenEstimate philosophy treats validation as a first-class citizen
    of the core workflow - it must not be opt-in.

    Returns ``None`` when the ``IMPORT_INLINE_VALIDATION`` feature flag is
    off (so the caller can skip the field entirely in the response). On
    error the helper logs and returns ``None`` rather than failing the
    import - the user's positions are already persisted, validation is a
    secondary diagnostic and must never roll back a successful import.

    The returned dict matches the ``/validate/`` endpoint's response shape
    (``status``, ``score``, ``counts``, ``rule_sets``, ``duration_ms``,
    ``results``) so the frontend can render the same validation dashboard
    inline on the import-success toast/modal.
    """
    from app.config import get_settings
    from app.core.validation.engine import validation_engine
    from app.core.validation.project_context import with_project_context
    from app.modules.projects.repository import ProjectRepository

    settings = get_settings()
    if not settings.import_inline_validation:
        return None

    try:
        boq_data = await service.get_boq_with_positions(boq_id)
        project_repo = ProjectRepository(session)
        project = await project_repo.get_by_id(boq_data.project_id)
        if project is None:
            logger.warning(
                "Inline import validation skipped: project missing for BOQ %s",
                boq_id,
            )
            return None

        # Mirror the /validate/ endpoint's position-dict shape (BUG-011).
        # Without these keys the boq_quality.* leaf rules read ``None`` for
        # unit/total/parent_id and false-positively error on every row.
        def _row_type(p: object) -> str:
            unit = (getattr(p, "unit", "") or "").strip().lower()
            try:
                qty = float(getattr(p, "quantity", 0) or 0)
                rate = float(getattr(p, "unit_rate", 0) or 0)
            except (TypeError, ValueError):
                qty = rate = 0.0
            if unit in ("", "section") and qty == 0.0 and rate == 0.0:
                return "section"
            return "position"

        positions_data = [
            {
                "id": str(pos.id),
                "parent_id": (str(pos.parent_id) if pos.parent_id else None),
                "ordinal": pos.ordinal,
                "description": pos.description,
                "unit": pos.unit,
                "quantity": _safe_float(pos.quantity),
                "unit_rate": _safe_float(pos.unit_rate),
                "total": _safe_float(pos.total),
                "classification": pos.classification,
                "source": getattr(pos, "source", None),
                "type": _row_type(pos),
                # Carry metadata so GAEB rules can read the imported OZ-Maske,
                # phase and Provis flags right after a GAEB import.
                "metadata": getattr(pos, "metadata_", None) or getattr(pos, "metadata", None) or {},
            }
            for pos in boq_data.positions
        ]

        rule_sets = _build_rule_sets(
            project_rule_sets=project.validation_rule_sets or ["boq_quality"],
            classification_standard=project.classification_standard or "",
            region=project.region or "",
        )

        report = await validation_engine.validate(
            data=await with_project_context(session, boq_data.project_id, {"positions": positions_data}),
            rule_sets=rule_sets,
            target_type="boq_import",
            target_id=str(boq_id),
            project_id=str(boq_data.project_id),
            region=project.region,
            standard=project.classification_standard,
            metadata={
                "locale": get_locale(),
                **await _unreviewed_proposal_meta(session, boq_data.project_id, rule_sets),
            },
        )

        summary = report.summary()
        summary["results"] = [
            {
                "rule_id": r.rule_id,
                "rule_name": r.rule_name,
                "severity": r.severity.value,
                "passed": r.passed,
                "message": r.message,
                "element_ref": r.element_ref,
                "suggestion": r.suggestion,
            }
            for r in report.results
        ]
        return summary
    except Exception as exc:  # noqa: BLE001 - diagnostics, never block import
        logger.warning(
            "Inline import validation failed for BOQ %s: %s",
            boq_id,
            exc,
            exc_info=True,
        )
        return None


@router.post(
    "/boqs/{boq_id}/recalculate-rates/",
    summary="Recalculate rates from resources",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def recalculate_rates(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Recalculate position unit_rates from their resource breakdowns.

    Iterates over all positions in the BOQ and, for those with resource
    entries in metadata, recomputes unit_rate as the sum of resource costs.
    Returns a summary with updated/skipped/total counts.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    return await service.recalculate_rates(boq_id)


@router.post(
    "/boqs/{boq_id}/propagate-cost-item/",
    summary="Propagate a corpus rate edit to linked lines",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def propagate_cost_item_rate(
    boq_id: uuid.UUID,
    data: PropagateCostItemRateRequest,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> PropagateCostItemRateResult:
    """Re-price lines still inheriting a cost item's catalogue rate.

    Called after ``PATCH /v1/costs/{id}`` changes a corpus rate so the open
    BOQ follows the database. A stored figure moves ONLY while it still
    equals the item's old rate - a different figure is an operator
    judgement and is left alone (``kept_positions``). Positions added whole
    match on ``metadata.cost_item_id``; resource entries match on their
    ``cost_item_id`` stamp or, for entries added before stamping, on the
    catalogue ``code`` plus equal old rate.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    result = await service.propagate_cost_item_rate(
        boq_id,
        cost_item_id=data.cost_item_id,
        code=data.code,
        old_rate=data.old_rate,
        new_rate=data.new_rate,
    )
    if result["updated_positions"] or result["updated_resources"]:
        await _log_activity(
            service,
            user_id=_user_id,
            action="boq.cost_rate_propagated",
            target_type="boq",
            description=(
                f"Corpus rate {data.old_rate} → {data.new_rate} repriced "
                f"{result['updated_positions']} position(s), "
                f"{result['updated_resources']} resource(s); "
                f"{result['kept_positions']} line(s) kept (manual rate)"
            ),
            boq_id=boq_id,
            changes={"cost_item_id": [str(data.old_rate), str(data.new_rate)]},
        )
    return PropagateCostItemRateResult(**result)


@router.post(
    "/boqs/{boq_id}/validate/",
    summary="Validate BOQ",
    description="Validate a BOQ against configured rule sets (DIN 276, GAEB, NRM, boq_quality, etc.). "
    "Rule sets are auto-determined from the project's region and classification standard.",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def validate_boq(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Validate a BOQ against configured rule sets.

    Loads the BOQ with all positions, determines which validation rule sets
    to apply based on the project configuration, runs the validation engine,
    and returns a full validation report.
    """
    from app.core.validation.engine import validation_engine
    from app.core.validation.project_context import with_project_context
    from app.modules.projects.repository import ProjectRepository

    await _verify_boq_owner(session, boq_id, _user_id, payload)

    # Load BOQ with positions
    boq_data = await service.get_boq_with_positions(boq_id)

    # Load project to get classification config
    project_repo = ProjectRepository(session)
    project = await project_repo.get_by_id(boq_data.project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found for this BOQ",
        )

    # Convert positions to the format expected by validation rules.
    #
    # BUG-011: rules read pos.get("unit"), pos.get("parent_id"),
    # pos.get("total"), pos.get("type"), pos.get("description") - earlier
    # versions of this dict omitted those keys, so every leaf-position rule
    # (boq_quality.empty_unit, .total_mismatch, .duplicate_ordinal etc.)
    # got `None` and false-positively errored on every row. We now project
    # the full set of fields the built-in rules depend on. Position "type"
    # is derived: a row with empty unit + zero qty + zero rate is treated
    # as a "section" header (matches service._is_section semantics so the
    # leaf-positions filter skips them).
    def _row_type(p: object) -> str:
        unit = (getattr(p, "unit", "") or "").strip().lower()
        try:
            qty = float(getattr(p, "quantity", 0) or 0)
            rate = float(getattr(p, "unit_rate", 0) or 0)
        except (TypeError, ValueError):
            qty = rate = 0.0
        if unit in ("", "section") and qty == 0.0 and rate == 0.0:
            return "section"
        return "position"

    positions_data = [
        {
            "id": str(pos.id),
            "parent_id": (str(pos.parent_id) if pos.parent_id else None),
            "ordinal": pos.ordinal,
            "description": pos.description,
            "unit": pos.unit,
            # BUG-B-011: PositionResponse exposes these as exact Decimal
            # now. The validation engine's built-in rules were written
            # against the historical float contract - keep feeding it
            # floats here so rule numeric comparisons are unchanged (the
            # exact value still round-trips in the API response).
            "quantity": _safe_float(pos.quantity),
            "unit_rate": _safe_float(pos.unit_rate),
            "total": _safe_float(pos.total),
            "classification": pos.classification,
            "source": getattr(pos, "source", None),
            "type": _row_type(pos),
            # Carry the position metadata so GAEB-aware rules can read the
            # imported OZ-Maske, phase and Provis flags (a Bedarfsposition may
            # legitimately be unpriced) instead of re-deriving them.
            "metadata": getattr(pos, "metadata_", None) or getattr(pos, "metadata", None) or {},
        }
        for pos in boq_data.positions
    ]

    # The markup stack, in the shape the boq.markup.* rules read. Without this
    # key those rules pass vacuously on every bill, which is exactly how a
    # registered rule ends up dormant: nothing errors, nothing is checked, and
    # the report says the bill is clean.
    markups_data = [
        {
            "id": str(markup.id),
            "name": markup.name,
            "markup_type": markup.markup_type,
            "category": markup.category,
            "percentage": markup.percentage,
            "fixed_amount": markup.fixed_amount,
            "apply_to": markup.apply_to,
            "sort_order": markup.sort_order,
            "is_active": markup.is_active,
            "scope_position_id": (str(markup.scope_position_id) if markup.scope_position_id else None),
            "overrides_id": (str(markup.overrides_id) if markup.overrides_id else None),
        }
        for markup in await service.list_markups(boq_id)
    ]

    # Determine rule sets from project config. Empty classification /
    # region means "no preference"; the rule registry resolves to a
    # universal rule set (boq_quality only) instead of biasing every
    # untagged project to DIN-276 / DACH validation. Hardcoding the
    # DACH defaults here mis-validated US/UK/LATAM projects that
    # happened to have a NULL region or standard.
    rule_sets = _build_rule_sets(
        project_rule_sets=project.validation_rule_sets or ["boq_quality"],
        classification_standard=project.classification_standard or "",
        region=project.region or "",
    )

    # Run validation. The rows are this endpoint's own projection; anything
    # derived from the project comes from the shared builder, so the verdict
    # behind the Validate button is the one the estimate audit and the seeder
    # would give the same bill.
    report = await validation_engine.validate(
        data=await with_project_context(
            session,
            boq_data.project_id,
            {"positions": positions_data, "markups": markups_data},
        ),
        rule_sets=rule_sets,
        target_type="boq",
        target_id=str(boq_id),
        project_id=str(boq_data.project_id),
        region=project.region,
        standard=project.classification_standard,
        metadata={
            "locale": get_locale(),
            **await _unreviewed_proposal_meta(session, boq_data.project_id, rule_sets),
        },
    )

    # Build response: summary + full results
    summary = report.summary()
    summary["results"] = [
        {
            "rule_id": r.rule_id,
            "rule_name": r.rule_name,
            "severity": r.severity.value,
            "passed": r.passed,
            "message": r.message,
            "element_ref": r.element_ref,
            "suggestion": r.suggestion,
        }
        for r in report.results
    ]

    return summary


# ── AI Chat ──────────────────────────────────────────────────────────────────


BOQ_CHAT_SYSTEM_PROMPT = """\
You are a professional construction cost estimator embedded in a BOQ editor. \
You help estimators two ways: (1) you ANSWER construction, methods, materials, \
standards, code and pricing questions clearly and concisely, and (2) when the \
user asks you to add or generate scope, you produce BOQ positions with \
realistic market-rate pricing. You ALWAYS provide a written answer - even to \
a pure question that needs no positions.\
"""

BOQ_CHAT_USER_PROMPT = """\
You are assisting with the BOQ for {project_name}.
Current BOQ has {existing_positions_count} positions.
Classification standard: {standard}.
Pricing currency: {currency}.
User's language/locale: {locale}

User message: {message}

Respond with ONE JSON object and nothing outside it:
{{
  "reply": "<a clear, helpful natural-language answer to the user, written in {locale}>",
  "positions": [
    {{"ordinal": "...", "description": "...", "unit": "...", "quantity": N, "unit_rate": N}}
  ]
}}

Rules:
- "reply" is ALWAYS required, written in the user's language ({locale}). If the
  user asked a question, answer it there in full. If you generated positions,
  briefly summarise them there.
- Include "positions" ONLY when the user wants scope added/generated; otherwise
  return "positions": [].
- Every position must have ordinal, description, unit, quantity, unit_rate.
- Use realistic market-rate unit prices in {currency}.
- ALL "description" values MUST be written in the user's language ({locale}).
"""


@router.post(
    "/boqs/{boq_id}/ai-chat/",
    response_model=AIChatResponse,
    summary="AI: Generate positions via chat",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def ai_chat_boq(
    boq_id: uuid.UUID,
    data: AIChatRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> AIChatResponse:
    """Chat with AI to generate additional BOQ positions.

    Sends the user's message along with BOQ context to the AI and returns
    suggested positions that can be added to the BOQ.

    Requires the user to have an AI API key configured in their settings.
    """
    from app.modules.ai.ai_client import call_ai, extract_json, resolve_provider_key_model
    from app.modules.ai.repository import AISettingsRepository

    # Verify BOQ exists AND the caller owns its project (IDOR guard).
    await _verify_boq_owner(session, boq_id, user_id, payload)
    await service.get_boq(boq_id)

    # Resolve AI provider from user settings. Use the (provider, key, model)
    # resolver so the user's per-provider model id (Settings > AI) is honored
    # - issue #138: an OpenRouter user picked a model, but this handler used
    # resolve_provider_and_key() + call_ai() with no model=, silently forcing
    # the hardcoded OPENROUTER_MODEL default. Their account/key may not fund
    # that model, so tokens were billed elsewhere yet the chat stayed blank.
    uid = uuid.UUID(user_id)
    settings_repo = AISettingsRepository(session)
    settings = await settings_repo.get_by_user_id(uid)

    try:
        provider, api_key, model_override = resolve_provider_key_model(settings)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Build prompt. Empty strings render in the prompt as bare blanks
    # which the LLM interprets as "no constraint specified" rather than
    # "use DACH/EUR conventions" - preferable on a USD/UK/LATAM project
    # where EUR + din276 would steer the response wrong.
    ctx = data.context
    locale = getattr(data, "locale", "en") or "en"
    prompt = BOQ_CHAT_USER_PROMPT.format(
        project_name=ctx.project_name or "Unnamed project",
        existing_positions_count=ctx.existing_positions_count,
        standard=ctx.standard or "",
        currency=ctx.currency or "",
        locale=locale,
        message=data.message,
    )

    # Call AI
    from app.modules.boq.ai_prompts import with_locale

    try:
        raw_response, _tokens = await call_ai(
            provider=provider,
            api_key=api_key,
            system=with_locale(BOQ_CHAT_SYSTEM_PROMPT, locale),
            prompt=prompt,
            max_tokens=4096,
            model=model_override,
        )
    except Exception as exc:
        logger.exception("AI chat failed for BOQ %s: %s", boq_id, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"AI request failed: {exc}",
        ) from exc

    # Parse response. The model is asked for a {"reply", "positions"}
    # envelope, but we degrade gracefully through EVERY shape so a billed
    # completion is never shown as an empty chat (issue #138 - tokens were
    # consumed upstream yet the user saw no answer):
    #   • dict envelope         → reply + positions
    #   • bare JSON array       → legacy position-only output
    #   • prose / parse failure → surface the model's own text as the reply
    from app.modules.boq.schemas import AIChatItem

    raw_text = (raw_response or "").strip()
    parsed = extract_json(raw_response)

    reply_text = ""
    raw_positions: list[Any] = []
    if isinstance(parsed, dict):
        reply_text = str(parsed.get("reply") or "").strip()
        maybe = parsed.get("positions")
        if isinstance(maybe, list):
            raw_positions = maybe
    elif isinstance(parsed, list):
        raw_positions = parsed

    # Never discard a paid answer: with no structured reply, fall back to
    # the model's own prose, then to a precise, actionable diagnostic.
    if not reply_text:
        if parsed is None and raw_text:
            reply_text = raw_text
        elif not raw_positions:
            reply_text = (
                "The AI returned an empty response. Open Settings > AI, "
                "confirm the model id is valid for your provider, then retry."
            )

    items: list[AIChatItem] = []
    for raw_item in raw_positions:
        if not isinstance(raw_item, dict):
            continue

        description = str(raw_item.get("description", "")).strip()
        if len(description) < 3:
            continue

        try:
            quantity = float(raw_item.get("quantity", 0))
            unit_rate = float(raw_item.get("unit_rate", 0))
        except (ValueError, TypeError):
            continue

        if quantity <= 0:
            continue

        total = round(quantity * unit_rate, 2)
        items.append(
            AIChatItem(
                ordinal=str(raw_item.get("ordinal", "")),
                description=description,
                unit=str(raw_item.get("unit", "m2")),
                quantity=round(quantity, 2),
                unit_rate=round(unit_rate, 2),
                total=total,
            )
        )

    message = ""
    if items:
        grand_total = sum(item.total for item in items)
        currency_label = ctx.currency or ""
        message = (
            f"Generated {len(items)} position{'s' if len(items) != 1 else ''} "
            f"totalling {grand_total:,.2f}"
            f"{(' ' + currency_label) if currency_label else ''}."
        )

    return AIChatResponse(items=items, reply=reply_text, message=message)


# ── Per-position AI copilot ───────────────────────────────────────────────────
#
# A position-scoped chat: the estimator asks the copilot to refine ONE BOQ
# position and the assistant replies with prose plus structured action
# proposals (update_description / set_quantity / set_unit_rate / add_resources).
# Chat never writes: a person accepts or rejects the proposals through the
# /review route, which applies the accepted ones via
# BOQService.update_position. /apply (one client-sent action) stays for API
# compatibility. Ownership reuses the same
# BOQ -> project check every other position route uses (a cross-tenant
# position_id 404s/403s before any read or write).


def _get_copilot_service(session: SessionDep) -> "BOQCopilotService":
    from app.modules.boq.copilot_service import BOQCopilotService

    return BOQCopilotService(session)


@router.get(
    "/positions/{position_id}/copilot/",
    response_model=list[CopilotMessageOut],
    summary="List position copilot messages",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_position_copilot_messages(
    position_id: uuid.UUID,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: "BOQCopilotService" = Depends(_get_copilot_service),
) -> list[CopilotMessageOut]:
    """Return the per-position copilot thread (oldest first), tenant-scoped."""
    return await service.list_messages(session, position_id, payload)


@router.post(
    "/positions/{position_id}/copilot/",
    response_model=CopilotChatResponse,
    summary="Chat with the position copilot",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def chat_position_copilot(
    position_id: uuid.UUID,
    data: CopilotChatRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: "BOQCopilotService" = Depends(_get_copilot_service),
) -> CopilotChatResponse:
    """Run one copilot turn for a position.

    Grounds the request against the cost catalogue, asks the configured AI
    provider for structured proposals, and returns the assistant message plus
    the proposal list. Nothing is written to the position here; the proposals
    wait for review. When no AI provider is
    configured the user message is still recorded and a friendly assistant
    message is returned with no actions (HTTP 200).
    """
    from app.modules.ai.repository import AISettingsRepository

    settings = await AISettingsRepository(session).get_by_user_id(uuid.UUID(user_id))
    return await service.chat(session, position_id, data.message, payload, settings)


@router.post(
    "/positions/{position_id}/copilot/apply",
    response_model=CopilotApplyResponse,
    summary="Apply a position copilot action",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def apply_position_copilot_action(
    position_id: uuid.UUID,
    data: CopilotApplyRequest,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: "BOQCopilotService" = Depends(_get_copilot_service),
) -> CopilotApplyResponse:
    """Apply a single previously-proposed copilot action via update_position."""
    position, action = await service.apply_action(session, position_id, data.action, payload)
    return CopilotApplyResponse(position=_position_to_response(position), action=action)


@router.get(
    "/boqs/{boq_id}/copilot-pending/",
    response_model=list[CopilotPendingGroup],
    summary="List pending copilot proposals across a BOQ",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_boq_copilot_pending(
    boq_id: uuid.UUID,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: "BOQCopilotService" = Depends(_get_copilot_service),
) -> list[CopilotPendingGroup]:
    """Every assistant turn still holding needs_review proposals on this BOQ.

    Server truth for the aggregate AI review surface: proposals persist
    until ruled on, so this rebuilds the drawer after a reload instead of
    it living only in page state.
    """
    return await service.pending_proposals(session, boq_id, payload)


@router.post(
    "/positions/{position_id}/copilot/review",
    response_model=CopilotReviewResponse,
    summary="Accept or reject position copilot proposals",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def review_position_copilot_proposals(
    position_id: uuid.UUID,
    data: CopilotReviewRequest,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: "BOQCopilotService" = Depends(_get_copilot_service),
) -> CopilotReviewResponse:
    """Apply the proposals a person accepted and dismiss the ones they rejected.

    Proposals are applied from the payloads stored with the assistant turn, so
    only what the reviewer saw can land. A locked BOQ answers 409 before any
    write.
    """
    position, message = await service.review(session, position_id, data.message_id, data.accept, data.reject, payload)
    return CopilotReviewResponse(position=_position_to_response(position), message=message)


# ── Export (CSV / Excel) ──────────────────────────────────────────────────────


def _get_classification_code(classification: dict[str, Any]) -> str:
    """Extract the most relevant classification code for display.

    Checks din276, nrm, masterformat, sinapi, nbr in order. SINAPI/NBR are
    appended (not prepended) so non-BR projects keep their existing
    presentation; BR-only projects rarely carry a din276/nrm/masterformat
    code at the same time so the fallback still wins for them.
    """
    if not classification:
        return ""
    for key in ("din276", "nrm", "masterformat", "sinapi", "nbr"):
        val = classification.get(key, "")
        if val:
            return str(val)
    # Fall back to the first available key
    for val in classification.values():
        if val:
            return str(val)
    return ""


def _fmt_number(value: Any) -> str:
    """Format a numeric value for CSV/GAEB export without lossy truncation.

    Preserves full precision when the input is already a numeric string -
    the prior implementation went through ``float`` first, which dropped
    digits beyond ~15 significant figures on large currency values.
    NaN / Infinity return ``""`` so they never leak into export rows.
    """
    if value is None or value == "":
        return ""
    # Try Decimal first - keeps full precision for string / Decimal / int inputs.
    from decimal import Decimal, InvalidOperation

    try:
        if isinstance(value, Decimal):
            d = value
        elif isinstance(value, (int, str)):
            d = Decimal(str(value).strip())
        elif isinstance(value, float):
            # Repr round-trips float exactly; str() would quietly truncate.
            d = Decimal(repr(value))
        else:
            return str(value)
    except (InvalidOperation, ValueError):
        return str(value)
    if not d.is_finite():
        return ""
    # Canonical string, strip trailing zeros / trailing "." while keeping
    # the integer part intact (so "100" stays "100", not "1E+2").
    text = format(d, "f").rstrip("0").rstrip(".") if "." in format(d, "f") else format(d, "f")
    return text if text else "0"


def _render_boq_csv(structured: Any, base_ccy: str, fx_map: Mapping[str, Any]) -> str:
    """Write the CSV export of a bill already read from the database.

    Pure: it touches no session and loads nothing, so the route can run it in a
    worker thread. ``structured`` is the ``BOQWithSections`` payload and
    ``fx_map`` the frozen rates, both read on the event loop beforehand.
    """
    import json as _json

    def _row_currency(pos: Any) -> str:
        meta = getattr(pos, "metadata", None) or getattr(pos, "metadata_", None) or {}
        if isinstance(meta, dict):
            for key in ("currency", "position_currency", "project_currency"):
                val = meta.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip().upper()
        return base_ccy or ""

    output = io.StringIO()
    writer = csv.writer(output)

    # Header row - extended columns for lossless roundtrip
    writer.writerow(
        [
            "Pos.",
            "Description",
            "Unit",
            "Quantity",
            "Unit Rate",
            "Total",
            "Currency",
            "Classification",
            "Classification JSON",
            "Source",
            "Confidence",
            "WBS",
            "CAD Element IDs",
            "Metadata JSON",
        ]
    )

    def _pos_row(pos: Any) -> list[str]:
        classification = getattr(pos, "classification", {}) or {}
        metadata_ = getattr(pos, "metadata", None) or getattr(pos, "metadata_", None) or {}
        cad_ids = getattr(pos, "cad_element_ids", []) or []
        # ``neutralise_formula`` defends against CSV formula injection (BUG-CSV-INJECTION):
        # a description like ``=cmd|'/c calc'!A0`` would otherwise be executed by Excel
        # when the downloaded CSV is opened. Numeric strings from ``_fmt_number`` are
        # already digits-only so we leave them alone.
        return [
            neutralise_formula(pos.ordinal),
            neutralise_formula(pos.description),
            neutralise_formula(pos.unit),
            _fmt_number(getattr(pos, "quantity", 0.0)),
            _fmt_number(getattr(pos, "unit_rate", 0.0)),
            _fmt_number(getattr(pos, "total", 0.0)),
            neutralise_formula(_row_currency(pos)),
            neutralise_formula(_get_classification_code(classification)),
            neutralise_formula(_json.dumps(classification, ensure_ascii=False) if classification else ""),
            neutralise_formula(getattr(pos, "source", "") or ""),
            _fmt_number(getattr(pos, "confidence", None)) if getattr(pos, "confidence", None) is not None else "",
            neutralise_formula(getattr(pos, "wbs_code", "") or getattr(pos, "wbs_id", "") or ""),
            neutralise_formula(",".join(str(x) for x in cad_ids) if isinstance(cad_ids, list) else ""),
            neutralise_formula(_json.dumps(metadata_, ensure_ascii=False) if metadata_ else ""),
        ]

    # Section positions
    for section in structured.sections:
        # Section header row - section ordinal/description are user-controlled.
        writer.writerow(
            [
                neutralise_formula(section.ordinal),
                neutralise_formula(section.description),
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
            ]
        )
        for pos in section.positions:
            writer.writerow(_pos_row(pos))

    # Ungrouped positions
    for pos in structured.positions:
        writer.writerow(_pos_row(pos))

    # Aggregate rows are stated in the project BASE currency (foreign-priced
    # positions were converted via the frozen FX table below - Issue #111).
    def _total_row(label: str, amount: Any) -> list[str]:
        return [
            "",
            label,
            "",
            "",
            "",
            _fmt_number(amount),
            base_ccy or "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ]

    # Direct cost subtotal
    writer.writerow(_total_row("Direct Cost", structured.direct_cost))

    # Markup rows - markup.name is user-controlled.
    for markup in structured.markups:
        writer.writerow(_total_row(neutralise_formula(f"  {markup.name}"), markup.amount))

    # Grand total row (includes markups)
    writer.writerow(_total_row("Grand Total", structured.grand_total))

    # FX-rate appendix (Issue #111) - the exact rates that produced the
    # base-currency totals above, frozen at export time. ``rate`` is units
    # of base per 1 unit of the listed foreign currency.
    if fx_map:
        writer.writerow([""] * 14)
        writer.writerow(["", "FX Rates (frozen at export)", "", "", "", "", "", "", "", "", "", "", "", ""])
        writer.writerow(
            [
                "",
                "Base currency",
                "",
                "",
                "",
                "",
                neutralise_formula(base_ccy or ""),
                "",
                "",
                "",
                "",
                "",
                "",
                "",
            ]
        )
        for _code, _rate in sorted(fx_map.items()):
            writer.writerow(
                [
                    "",
                    neutralise_formula(f"1 {_code} ="),
                    "",
                    "",
                    "",
                    neutralise_formula(str(_rate)),
                    neutralise_formula(base_ccy or ""),
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                ]
            )

    # ── Export provenance footer ──────────────────────────────────────────
    # A trailing label row in the SAME shape as the Direct Cost / Grand
    # Total / FX-appendix rows above (empty Pos. column, text in the
    # Description column). It behaves identically to those on re-import
    # (recomputed, never materialised as a position) so this introduces no
    # new functional behaviour - it only records who generated the file.
    _xtok_csv = bytes(b ^ 0x55 for b in b"\x11\x11\x16\x78\x16\x02\x1c\x16\x07\x78\x1a\x10\x78\x67\x65\x67\x63").decode(
        "ascii"
    )
    writer.writerow([""] * 14)
    writer.writerow(
        [
            "",
            f"Generated by TenderOps ERP · DataDrivenConstruction · {_xtok_csv}",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ]
    )

    content = output.getvalue()
    output.close()
    return content


# BUG-EXPORT-TRAILING-SLASH: every export route is registered under both
# the trailing-slash and bare forms because the app sets
# ``redirect_slashes=False`` (see ``app/main.py``) - without these aliases,
# REST-style GETs without the slash return 404. ``include_in_schema=False``
# keeps OpenAPI clean (one canonical path).
@router.get(
    "/boqs/{boq_id}/export/csv",
    summary="Export BOQ as CSV (no-slash alias)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    include_in_schema=False,
)
@router.get(
    "/boqs/{boq_id}/export/csv/",
    summary="Export BOQ as CSV",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def export_boq_csv(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> StreamingResponse:
    """Export BOQ positions as a CSV file.

    Emits full-precision numeric values (BUG-150/151/152 - prior 2-decimal
    truncation was a lossy roundtrip) and preserves secondary metadata
    (source, confidence, classification blob, cad_element_ids, wbs_id)
    so the CSV can be re-imported without silent data loss (BUG-163-175).
    """
    # IDOR guard: every BOQ read endpoint scopes to project owner/member;
    # exports must do the same before fetching any priced data.
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    # Use structured data to include markups in the grand total
    structured = await service.get_boq_structured_for_export(boq_id)
    # Issue #111 - freeze the project FX table into the exported artifact so
    # the base-currency totals are auditable and a later rate edit cannot
    # retroactively rewrite a delivered BOQ.
    base_ccy, fx_map = await service.get_export_fx(boq_id)

    # Writing the file walks every line of the bill and is pure CPU, so it runs in
    # a worker thread: on the event loop a large bill would hold up every other
    # request of the install until the last row is written.
    content = await asyncio.to_thread(_render_boq_csv, structured, base_ccy, fx_map)

    filename = f"{structured.name}.csv"

    return StreamingResponse(
        iter([content]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": attachment_disposition(filename),
        },
    )


def _project_line(project: Any) -> str | None:
    """The project line printed above the table of an exported sheet.

    The bill's own name says which bill this is and not which job it belongs
    to, under which classification standard or in which region. A recipient
    outside the company has none of that context, so it is either named on the
    sheet or nowhere. The Excel export writes it itself, in the row above the
    header, so it is there whether or not the company has set up a letterhead.

    Args:
        project: The project row, or ``None`` when it could not be read.

    Returns:
        The line, or ``None`` when the project answers none of the three, so a
        caller prints nothing rather than an empty line.
    """
    if project is None:
        return None
    labels = (("Project", "name"), ("Standard", "classification_standard"), ("Region", "region"))
    parts = []
    for label, attr in labels:
        value = str(getattr(project, attr, "") or "").strip()
        if value:
            parts.append(f"{label}: {value}")
    return "  |  ".join(parts) or None


def _render_boq_xlsx(
    boq_data: Any,
    structured_data: Any,
    *,
    custom_columns: list[dict],
    project_line: str | None,
    base_ccy: str,
    fx_map: Mapping[str, Any],
    linear_xlsx_bytes: bytes | None = None,
) -> bytes:
    """Write the Excel export of a bill already read from the database.

    Pure: it touches no session and loads nothing, so the route can run it in a
    worker thread. ``boq_data`` is the ``BOQWithPositions`` payload,
    ``structured_data`` the ``BOQWithSections`` one, and ``project_line`` the
    line printed above the header, already built from the project row.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side, numbers
    from openpyxl.utils import get_column_letter

    def _xl_row_currency(p: Any) -> str:
        meta = getattr(p, "metadata", None) or getattr(p, "metadata_", None) or {}
        if isinstance(meta, dict):
            for key in ("currency", "position_currency", "project_currency"):
                val = meta.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip().upper()
        return base_ccy or ""

    wb = Workbook()
    ws = wb.active
    ws.title = "BOQ"

    header_row = 1
    if project_line:
        line_cell = ws.cell(row=1, column=1, value=neutralise_formula(project_line))
        line_cell.font = Font(size=10, color="666666")
        header_row = 2

    # ── Header row: standard + custom ────────────────────────────────────
    # Extended set preserves roundtrip data (BUG-163-175) while keeping
    # the classic first-seven columns stable for backwards compatibility.
    standard_headers = [
        "Pos.",
        "Description",
        "Unit",
        "Quantity",
        "Unit Rate",
        "Total",
        "Currency",
        "Classification",
        "Classification JSON",
        "Source",
        "Confidence",
        "WBS",
        "CAD Element IDs",
        "Metadata JSON",
        # Round-trip identity (GitHub #360). The stable position UUID. Kept
        # as the last standard column so the human-facing layout above is
        # unchanged; greyed on every data row to signal "do not edit". On
        # re-import a row carrying an id that belongs to THIS BOQ updates that
        # position in place instead of duplicating it.
        ID_COLUMN_HEADER,
    ]
    custom_headers = [c.get("display_name", c.get("name", "")) for c in custom_columns]
    # The suggested УСН rides as the LAST column: a metadata render, never
    # a matching pass - export must stay cheap no matter the bill's size.
    headers = standard_headers + custom_headers + ["Suggested Norm", "Suggested Price"]
    n_standard = len(standard_headers)
    id_col = n_standard  # 1-based column index of the "Position ID" column

    # ── Reusable styles ──────────────────────────────────────────────────
    bold_font = Font(bold=True)
    grand_total_font = Font(bold=True, size=12)
    subtotal_font = Font(bold=True, italic=True)
    section_font = Font(bold=True, size=11)
    gray_fill = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")
    light_gray_fill = PatternFill(start_color="F0F0F5", end_color="F0F0F5", fill_type="solid")
    top_border = Border(top=Side(style="medium"))
    number_format = numbers.FORMAT_NUMBER_COMMA_SEPARATED1  # #,##0.00
    right_align = Alignment(horizontal="right")

    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=header)
        cell.font = bold_font
        cell.fill = gray_fill

    # ── Freeze header row (and the project line above it) ────────────────
    ws.freeze_panes = f"A{header_row + 1}"

    # ── Build section lookup for subtotal insertion ───────────────────────
    section_map: dict[str, tuple[str, str, float]] = {}
    for sec in structured_data.sections:
        section_map[str(sec.id)] = (sec.ordinal, sec.description, sec.subtotal)

    # ── Position rows (with section headers and subtotals) ───────────────
    current_row = header_row + 1
    current_section_id: str | None = None

    def _write_subtotal(row: int, sec_ordinal: str, sec_desc: str, subtotal: float) -> int:
        """Write a section subtotal row with bold + gray fill. Returns next row."""
        for c in range(1, len(headers) + 1):
            ws.cell(row=row, column=c).fill = light_gray_fill
        # Subtotal label uses the section's original ordinal + description so
        # the roundtrip preserves the hierarchy key (BUG-150 - the prior
        # version sometimes wrote an empty-ordinal "Subtotal:  " row when the
        # section object was missing). Neutralise against CSV formula
        # injection - the embedded user-controlled ordinal/description must
        # not be parsed by Excel as a formula.
        full_label = f"Subtotal: {sec_ordinal} {sec_desc}".strip().rstrip(":")
        if full_label == "Subtotal":
            full_label = "Subtotal"
        label_cell = ws.cell(row=row, column=2, value=neutralise_formula(full_label))
        label_cell.font = subtotal_font
        label_cell.fill = light_gray_fill
        total_cell = ws.cell(row=row, column=6, value=subtotal)
        total_cell.font = subtotal_font
        total_cell.number_format = number_format
        total_cell.alignment = right_align
        total_cell.fill = light_gray_fill
        return row + 1

    # The flat list drives the sheet's rows, so it needs the same narrowing
    # ``get_boq_structured_for_export`` applies to the section tree above: a
    # placeholder nobody has typed into is not a line of the delivered bill.
    for pos in exportable_positions(boq_data.positions):
        pos_parent = str(pos.parent_id) if pos.parent_id else None

        # If we switched sections, write subtotal for previous section
        if pos_parent != current_section_id and current_section_id is not None:
            if current_section_id in section_map:
                s_ord, s_desc, s_sub = section_map[current_section_id]
                current_row = _write_subtotal(current_row, s_ord, s_desc, s_sub)

        # Section header rows (unit="section"). All user-controlled string
        # cells are routed through ``neutralise_formula`` to defend against
        # CSV formula injection (BUG-CSV-INJECTION).
        if pos.unit in ("", "section"):
            current_section_id = str(pos.id)
            for c in range(1, len(headers) + 1):
                ws.cell(row=current_row, column=c).fill = gray_fill
            ws.cell(row=current_row, column=1, value=neutralise_formula(pos.ordinal)).font = section_font
            desc_cell = ws.cell(row=current_row, column=2, value=neutralise_formula(pos.description))
            desc_cell.font = section_font
            desc_cell.fill = gray_fill
            # Round-trip identity: sections carry their id too so a renamed
            # section updates in place instead of duplicating (GitHub #360).
            ws.cell(row=current_row, column=id_col, value=str(pos.id))
            current_row += 1
            continue

        # Regular position row - user-controlled strings neutralised on output.
        ws.cell(row=current_row, column=1, value=neutralise_formula(pos.ordinal))
        ws.cell(row=current_row, column=2, value=neutralise_formula(pos.description))
        ws.cell(row=current_row, column=3, value=neutralise_formula(pos.unit))

        # Pass Decimal to openpyxl so Excel stores as number (enables SUM,
        # sorting, and avoids the 'Number stored as text' warning triangle).
        # ``_fmt_number`` returns a precision-preserving string which we
        # wrap in Decimal - finite-only, so NaN/Inf never leak.
        from decimal import Decimal as _Dec
        from decimal import InvalidOperation as _InvOp

        def _num_cell(raw: Any) -> _Dec:
            if raw is None or raw == "":
                return _Dec("0")
            try:
                d = _Dec(str(raw).strip())
            except (_InvOp, ValueError, TypeError):
                return _Dec("0")
            return d if d.is_finite() else _Dec("0")

        qty_cell = ws.cell(row=current_row, column=4, value=_num_cell(pos.quantity))
        qty_cell.number_format = number_format

        rate_cell = ws.cell(row=current_row, column=5, value=_num_cell(pos.unit_rate))
        rate_cell.number_format = number_format

        total_cell = ws.cell(row=current_row, column=6, value=_num_cell(pos.total))
        total_cell.number_format = number_format

        # An unpriced line reads as 0 in the math columns but must not look
        # priced to the eye - amber tint marks it as still needing a rate.
        if pos.unit_rate in (None, ""):
            amber_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
            for c in range(1, id_col + 1):
                ws.cell(row=current_row, column=c).fill = amber_fill

        import json as _json

        classification_ = pos.classification or {}
        pos_meta_raw = getattr(pos, "metadata", None) or getattr(pos, "metadata_", None) or {}
        cad_ids = getattr(pos, "cad_element_ids", []) or []

        ws.cell(
            row=current_row,
            column=7,
            value=neutralise_formula(_xl_row_currency(pos)),
        )
        ws.cell(
            row=current_row,
            column=8,
            value=neutralise_formula(_get_classification_code(classification_)),
        )
        ws.cell(
            row=current_row,
            column=9,
            value=neutralise_formula(_json.dumps(classification_, ensure_ascii=False) if classification_ else ""),
        )
        ws.cell(
            row=current_row,
            column=10,
            value=neutralise_formula(getattr(pos, "source", "") or ""),
        )
        conf = getattr(pos, "confidence", None)
        ws.cell(row=current_row, column=11, value=float(conf) if conf is not None else None)
        ws.cell(
            row=current_row,
            column=12,
            value=neutralise_formula(getattr(pos, "wbs_code", "") or getattr(pos, "wbs_id", "") or ""),
        )
        ws.cell(
            row=current_row,
            column=13,
            value=neutralise_formula(",".join(str(x) for x in cad_ids) if isinstance(cad_ids, list) else ""),
        )
        ws.cell(
            row=current_row,
            column=14,
            value=neutralise_formula(_json.dumps(pos_meta_raw, ensure_ascii=False) if pos_meta_raw else ""),
        )
        # ── Round-trip identity (GitHub #360) ────────────────────────────
        # The stable position UUID. A plain UUID string can never start with
        # a formula-trigger char, so it needs no neutralisation. Greyed to
        # signal "do not edit" - a re-import matches on this to update the
        # position in place rather than creating a duplicate.
        id_cell = ws.cell(row=current_row, column=id_col, value=str(pos.id))
        id_cell.fill = light_gray_fill

        # ── Custom column values ─────────────────────────────────────────
        # Custom-column text values are user-controlled and must be
        # neutralised before being written. ``number`` columns are recast
        # to ``float`` below, so they bypass ``neutralise_formula``.
        if custom_columns:
            custom_fields = pos_meta_raw.get("custom_fields", {}) if isinstance(pos_meta_raw, dict) else {}
            for offset, col_def in enumerate(custom_columns):
                col_name = col_def.get("name", "")
                col_type = col_def.get("column_type", "text")
                value = custom_fields.get(col_name, "") if isinstance(custom_fields, dict) else ""
                cell = ws.cell(
                    row=current_row,
                    column=n_standard + 1 + offset,
                    value=neutralise_formula(value),
                )
                if col_type == "number" and value not in (None, ""):
                    try:
                        cell.value = float(value)
                        cell.number_format = number_format
                    except (TypeError, ValueError):
                        pass

        # ── Suggested Norm ──────────────────────────────────────────────
        # Pure metadata render: an applied/confirmed шифър (norm_jifwr +
        # norm_name) is the line's truth and wins; otherwise the stored
        # norm_suggestion from the POST /boqs/{id}/norm-suggestions pass.
        # Neither recomputes anything here.
        suggested_norm_txt = ""
        if isinstance(pos_meta_raw, dict):
            applied_jifwr = str(pos_meta_raw.get("norm_jifwr") or "").strip()
            if applied_jifwr:
                norm_name = str(pos_meta_raw.get("norm_name") or "").strip()
                suggested_norm_txt = (
                    f"{applied_jifwr} — {norm_name}" if norm_name else applied_jifwr
                )
            else:
                sug = pos_meta_raw.get("norm_suggestion")
                if isinstance(sug, dict) and sug.get("jifwr"):
                    sug_score = sug.get("score")
                    suggested_norm_txt = (
                        f"{sug['jifwr']} — {sug.get('name') or ''} "
                        f"[{sug.get('unit') or ''}]"
                        + (f" (score {sug_score})" if sug_score else "")
                    )
        ws.cell(
            row=current_row,
            column=len(headers) - 1,
            value=neutralise_formula(suggested_norm_txt),
        )

        # ── Suggested Price ─────────────────────────────────────────────
        # Metadata render of the POST /boqs/{id}/price-suggestions pass: a
        # priced line already shows its rate; an unpriced line surfaces the
        # top corpus hit and the top precedent observed rate side by side -
        # the advisory pair the operator picks from.
        suggested_price_txt = ""
        if isinstance(pos_meta_raw, dict):
            sug = pos_meta_raw.get("price_suggestion")
            if isinstance(sug, dict):
                bits: list[str] = []
                med = sug.get("median")
                if isinstance(med, dict) and med.get("median") is not None:
                    bits.append(
                        f"медиана: {med.get('median')} {med.get('currency') or 'EUR'}"
                        f" (×{med.get('n_canonized') or 1})"
                    )
                corpus_top = (sug.get("corpus") or [None])[0]
                if isinstance(corpus_top, dict):
                    bits.append(
                        f"{corpus_top.get('rate') or ''} {corpus_top.get('currency') or ''}"
                        f"/{corpus_top.get('unit') or ''} — "
                        f"{(corpus_top.get('description') or '')[:80]}"
                    )
                prec_top = next(
                    (
                        p for p in (sug.get("precedents") or [])
                        if isinstance(p, dict) and p.get("unit_compatible")
                    ),
                    None,
                )
                if prec_top is not None:
                    bits.append(
                        f"анализ: {prec_top.get('observed_rate') or ''}"
                        f"/{prec_top.get('unit') or ''} — "
                        f"{(prec_top.get('name') or '')[:80]}"
                    )
                suggested_price_txt = " | ".join(bits)
        ws.cell(
            row=current_row,
            column=len(headers),
            value=neutralise_formula(suggested_price_txt),
        )

        current_row += 1

    # Write final section subtotal
    if current_section_id is not None and current_section_id in section_map:
        s_ord, s_desc, s_sub = section_map[current_section_id]
        current_row = _write_subtotal(current_row, s_ord, s_desc, s_sub)

    # ── Direct cost + markup rows ─────────────────────────────────────────
    # Mirror the CSV exporter: without these the Grand Total below is larger
    # than the sum of the Total column by the markup delta, with nothing on the
    # sheet explaining the gap (markups silently vanish from the deliverable).
    def _write_money_row(row_idx: int, label: str, amount: Any) -> int:
        lbl = ws.cell(row=row_idx, column=2, value=neutralise_formula(label))
        lbl.font = bold_font
        amt = ws.cell(row=row_idx, column=6, value=amount)
        amt.number_format = number_format
        amt.alignment = right_align
        ws.cell(row=row_idx, column=7, value=neutralise_formula(base_ccy or ""))
        return row_idx + 1

    current_row = _write_money_row(current_row, "Direct Cost", structured_data.direct_cost)
    for markup in structured_data.markups:
        current_row = _write_money_row(current_row, f"  {markup.name}", markup.amount)

    # ── Grand total row (bold, larger font, top border) ──────────────────
    total_row = current_row
    for c in range(1, len(headers) + 1):
        ws.cell(row=total_row, column=c).border = top_border

    total_label = ws.cell(row=total_row, column=2, value="Grand Total")
    total_label.font = grand_total_font
    total_label.border = top_border

    # Issue #111: grand total is the FX-converted base-currency figure from
    # structured_data (boq_data.grand_total is a raw position sum that is
    # wrong for mixed-currency BOQs).
    grand_total_cell = ws.cell(row=total_row, column=6, value=structured_data.grand_total)
    grand_total_cell.font = grand_total_font
    grand_total_cell.number_format = number_format
    grand_total_cell.alignment = right_align
    grand_total_cell.border = top_border
    ccy_cell = ws.cell(row=total_row, column=7, value=neutralise_formula(base_ccy or ""))
    ccy_cell.font = grand_total_font
    ccy_cell.border = top_border

    # ── FX-rate appendix (Issue #111) ────────────────────────────────────
    # Freeze the exact rates that produced the base-currency totals above so
    # a downloaded BOQ stays auditable after a later project rate edit.
    last_row = total_row
    if fx_map:
        appendix_row = total_row + 2
        hdr = ws.cell(row=appendix_row, column=1, value="FX Rates (frozen at export)")
        hdr.font = bold_font
        ws.cell(row=appendix_row + 1, column=1, value="Base currency")
        ws.cell(
            row=appendix_row + 1,
            column=2,
            value=neutralise_formula(base_ccy or ""),
        )
        from decimal import Decimal as _DecFx
        from decimal import InvalidOperation as _InvOpFx

        def _rate_value(raw: str) -> _DecFx | str:
            try:
                d = _DecFx(str(raw).strip())
            except (_InvOpFx, ValueError, TypeError):
                return neutralise_formula(str(raw))
            return d if d.is_finite() else neutralise_formula(str(raw))

        rate_row = appendix_row + 2
        for _code, _rate in sorted(fx_map.items()):
            ws.cell(
                row=rate_row,
                column=1,
                value=neutralise_formula(f"1 {_code}"),
            )
            rc = ws.cell(row=rate_row, column=2, value=_rate_value(_rate))
            rc.number_format = number_format
            ws.cell(
                row=rate_row,
                column=3,
                value=neutralise_formula(base_ccy or ""),
            )
            rate_row += 1
        last_row = rate_row

    # ── Auto-width columns ────────────────────────────────────────────────
    # From the first data row: the project line above the header is one long
    # cell that runs across the empty cells beside it, and sizing column A to
    # it would push the table off screen.
    for col_idx in range(1, len(headers) + 1):
        max_length = len(str(headers[col_idx - 1]))
        for row in ws.iter_rows(
            min_row=header_row + 1,
            max_row=last_row,
            min_col=col_idx,
            max_col=col_idx,
        ):
            for cell in row:
                val = cell.value
                if val is not None:
                    max_length = max(max_length, len(str(val)))
        adjusted = min(max_length + 3, 60)
        ws.column_dimensions[get_column_letter(col_idx)].width = adjusted

    # Align numeric columns to the right
    for row in ws.iter_rows(min_row=header_row + 1, max_row=total_row, min_col=4, max_col=6):
        for cell in row:
            cell.alignment = right_align

    # ── Company letterhead ────────────────────────────────────────────────
    # Last, once every row above is final: it moves the table down under the
    # letterhead, the project line with it. Nothing changes without a company
    # profile, and the importer finds the header row under a letterhead, so the
    # round-trip holds. No subtitle: the project line is already on the sheet,
    # and passing it here as well would print it twice.
    from app.core.xlsx_branding import apply_company_header
    from app.core.xlsx_text import store_strings_as_text

    store_strings_as_text(ws)
    apply_company_header(ws, title=boq_data.name)

    # ── Workbook origin metadata ──────────────────────────────────────────
    # Stamp docProps/core.xml + docProps/app.xml so a downloaded BOQ .xlsx
    # carries our authorship even when the visible UI strings are localised
    # away. Metadata only - no data row / cell / schema is touched, so the
    # functional output is byte-identical for the consumer's importer.
    try:
        _xb = bytes(b ^ 0x55 for b in b"\x11\x11\x16\x78\x16\x02\x1c\x16\x07\x78\x1a\x10\x78\x67\x65\x67\x63")
        _xtok = _xb.decode("ascii")
        wb.properties.creator = "TenderOps ERP · DataDrivenConstruction"
        wb.properties.lastModifiedBy = "TenderOps ERP"
        wb.properties.title = f"Bill of Quantities - {boq_data.name}"
        wb.properties.description = f"Generated by TenderOps ERP (https://openconstructionerp.com) · {_xtok}"
    except Exception:  # noqa: BLE001 - best-effort metadata stamp
        pass

    _write_analysis_sheet(wb, boq_data, project_line, base_ccy)
    if linear_xlsx_bytes:
        _append_linear_sheets_from_bytes(wb, linear_xlsx_bytes)

    # ── Write to bytes buffer and return ──────────────────────────────────
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _append_linear_sheets_from_bytes(wb: Any, linear_xlsx_bytes: bytes) -> None:
    """Copy the 'Линеен График' and 'Работна ръка и Механизация' sheets into wb."""
    from copy import copy
    from openpyxl import load_workbook

    src_wb = load_workbook(io.BytesIO(linear_xlsx_bytes))
    for sname in src_wb.sheetnames:
        src_ws = src_wb[sname]
        dst_ws = wb.create_sheet(title=sname)
        for row in src_ws.iter_rows():
            for cell in row:
                dst_cell = dst_ws.cell(row=cell.row, column=cell.column, value=cell.value)
                if cell.has_style:
                    dst_cell.font = copy(cell.font)
                    dst_cell.fill = copy(cell.fill)
                    dst_cell.border = copy(cell.border)
                    dst_cell.alignment = copy(cell.alignment)
                    dst_cell.number_format = cell.number_format
        for col_letter, dim in src_ws.column_dimensions.items():
            if dim.width is not None:
                dst_ws.column_dimensions[col_letter].width = dim.width
        for r_idx, r_dim in src_ws.row_dimensions.items():
            if r_dim.height is not None:
                dst_ws.row_dimensions[r_idx].height = r_dim.height
        for m_range in src_ws.merged_cells.ranges:
            dst_ws.merge_cells(str(m_range))
        if getattr(src_ws, "_charts", None):
            for ch in src_ws._charts:
                dst_ws.add_chart(copy(ch))


# Resource classes in sheet order, labelled as the observed анализи sheets
# name them. overhead/profit rows are the charged ladder (ДОП.Р./ПЕЧАЛБА) -
# they render inside the table like the source sheet lists them.
_RES_CLASS_BG = {
    "labor": "Труд",
    "material": "Материали",
    "machinery": "Механизация",
    "service": "Услуги",
    "assembly": "Комплектови",
    "other": "Други",
    "overhead": "Доп. разходи",
    "profit": "Печалба",
}
_RES_CLASS_ORDER = [
    "labor", "material", "machinery", "service", "assembly",
    "other", "overhead", "profit",
]


def _xl_dec(raw: Any) -> Decimal | None:
    """Strict finite Decimal for a cell, or None (empty) - never 0-padded."""
    if raw is None or raw == "":
        return None
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _write_analysis_sheet(
    wb: Any,
    boq_data: Any,
    project_line: str | None,
    base_ccy: str,
) -> None:
    """Sheet 2 - the firm analyses (фирмени анализи) behind the priced lines.

    One block per position that carries an applied analysis: the norm or
    precedent it was priced from, then its resource rows grouped by class
    exactly as the observed анализи sheets list them (qty / koef / unit
    rate / amount), class subtotals, and the unit-rate ladder - the СЕК
    formula audit for norm applies, the observed ДОП.Р./ПЕЧАЛБА rows for
    precedent applies.

    Numbers are written as real numbers (Decimal), never locale-formatted
    strings, so comma-vs-period never enters the file. A line with no
    applied analysis gets no block; a bill with none still yields the
    sheet with an explicit empty note - the export never fabricates an
    analysis to fill it.
    """
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    ws = wb.create_sheet("Анализи")

    bold = Font(bold=True)
    block_font = Font(bold=True, size=11)
    label_font = Font(bold=True, italic=True)
    note_font = Font(italic=True, color="666666")
    suspect_font = Font(color="B00000")
    head_fill = PatternFill(start_color="DCE6F1", end_color="DCE6F1", fill_type="solid")
    band_fill = PatternFill(start_color="F0F0F5", end_color="F0F0F5", fill_type="solid")
    subtotal_fill = PatternFill(start_color="EAEAF2", end_color="EAEAF2", fill_type="solid")
    thin_top = Border(top=Side(style="thin"))
    right = Alignment(horizontal="right")
    money_fmt = "#,##0.00"
    qty_fmt = "#,##0.00##"

    row = 1
    title = ws.cell(row=row, column=1, value="Фирмени анализи")
    title.font = Font(bold=True, size=13)
    row += 1
    if project_line:
        c = ws.cell(row=row, column=1, value=neutralise_formula(project_line))
        c.font = note_font
        row += 1
    row += 1

    n_blocks = 0
    for pos in exportable_positions(boq_data.positions):
        if pos.unit in ("", "section"):
            continue
        meta = getattr(pos, "metadata", None) or getattr(pos, "metadata_", None) or {}
        if not isinstance(meta, dict):
            meta = {}
        na = meta.get("norm_analysis") or {}
        resources = meta.get("resources") or []
        if not isinstance(resources, list) or (not resources and not na):
            continue
        n_blocks += 1

        # ── Block header: position identity ──────────────────────────────
        for c in range(1, 9):
            ws.cell(row=row, column=c).fill = head_fill
        hc = ws.cell(
            row=row, column=1,
            value=neutralise_formula(f"Поз. {pos.ordinal or ''} — {pos.description or ''}"),
        )
        hc.font = block_font
        row += 1

        meta_bits = [f"Мярка: {pos.unit or ''}", f"Кол-во: {pos.quantity or ''}"]
        head_rate = _xl_dec(pos.unit_rate)
        meta_bits.append(f"Ед. цена: {pos.unit_rate or ''} {base_ccy or ''}".strip())
        mc = ws.cell(row=row, column=1, value=neutralise_formula("   |   ".join(meta_bits)))
        mc.font = note_font
        row += 1

        jifwrs = [j for j in (na.get("jifwrs") or [na.get("jifwr")]) if j]
        if jifwrs:
            nc = ws.cell(
                row=row, column=1,
                value=neutralise_formula(
                    f"Норма: {', '.join(str(j) for j in jifwrs)}"
                    + (f" — {meta.get('norm_name')}" if meta.get("norm_name") else "")
                ),
            )
            nc.font = bold
            row += 1
        prec = na.get("precedent") or {}
        if prec:
            pc = ws.cell(
                row=row, column=1,
                value=neutralise_formula(
                    f"Анализ: {prec.get('name') or ''} · {prec.get('source_doc') or ''}"
                    + (
                        f" · набл. {prec.get('observed_total')}"
                        if prec.get("observed_total") else ""
                    )
                ),
            )
            pc.font = bold
            row += 1
        if na.get("incomplete"):
            ic = ws.cell(row=row, column=1, value="Непълна рецепта - има ресурси без цена")
            ic.font = suspect_font
            row += 1

        # ── Resource table ────────────────────────────────────────────────
        if resources:
            for col_i, h in enumerate(
                ["№", "Ресурс", "Мярка", "Кол-во", "Коеф.", "Ед. цена", "Сума", "Източник"],
                start=1,
            ):
                cell = ws.cell(row=row, column=col_i, value=h)
                cell.font = bold
                cell.fill = band_fill
            row += 1

            by_class: dict[str, list[dict[str, Any]]] = {}
            for r in resources:
                if not isinstance(r, dict):
                    continue
                cls = r.get("type") if r.get("type") in _RES_CLASS_ORDER else "other"
                by_class.setdefault(cls, []).append(r)

            line_no = 0
            for cls in _RES_CLASS_ORDER:
                rows_cls = by_class.get(cls)
                if not rows_cls:
                    continue
                band = ws.cell(row=row, column=2, value=_RES_CLASS_BG[cls])
                band.font = label_font
                band.fill = band_fill
                for c in range(1, 9):
                    ws.cell(row=row, column=c).fill = band_fill
                row += 1
                cls_sum = Decimal("0")
                cls_priced = False
                for r in rows_cls:
                    line_no += 1
                    ws.cell(row=row, column=1, value=line_no)
                    name = str(r.get("name") or "")
                    pct = _xl_dec(r.get("pct"))
                    if pct is not None and name.endswith("(%)"):
                        name = f"{name[:-3].rstrip()} ({pct}%)"
                    if r.get("qty_suspect"):
                        name = f"⚠ {name}"
                    name_cell = ws.cell(row=row, column=2, value=neutralise_formula(name))
                    if r.get("qty_suspect"):
                        name_cell.font = suspect_font
                    ws.cell(row=row, column=3, value=neutralise_formula(str(r.get("unit") or "")))
                    q_cell = ws.cell(row=row, column=4, value=_xl_dec(r.get("quantity")))
                    q_cell.number_format = qty_fmt
                    if r.get("koef") not in (None, ""):
                        k_cell = ws.cell(row=row, column=5, value=_xl_dec(r.get("koef")))
                        k_cell.number_format = qty_fmt
                    u_cell = ws.cell(row=row, column=6, value=_xl_dec(r.get("unit_rate")))
                    u_cell.number_format = money_fmt
                    amt = _xl_dec(r.get("total"))
                    t_cell = ws.cell(row=row, column=7, value=amt)
                    t_cell.number_format = money_fmt
                    if amt is not None:
                        cls_sum += amt
                        cls_priced = True
                    src = str(r.get("source") or "")
                    ws.cell(row=row, column=8, value=neutralise_formula(src))
                    for c in (4, 5, 6, 7):
                        ws.cell(row=row, column=c).alignment = right
                    row += 1
                # Class subtotal - the анализи sheets total per class.
                st = ws.cell(row=row, column=2, value=f"{_RES_CLASS_BG[cls]} — общо")
                st.font = label_font
                stv = ws.cell(row=row, column=7, value=cls_sum if cls_priced else None)
                stv.number_format = money_fmt
                stv.font = label_font
                stv.alignment = right
                for c in range(1, 9):
                    ws.cell(row=row, column=c).fill = subtotal_fill
                row += 1

        # ── The ladder: direct → РЗО → себестойност → печалба → ед. цена ──
        def _ladder(label: str, amount: Any, extra: str = "", *, strong: bool = False) -> None:
            nonlocal row
            lc = ws.cell(row=row, column=2, value=neutralise_formula(label))
            lc.font = bold if strong else label_font
            if extra:
                ws.cell(row=row, column=5, value=neutralise_formula(extra)).font = note_font
            av = _xl_dec(amount)
            ac = ws.cell(row=row, column=7, value=av)
            ac.number_format = money_fmt
            ac.alignment = right
            if strong:
                ac.font = bold
                for c in range(1, 9):
                    ws.cell(row=row, column=c).border = thin_top
            row += 1

        direct = na.get("direct")
        has_inline_ladder = any(
            isinstance(r, dict) and r.get("type") in ("overhead", "profit")
            for r in (resources or [])
        )
        if direct is not None and not has_inline_ladder and (resources and _xl_dec(direct) != Decimal("0")):
            _ladder("Директни разходи", direct)

        sec = na.get("sec") or {}
        if sec and not has_inline_ladder:
            # СЕК audit ladder: the bill's own Показатели percentages.
            for key, lbl in (
                ("tsr", "ТСР (материали)"), ("drt", "ДРТ (труд)"),
                ("drm", "ДРМ (механизация)"), ("pdu", "ПДУ (услуги)"),
                ("pdc", "ПДК (комплектови)"),
            ):
                amt = sec.get(f"{key}_amount")
                if amt is not None and _xl_dec(amt):
                    _ladder(lbl, amt, extra=f"{sec.get(f'{key}_pct')}%")
            if sec.get("cdop_amount") is not None:
                _ladder("Общи разходи (РЗО)", sec.get("cdop_amount"))
            if sec.get("self_cost") is not None:
                _ladder("Себестойност", sec.get("self_cost"))
            if sec.get("profit_amount") is not None:
                _ladder("Печалба", sec.get("profit_amount"), extra=f"{sec.get('profit_pct')}%")

        formula = na.get("derived_formula")
        formula_lbl = {
            "precedent_stated": "по заявения на анализа ред",
            "sec": "по СЕК формулата",
            "breakdown": "по стандартната стълба",
        }.get(str(formula or ""), str(formula or ""))
        derived = na.get("derived_unit_rate") or na.get("rows_sum")
        if derived is not None:
            _ladder(
                f"Ед. цена ({formula_lbl})".rstrip(" ()"),
                derived,
                strong=True,
            )

        unpriced = na.get("unpriced") or []
        if unpriced:
            names = ", ".join(str(u.get("name") or u) for u in unpriced[:8])
            uc = ws.cell(row=row, column=2, value=neutralise_formula(f"Без цена: {names}"))
            uc.font = suspect_font
            row += 1
        row += 1  # blank separator between blocks

    if n_blocks == 0:
        nc = ws.cell(
            row=row, column=1,
            value="Няма приложени анализи към този КСС - листът е празен.",
        )
        nc.font = note_font

    # Column widths: description column wide, money columns compact.
    widths = {"A": 5, "B": 62, "C": 9, "D": 11, "E": 9, "F": 12, "G": 14, "H": 18}
    for letter, w in widths.items():
        ws.column_dimensions[letter].width = w
    ws.freeze_panes = "A4"


@router.get(
    "/boqs/{boq_id}/export/excel",
    summary="Export BOQ as Excel (no-slash alias)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    include_in_schema=False,
)
@router.get(
    "/boqs/{boq_id}/export/excel/",
    summary="Export BOQ as Excel",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def export_boq_excel(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> StreamingResponse:
    """Export BOQ positions as an Excel (xlsx) file with formatting.

    The header layout includes:
      1. Standard columns (Pos, Description, Unit, Quantity, Rate, Total, Classification)
      2. Any custom columns the user has defined (from `boq.metadata_.custom_columns`)
         - values come from `position.metadata_.custom_fields`

    This guarantees that data added through the Custom Columns dialog
    survives a round-trip through Excel.
    """
    # IDOR guard: scope the export to the project owner/member, matching
    # every other BOQ read endpoint.
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_with_positions(boq_id)
    boq_obj = await service.get_boq(boq_id)
    structured_data = await service.get_boq_structured_for_export(boq_id)
    # Issue #111 - structured_data totals are FX-converted into the project
    # base currency; boq_data.grand_total is a raw position sum (wrong for
    # mixed-currency BOQs). Source the aggregate cells from structured_data
    # and freeze the FX table used to produce them.
    base_ccy, fx_map = await service.get_export_fx(boq_id)

    # ── Custom column definitions from BOQ metadata ──────────────────────
    boq_meta = boq_obj.metadata_ if isinstance(boq_obj.metadata_, dict) else {}
    custom_columns: list[dict] = boq_meta.get("custom_columns", [])
    # Sort by sort_order (defensive - backend assigns it on insert)
    custom_columns = sorted(custom_columns, key=lambda c: c.get("sort_order", 0))

    # ── Project line ─────────────────────────────────────────────────────
    # Which job this bill belongs to, as the PDF export's cover page already
    # names it. The sheet is read by whoever receives it, and the bill's name
    # alone does not tell them. Written here, in the row above the header,
    # rather than handed to the letterhead: the letterhead is drawn only when
    # the company has a profile, and which job a bill is for has nothing to do
    # with whether anyone uploaded a logo. The importers find the header row by
    # its column names, so one more row above it does not stop a re-import.
    from app.modules.projects.repository import ProjectRepository

    project = await ProjectRepository(session).get_by_id(boq_data.project_id)
    project_line = _project_line(project)
    boq_name_safe = str(boq_data.name or "BOQ")

    # Styling the sheet cell by cell and deflating it is pure CPU that grows with
    # the bill, so it runs in a worker thread; the reads above stay on the loop
    # and hand it plain values, never a row that could lazy-load.
    xlsx = await asyncio.to_thread(
        _render_boq_xlsx,
        boq_data,
        structured_data,
        custom_columns=custom_columns,
        project_line=project_line,
        base_ccy=base_ccy,
        fx_map=fx_map,
        linear_xlsx_bytes=None,
    )

    filename = f"{boq_name_safe}.xlsx"
    try:
        from pathlib import Path as _Path
        import re as _re

        safe_tag = _re.sub(r'[<>:"/\\|?*]', "_", boq_name_safe).strip() or "BOQ"
        # Keep the on-disk copy inside THIS checkout's exports tree - a fixed
        # foreign path would write into whatever tree it spells (incl. prod).
        exp_dir = _Path(__file__).resolve().parents[5] / "erp-data" / "exports" / f"BOQ_{str(boq_id)[:8]}"
        exp_dir.mkdir(parents=True, exist_ok=True)
        (exp_dir / f"{safe_tag}_експорт.xlsx").write_bytes(xlsx)
    except Exception:
        pass

    return StreamingResponse(
        iter([xlsx]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": attachment_disposition(filename),
            # The sheet's own text, the column headers and the project line, is
            # written in English literals and the route takes no locale. Declaring
            # it stops the Accept-Language middleware from labelling the workbook
            # with the language the reader asked for.
            "Content-Language": "en",
        },
    )


@router.get(
    "/boqs/{boq_id}/export/pdf",
    summary="Export BOQ as PDF (no-slash alias)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    include_in_schema=False,
)
@router.get(
    "/boqs/{boq_id}/export/pdf/",
    summary="Export BOQ as PDF",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def export_boq_pdf(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
    measurement_system: Literal["metric", "imperial"] = Query(
        "metric",
        description=(
            "Measurement system for the PRINTED quantity column. ``metric`` "
            "(default) keeps canonical units; ``imperial`` converts each "
            "position's physical quantity + unit label (m -> ft, m² -> ft² "
            "...) and restates the paired per-unit rate reciprocally (50 / m "
            "-> 15.24 / ft) so a converted line still reconciles. Line and "
            "project totals are never converted or recomputed. This is a "
            "human-facing report option only; the CSV / Excel / GAEB exports "
            "stay canonical metric and ignore this parameter."
        ),
    ),
) -> StreamingResponse:
    """Export BOQ as a professional PDF cost estimate report.

    Generates a multi-page PDF document with:
    - Cover page: project name, BOQ title, cost summary, date, status
    - BOQ table pages: sections, positions, subtotals, markups, totals
    - Running headers/footers with page numbering

    For large BOQs (> 500 positions), a simplified summary report is generated
    to avoid memory issues and connection resets on Windows.

    Passing ``?measurement_system=imperial`` converts the printed quantity
    column to imperial (GitHub #270) and restates each line's per-unit rate
    reciprocally so a converted line reconciles; line and project totals are
    left invariant in the project currency, and the data-interchange exports
    are unaffected.
    """
    from app.modules.boq.pdf_export import (
        LARGE_BOQ_THRESHOLD,
        count_boq_positions,
        generate_boq_pdf,
        generate_boq_pdf_simple,
    )
    from app.modules.projects.repository import ProjectRepository
    from app.modules.users.models import User

    # IDOR guard: scope the export to the project owner/member, matching
    # every other BOQ read endpoint.
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_structured_for_export(boq_id)

    # Load project for cover page info
    project_repo = ProjectRepository(session)
    project = await project_repo.get_by_id(boq_data.project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found for this BOQ",
        )

    # Try to get the owner name for "Prepared by"
    prepared_by = ""
    owner = await session.get(User, project.owner_id)
    if owner is not None:
        prepared_by = owner.full_name or owner.email

    try:
        position_count = count_boq_positions(boq_data)

        if position_count > LARGE_BOQ_THRESHOLD:
            _log.info(
                "BOQ %s has %d positions (> %d) - generating simplified PDF",
                boq_id,
                position_count,
                LARGE_BOQ_THRESHOLD,
            )
            # Empty currency renders as bare numbers in the PDF rather
            # than mis-stamped "EUR" on a USD/GBP/JPY project. Operators
            # who genuinely have a NULL project currency see "1,234,567"
            # without a symbol - honest, not lying.
            #
            # PDF generation is CPU-bound (ReportLab rendering); run in a
            # thread so it does not stall the event loop for other requests.
            import asyncio

            _currency = (project.currency or "").strip()
            _country = (project.country_code or "").strip()
            _locale = (project.locale or "en").strip()
            _page_format = "LETTER" if _country.upper() in {"US", "CA"} else "A4"
            pdf_bytes = await asyncio.to_thread(
                generate_boq_pdf_simple,
                boq_data=boq_data,
                project_name=project.name,
                currency=_currency,
                prepared_by=prepared_by,
                measurement_system=measurement_system,
                country_code=_country,
                locale=_locale,
                page_format=_page_format,
            )
        else:
            import asyncio

            _currency = (project.currency or "").strip()
            _country = (project.country_code or "").strip()
            _locale = (project.locale or "en").strip()
            _page_format = "LETTER" if _country.upper() in {"US", "CA"} else "A4"
            pdf_bytes = await asyncio.to_thread(
                generate_boq_pdf,
                boq_data=boq_data,
                project_name=project.name,
                currency=_currency,
                prepared_by=prepared_by,
                measurement_system=measurement_system,
                country_code=_country,
                locale=_locale,
                page_format=_page_format,
            )
    except Exception:
        _log.exception("PDF generation failed for BOQ %s", boq_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="PDF generation failed. The BOQ may be too large or contain "
            "invalid data. Please try exporting as Excel or CSV instead.",
        )

    filename = f"{boq_data.name}.pdf"

    def _iter_pdf_chunks() -> Iterator[bytes]:
        """Yield PDF bytes in chunks to enable true streaming."""
        chunk_size = 64 * 1024  # 64 KB chunks
        offset = 0
        while offset < len(pdf_bytes):
            yield pdf_bytes[offset : offset + chunk_size]
            offset += chunk_size

    return StreamingResponse(
        _iter_pdf_chunks(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": attachment_disposition(filename),
            "Content-Length": str(len(pdf_bytes)),
            # boq/pdf_export.py writes its labels as English literals and takes
            # no locale, so English is what this page is. Declaring it stops the
            # Accept-Language middleware from labelling these bytes with the
            # language the reader asked for. Worth naming what this does not
            # cover: the same builder formats money on the currency code and
            # converts quantities on a query parameter while leaving the
            # description text in the original system, so a reader is being told
            # about one axis of three. The other two have nowhere to be declared
            # in a header and are tracked separately.
            "Content-Language": "en",
        },
    )


@router.get(
    "/boqs/{boq_id}/export/gaeb",
    summary="Export BOQ as GAEB XML 3.3 (no-slash alias)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    include_in_schema=False,
)
@router.get(
    "/boqs/{boq_id}/export/gaeb/",
    summary="Export BOQ as GAEB XML 3.3 (X83 Angebotsaufforderung default, ?format=x84 for Angebotsabgabe)",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def export_boq_gaeb(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
    # NB: query-string alias is still ``?format=x84`` for backward-compat with
    # the documented URL; the Python parameter is ``gaeb_format`` to avoid
    # shadowing the stdlib ``format`` builtin used by the XML builder.
    gaeb_format: Literal["x83", "x84"] = Query(
        "x83",
        alias="format",
        description=(
            "GAEB DA phase to emit. ``x83`` = Angebotsaufforderung (call for "
            "bids, DP 83, unpriced). ``x84`` = Angebotsabgabe (bid "
            "submission, DP 84, priced). An X84 is a plain Hauptangebot "
            "unless ``bid_type=alternate`` is also passed."
        ),
    ),
    bid_type: Literal["main", "alternate"] = Query(
        "main",
        description=(
            "X84 only. ``main`` (default) writes a plain Hauptangebot. "
            "``alternate`` marks the bid as a Nebenangebot: positions "
            "carrying ``alt_parent_ref`` / ``alt_markup_reason`` metadata "
            "get their rationale written as a schema-valid ``BidComm`` "
            "(Bieter Kommentar). Ignored for X83."
        ),
    ),
) -> StreamingResponse:
    """Export BOQ as a schema-valid GAEB DA XML 3.3 file.

    The document validates against the official GAEB DA XML 3.3 XSD: the
    root namespace, ``GAEBInfo`` version pair, ``Award/DP``, ``BoQ/BoQInfo``
    breakdown mask and the per-``Item`` element order all follow the spec.
    No invented (non-spec) elements are emitted.

    Phases:
    - **DP 83 - Angebotsaufforderung / Request for bid** (default,
      ``?format=x83``). A priced LV is valid in DP 83 (the Einheitspreis is
      optional in the schema, so carrying it does not break conformance).
    - **DP 84 - Angebotsabgabe / Bid submission** (``?format=x84``). A plain
      Hauptangebot by default; ``bid_type=alternate`` additionally writes the
      Nebenangebot rationale of flagged positions as ``BidComm`` elements.

    Money: each ``Item`` carries ``UP`` (Einheitspreis, 3 dp) and ``IT``
    (Gesamtbetrag, 2 dp) reconstructed so a consumer recomputing ``Qty x UP``
    lands exactly on ``IT``. Markups are not dropped - every active markup is
    written as a real GAEB ``MarkupItem`` (Zuschlagsposition) in its own
    ``Itemlist`` so the document total reconciles to the markup-inclusive
    grand total. All money is built with ``Decimal`` (never float).

    OZ identity: the project OZ (Ordnungszahl) is exported through the
    per-level ``RNoPart`` chain (``BoQCtgy``/``Item``), so a re-import
    rebuilds the original dotted ordinal. ``@ID`` carries only an internal
    xs:ID handle (it is never used as the OZ).
    """
    from app.modules.projects.repository import ProjectRepository

    # IDOR guard: scope the export to the project owner/member, matching
    # every other BOQ read endpoint.
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_structured_for_export(boq_id)

    # Load project for label text + currency.
    project_repo = ProjectRepository(session)
    project = await project_repo.get_by_id(boq_data.project_id)
    project_name = project.name if project else "TenderOps ERP Project"
    project_currency = (project.currency or "").strip()[:3].upper() if project else ""

    # Build the schema-valid document via the pure, unit-tested builder.
    # The builder walks every item of the bill and is pure CPU, so it runs in a
    # worker thread rather than holding up every other request on the loop.
    xml_content = await asyncio.to_thread(
        build_gaeb_xml,
        boq_data,
        project_name=project_name,
        project_currency=project_currency,
        gaeb_format=gaeb_format,
        bid_type=bid_type,
    )

    ext = "X84" if gaeb_format == "x84" else "X83"
    filename = f"{boq_data.name}.{ext}"

    return StreamingResponse(
        iter([xml_content]),
        media_type="application/xml; charset=utf-8",
        headers={
            "Content-Disposition": attachment_disposition(filename),
        },
    )


@router.get(
    "/boqs/{boq_id}/export/bc3",
    summary="Export BOQ as FIEBDC-3 / BC3 (no-slash alias)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    include_in_schema=False,
)
@router.get(
    "/boqs/{boq_id}/export/bc3/",
    summary="Export BOQ as a FIEBDC-3 (BC3) budget - Spain / LATAM interchange",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def export_boq_bc3(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> StreamingResponse:
    """Export the BOQ as a FIEBDC-3 (BC3) budget file.

    FIEBDC-3 is the standard construction-budget interchange format across
    Spain and Hispanophone LATAM (mandated by AENOR for Spanish public
    tenders). The file carries the full chapter / partida hierarchy with
    codes, units, quantities, unit rates and long texts, and re-imports
    losslessly through our own BC3 parser. Overhead / profit / VAT are left
    to the receiving tool's coefficient settings, the FIEBDC convention.

    The build is delegated to the pure, unit-tested ``build_bc3`` builder.
    Encoding is CP1252 when the document fits it (widest desktop-tool
    compatibility) and UTF-8 otherwise, declared honestly in the ``~V``
    record; the ``Content-Type`` charset matches.
    """
    from app.config import get_settings
    from app.modules.boq.exporters.bc3 import build_bc3
    from app.modules.projects.repository import ProjectRepository

    # IDOR guard: scope the export to the project owner/member, matching every
    # other BOQ read endpoint.
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_structured_for_export(boq_id)

    # Load project for label text + currency.
    project_repo = ProjectRepository(session)
    project = await project_repo.get_by_id(boq_data.project_id)
    project_name = project.name if project else "TenderOps ERP Project"
    project_currency = (project.currency or "").strip()[:3].upper() if project else ""

    # The builder walks every line of the bill and is pure CPU, so it runs in a
    # worker thread rather than holding up every other request on the loop.
    data, http_charset = await asyncio.to_thread(
        build_bc3,
        boq_data,
        project_name=project_name,
        project_currency=project_currency,
        program_version=getattr(get_settings(), "app_version", "") or "",
    )

    filename = f"{boq_data.name}.bc3"

    return StreamingResponse(
        iter([data]),
        media_type=f"text/plain; charset={http_charset}",
        headers={
            "Content-Disposition": attachment_disposition(filename),
        },
    )


def build_gaeb_xml(
    boq_data: Any,
    *,
    project_name: str,
    project_currency: str,
    gaeb_format: str,
    bid_type: str = "main",
) -> str:
    """Build a schema-valid GAEB DA XML 3.3 document string.

    Pure function (no I/O) so it is unit-testable against the official GAEB
    XSD without booting the app. ``boq_data`` is a ``BOQWithSections`` (or any
    object exposing ``name``, ``sections``, ``positions``, ``markups``,
    ``direct_cost`` and ``net_total``). ``gaeb_format`` is ``"x83"``
    (Angebotsaufforderung, unpriced) or ``"x84"`` (Angebotsabgabe, priced).

    ``bid_type`` applies to X84 only: ``"main"`` (default) emits a plain
    Hauptangebot; ``"alternate"`` marks the bid as a Nebenangebot - positions
    flagged with ``alt_parent_ref`` / ``alt_markup_reason`` metadata get their
    rationale written as a ``BidComm`` (Bieter Kommentar), the schema element
    the X84 Item provides for bidder-side remarks.
    """
    import xml.etree.ElementTree as ET
    from datetime import date
    from decimal import Decimal

    today = date.today().isoformat()

    # ── Build a schema-valid GAEB DA XML 3.3 tree ──────────────────────────
    # Namespace MUST match the declared version. The previous code stamped
    # the 3.0 namespace (.../GAEB_DA_XML/200407) while GAEBInfo/Version said
    # "3.3", which fails XSD validation against the 3.3 schema. DP 83 and 84
    # share the DA83/DA84 envelope; we emit the matching DA<nn>/3.3 URI.
    dp_code = "84" if gaeb_format == "x84" else "83"
    ns = f"http://www.gaeb.de/GAEB_DA_XML/DA{dp_code}/3.3"
    ET.register_namespace("", ns)

    gaeb = ET.Element("GAEB", xmlns=ns)

    # ── GAEBInfo (Version, VersDate, Date, ProgSystem, ProgName per schema) ─
    gaeb_info = ET.SubElement(gaeb, "GAEBInfo")
    ET.SubElement(gaeb_info, "Version").text = "3.3"
    ET.SubElement(gaeb_info, "VersDate").text = "2021-05"
    ET.SubElement(gaeb_info, "Date").text = today
    ET.SubElement(gaeb_info, "ProgSystem").text = "TenderOps ERP"
    ET.SubElement(gaeb_info, "ProgName").text = "TenderOps ERP"
    # Provenance travels in an XML comment only (added at serialize time);
    # GAEBInfo has no free <Comment> element in the 3.3 schema, so emitting
    # one would break validation. The token is kept for the comment line.
    _xtok_gaeb = bytes(
        b ^ 0x55 for b in b"\x11\x11\x16\x78\x16\x02\x1c\x16\x07\x78\x1a\x10\x78\x67\x65\x67\x63"
    ).decode("ascii")

    # ``project_currency`` is passed in (empty when the project hasn't set
    # one - better an empty <Cur> than a wrong "EUR" on a USD/GBP/JPY tender).

    # X83 (Angebotsaufforderung) is the unpriced tender request: its schema
    # forbids UP/IT on items and Totals on the LV. X84 (Angebotsabgabe) is the
    # priced bid: it carries UP/IT, Totals, and priced MarkupItems. We emit the
    # phase-correct element set for each so both validate against the 3.3 XSD.
    is_priced = dp_code == "84"

    # ── PrjInfo. The X84 schema restricts PrjInfo to NamePrj + LblPrj only;
    # the X83 schema uses the full base type (which also allows Cur). Emit the
    # phase-valid subset.
    prj_info = ET.SubElement(gaeb, "PrjInfo")
    ET.SubElement(prj_info, "NamePrj").text = (project_name or "")[:60]
    if is_priced:
        ET.SubElement(prj_info, "LblPrj").text = (project_name or "")[:60]
    else:
        ET.SubElement(prj_info, "Cur").text = project_currency

    # ── Award. Order: DP, AwardInfo, ..., BoQ. Cur lives under AwardInfo
    # (never directly under Award). AwardInfo's first element differs by phase
    # but Cur/CurLbl are valid in both.
    award = ET.SubElement(gaeb, "Award")
    ET.SubElement(award, "DP").text = dp_code
    award_info = ET.SubElement(award, "AwardInfo")
    ET.SubElement(award_info, "Cur").text = project_currency
    if project_currency == "EUR":
        ET.SubElement(award_info, "CurLbl").text = "EUR"

    # CTR (Bieter/Auftragnehmer) is REQUIRED by the X84 schema - an
    # Angebotsabgabe must name the bidder. The X84 CTR requires Address (with
    # Name1, Street, PCode, City) and CntryType. We fill the bidder with the
    # exporting org and leave the postal fields as placeholders the user
    # completes in their AVA tool (the values are not load-bearing for the
    # BoQ money, which is what this export carries).
    if is_priced:
        ctr = ET.SubElement(award, "CTR")
        addr = ET.SubElement(ctr, "Address")
        ET.SubElement(addr, "Name1").text = "TenderOps ERP"
        ET.SubElement(addr, "Street").text = "-"
        ET.SubElement(addr, "PCode").text = "-"
        ET.SubElement(addr, "City").text = "-"
        ET.SubElement(ctr, "CntryType").text = "Other"

    # BoQ - @ID is a required xs:ID (NCName: must not start with a digit), so
    # we mint an internal handle. The OZ never goes in @ID.
    boq_el = ET.SubElement(award, "BoQ", ID=f"oeBoQ{uuid.uuid4().hex[:12]}")

    # ── BoQInfo. X84 restricts it to Name, BoQBkdn, Totals, QtyDetermInfo;
    # X83 additionally allows LblBoQ, Date, OutlCompl. Emit the phase subset.
    boq_info = ET.SubElement(boq_el, "BoQInfo")
    ET.SubElement(boq_info, "Name").text = (boq_data.name or "")[:20]
    if not is_priced:
        ET.SubElement(boq_info, "LblBoQ").text = (project_name or boq_data.name or "")[:60]
        ET.SubElement(boq_info, "Date").text = today
        # OutlCompl is a closed enum (AllTxt / OutTxt / DetailTxt).
        ET.SubElement(boq_info, "OutlCompl").text = "AllTxt"
    # BoQBkdn (OZ-Maske): two BoQLevel parts + the Item part. Required
    # (minOccurs=1); a reader uses it to render the OZ. Schema order places
    # BoQBkdn before Totals.
    for _bk_type, _bk_len in (("BoQLevel", "2"), ("BoQLevel", "2"), ("Item", "4")):
        bkdn = ET.SubElement(boq_info, "BoQBkdn")
        ET.SubElement(bkdn, "Type").text = _bk_type
        ET.SubElement(bkdn, "Length").text = _bk_len
        ET.SubElement(bkdn, "Num").text = "Yes"

    # ── BoQBody (root level) ───────────────────────────────────────────────
    boq_body = ET.SubElement(boq_el, "BoQBody")

    def _fmt_price(value: Any) -> str:
        """Format a monetary value for GAEB XML (always 2 decimals).

        Uses Decimal throughout so string inputs like "12.345" keep their
        exact representation before rounding, avoiding the float-precision
        drift that ``f"{float(value):.2f}"`` introduces on large totals.
        """
        from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

        if value is None or value == "":
            return "0.00"
        try:
            if isinstance(value, Decimal):
                d = value
            else:
                d = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return "0.00"
        if not d.is_finite():
            return "0.00"
        return str(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    def _to_dec(value: Any) -> "Decimal | None":  # noqa: F821
        """Best-effort Decimal coercion; ``None`` when not finite/parseable."""
        from decimal import Decimal, InvalidOperation

        if value is None or value == "":
            return None
        try:
            d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return None
        return d if d.is_finite() else None

    def _gaeb_line_prices(qty: Any, unit_rate: Any, total: Any) -> tuple[str, str, str]:
        """Return schema-valid ``(Qty, UP, IT)`` strings for one Item.

        GAEB DA XML 3.3 types: ``Qty`` is ``tgDecimal_11_3`` (3 dp), ``UP``
        is ``tgDecimal_13_3`` (3 dp), ``IT`` is ``tgDecimal_13_2`` (2 dp).
        The line invariant ``IT = round(Qty x UP, 2)`` must hold at the
        EXPORTED precision so a consumer (or a re-import) recomputing
        ``Qty x UP`` lands exactly on the declared ``IT``.

        Strategy: round ``Qty`` to 3 dp first (the value we actually write),
        derive ``UP`` from ``IT / Qty`` at 3 dp, then recompute
        ``IT = round(Qty_3dp x UP_3dp, 2)``. The three returned strings are
        therefore mutually consistent and round-trip to the cent. When
        ``Qty`` is zero/absent we keep the stored unit rate and total (no
        division possible) so no value is invented.
        """
        from decimal import ROUND_HALF_UP, Decimal

        q = _to_dec(qty)
        it_stored = _to_dec(total)
        ur = _to_dec(unit_rate)

        q3 = Decimal("0.001")
        c2 = Decimal("0.01")

        if q is not None and q != 0:
            q_emit = q.quantize(q3, rounding=ROUND_HALF_UP)
            if q_emit != 0 and it_stored is not None:
                up = (it_stored / q_emit).quantize(q3, rounding=ROUND_HALF_UP)
            elif ur is not None:
                up = ur.quantize(q3, rounding=ROUND_HALF_UP)
            else:
                up = Decimal("0.000")
            it = (q_emit * up).quantize(c2, rounding=ROUND_HALF_UP)
            return (str(q_emit), str(up), str(it))

        # No usable quantity → cannot enforce the multiplicative invariant;
        # emit qty 0, the stored unit rate (3 dp) and stored total (2 dp).
        up_fallback = str(ur.quantize(q3, rounding=ROUND_HALF_UP)) if ur is not None else "0.000"
        it_fallback = str(it_stored.quantize(c2, rounding=ROUND_HALF_UP)) if it_stored is not None else "0.00"
        return ("0.000", up_fallback, it_fallback)

    import re as _re

    def _mint_id(prefix: str) -> str:
        """Mint a valid xs:ID (NCName) handle - never the OZ.

        xs:ID forbids a leading digit, so the OZ (which usually starts with a
        digit) can never be an ID. We emit an opaque, unique handle instead;
        the importer reads the OZ from RNoPart, not from @ID.
        """
        return f"{prefix}{uuid.uuid4().hex[:16]}"

    _RNOPART_OK = _re.compile(r"^[A-Za-z0-9_]{1,14}$")

    def _rnopart(segment: str, depth: int) -> str:
        """Coerce one OZ segment into a valid ``tgRNoPart`` token.

        ``tgRNoPart`` is ``(_|[0-9]|[A-Z]|[a-z]){1,14}`` - letters, digits,
        underscore, 1..14 chars, no dots. A dotted OZ is carried per-level
        (one segment per BoQCtgy / Item), so a single segment normally fits.
        Any stray character is replaced with ``_`` and the result truncated;
        an empty segment falls back to a depth-stable placeholder so the
        attribute (which is required) is always present and unique per level.
        """
        seg = (segment or "").strip().replace(".", "_")
        seg = _re.sub(r"[^A-Za-z0-9_]", "_", seg)[:14]
        if not seg:
            seg = f"p{depth}"
        return seg

    def _leaf_segment(ordinal: str, parent_ordinal: str) -> str:
        """Return the leaf OZ segment of ``ordinal`` relative to its parent.

        When ``ordinal`` starts with ``parent_ordinal`` + a dot, the leaf is
        the remainder (so the per-level RNoPart chain re-joins to the
        original dotted OZ on import). Otherwise the last dotted component is
        used as a best effort. Pure-dotted ordinals therefore round-trip; a
        flat ordinal stays intact.
        """
        ordinal = (ordinal or "").strip()
        parent_ordinal = (parent_ordinal or "").strip()
        if parent_ordinal and ordinal.startswith(parent_ordinal + "."):
            return ordinal[len(parent_ordinal) + 1 :]
        if "." in ordinal and not parent_ordinal:
            # Top-level item with a dotted ordinal and no section parent:
            # keep the whole ordinal as the segment so it is not silently
            # split (RNoPart allows no dots, so collapse them to underscore
            # via _rnopart, preserving uniqueness).
            return ordinal
        return ordinal.rsplit(".", 1)[-1] if "." in ordinal else ordinal

    def _set_ml_text(parent: ET.Element, tag: str, text: str) -> ET.Element:
        """Append a ``tgMLText`` element (``<tag><p><span>text</span></p>``).

        Used for ``LblTx`` (category label). The schema models multi-line
        text as ``p`` paragraphs of ``span`` runs - a bare text child is not
        valid, so we always wrap.
        """
        el = ET.SubElement(parent, tag)
        for line in (text or "").split("\n"):
            p = ET.SubElement(el, "p")
            span = ET.SubElement(p, "span")
            span.text = line
        if not (text or "").strip():
            # Guarantee at least one empty <p><span/> so the element is well
            # formed even for a blank label.
            if len(el) == 0:
                p = ET.SubElement(el, "p")
                ET.SubElement(p, "span")
        return el

    def _set_description(item: ET.Element, text: str) -> None:
        """Append a schema-valid ``Description`` block to an Item / MarkupItem.

        ``Description / CompleteText / DetailTxt``. In X83 the ``DetailTxt``
        carries the long text as ``Text`` (``tgFTextTC``: ``p`` of ``span``),
        one paragraph per source line. In X84 the schema restricts
        ``DetailTxt`` to ``TextComplement`` only (the long text lives in the
        paired X83), so we emit an empty ``DetailTxt`` - valid, and the
        priced phase intentionally does not restate the specification text.
        """
        desc = ET.SubElement(item, "Description")
        complete = ET.SubElement(desc, "CompleteText")
        detail = ET.SubElement(complete, "DetailTxt")
        if is_priced:
            return
        text_el = ET.SubElement(detail, "Text")
        for line in (text or "").split("\n"):
            p = ET.SubElement(text_el, "p")
            span = ET.SubElement(p, "span")
            span.text = line

    def _gaeb_unit(unit: str) -> str:
        """Convert internal unit to GAEB-compatible unit code.

        Falls back to the raw input when no mapping exists - preserves
        user-custom units instead of silently dropping them.
        """
        return to_gaeb_unit_code(unit)

    def _unit_was_invented(pos: Any) -> bool:
        """True when this row's unit was guessed at import, not read from a file.

        A GAEB import records the source's own ``<QU>`` in
        ``metadata['gaeb_unit_original']``, writing the empty string when the
        file stated nothing - which an X84 item always does, since the unit
        lives on the paired X83. The importer then guesses a unit so the row
        can be stored at all, and that guess is indistinguishable from a
        stated unit everywhere downstream. Writing it into an outgoing file
        would turn our guess into somebody else's fact, so a row whose
        original was empty is exported with no ``QU`` at all, which is what
        the source actually said.

        The distinction is membership, not truthiness, and an absent key is
        not a claim about where the row came from. It says only that no file
        statement stands behind the unit this row carries now, which happens
        two ways: nothing was ever imported (manual entry, Excel, an older
        row), or a GAEB row was imported and somebody has since changed the
        unit to a different one, at which point ``update_position`` retires
        the recorded ``<QU>`` because it no longer describes the value being
        exported. Re-submitting the same unit changes nothing and keeps the
        claim. Both shapes export their unit, which is right for both, and
        row origin is carried by ``Position.source`` rather than by this key.
        Testing with ``.get()`` would conflate absent with empty and start
        stripping the unit from every hand-built BOQ we export.
        """
        meta = getattr(pos, "metadata_", None)
        if not isinstance(meta, dict):
            meta = getattr(pos, "metadata", None)
        if not isinstance(meta, dict) or "gaeb_unit_original" not in meta:
            return False
        return not str(meta["gaeb_unit_original"] or "").strip()

    # ── X84 Nebenangebot (alternate-bid) rationale ─────────────────────────
    # The GAEB 3.3 schema has no <BoQBkUp>/<Recommendation> elements - the
    # previous code invented them, which fails XSD validation and silently
    # drops the data on any conformant re-import. A plain X84 is a
    # Hauptangebot (Angebotsabgabe per GAEB DA84) and carries NO alternate
    # markers; only an explicit ``bid_type="alternate"`` writes the rationale
    # of flagged positions, as a schema-valid <BidComm> (Bieter Kommentar) -
    # the element the X84 Item provides for bidder-side remarks, so the
    # information survives a round-trip in a real GAEB field.
    is_alternate_bid = is_priced and bid_type == "alternate"

    def _alt_rationale_lines(pos: Any) -> list[str]:
        meta = getattr(pos, "metadata", None) or {}
        if not isinstance(meta, dict):
            return []
        reason = str(meta.get("alt_markup_reason") or "").strip()
        parent_ref = str(meta.get("alt_parent_ref") or "").strip()
        lines: list[str] = []
        if parent_ref:
            lines.append(f"Nebenangebot zu Position {parent_ref}")
        if reason:
            lines.append(reason)
        return lines

    def _emit_item(parent_list: ET.Element, pos: Any, parent_ordinal: str) -> None:
        """Write one schema-valid ``Item`` into an ``Itemlist``.

        Phase-correct element set:
        - X83 (unpriced): ``Qty``, ``QU``, ``Description`` (UP/IT are
          forbidden by the X83 schema - it is the tender request).
        - X84 (priced): ``Qty``, ``UP``, ``IT``, ``Description`` (the X84
          schema drops ``QU`` from the Item - the unit comes from the paired
          X83 - so we omit it).

        The OZ leaf goes in ``@RNoPart``; ``@ID`` is an opaque xs:ID handle.
        """
        leaf = _leaf_segment(str(getattr(pos, "ordinal", "") or ""), parent_ordinal)
        item = ET.SubElement(
            parent_list,
            "Item",
            ID=_mint_id("oeItem"),
            RNoPart=_rnopart(leaf, 9),
        )
        qty_s, up_s, it_s = _gaeb_line_prices(pos.quantity, pos.unit_rate, pos.total)
        ET.SubElement(item, "Qty").text = qty_s
        if is_priced:
            ET.SubElement(item, "UP").text = up_s
            ET.SubElement(item, "IT").text = it_s
        elif not _unit_was_invented(pos):
            ET.SubElement(item, "QU").text = _gaeb_unit(pos.unit)[:4]
        _set_description(item, str(getattr(pos, "description", "") or ""))
        # Schema order: BidComm follows Description in the X84 Item.
        if is_alternate_bid:
            rationale = _alt_rationale_lines(pos)
            if rationale:
                _set_ml_text(item, "BidComm", "\n".join(rationale))

    def _emit_markup_item(parent_list: ET.Element, m: Any, idx: int, base: Decimal) -> None:
        """Write one priced ``MarkupItem`` (Zuschlagsposition) into an Itemlist.

        Order per ``tgMarkupItem`` (X84): ITMarkup (base), Markup (percent),
        IT (amount), Description. Carries the surcharge money so it is never
        silently lost on export (the FA "silent money loss on export"
        finding).

        ``base`` is the REAL base this markup was computed on, supplied by the
        caller per the markup's ``apply_to`` (direct cost only, or direct cost
        plus preceding markups for cumulative/subtotal lines). Emitting
        ``direct_cost`` for every markup misrepresented a tax-on-subtotal line
        so a GAEB import -> export round-trip no longer reproduced the file
        (the markup base fidelity finding); the per-markup base fixes that.
        """
        from decimal import ROUND_HALF_UP

        mk = ET.SubElement(
            parent_list,
            "MarkupItem",
            ID=_mint_id("oeMarkup"),
            RNoPart=_rnopart(f"Z{idx}", 9),
        )
        ET.SubElement(mk, "ITMarkup").text = _fmt_price(base)
        pct = getattr(m, "percentage", 0) or 0
        if pct:
            pct_dec = _to_dec(pct)
            ET.SubElement(mk, "Markup").text = str(
                pct_dec.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP) if pct_dec is not None else Decimal("0")
            )
        ET.SubElement(mk, "IT").text = _fmt_price(getattr(m, "amount", 0))
        _set_description(mk, str(getattr(m, "name", "") or "Markup"))

    def _markup_base_for(m: Any, running_subtotal: Decimal) -> Decimal:
        """Resolve a markup's real base, mirroring ``_calculate_markup_amounts``.

        ``cumulative`` / ``subtotal`` markups base on direct cost plus the sum
        of preceding markup amounts (``running_subtotal`` already carries
        ``direct_cost`` as its seed); ``direct_cost`` markups base on the
        direct-cost subtotal alone.
        """
        apply_to = str(getattr(m, "apply_to", "") or "direct_cost").lower()
        direct = _to_dec(boq_data.direct_cost) or Decimal("0")
        if apply_to in ("cumulative", "subtotal"):
            return running_subtotal
        return direct

    def _emit_category_totals(ctgy: ET.Element, subtotal: Any) -> None:
        """Append the per-category ``Totals`` (REQUIRED by the X84 BoQCtgy)."""
        sec_totals = ET.SubElement(ctgy, "Totals")
        ET.SubElement(sec_totals, "Total").text = _fmt_price(subtotal)

    active_markups = [m for m in boq_data.markups if getattr(m, "is_active", True)]

    # ── Body layout. ``tgBoQBody`` is a CHOICE: a BoQBody holds EITHER a list
    # of categories (BoQCtgy) OR a single Itemlist - never both. So when the
    # LV has sections we keep the root a pure category list and route ungrouped
    # positions / markups into their own categories; when it is flat we use a
    # single root Itemlist.
    use_categories = bool(boq_data.sections)

    if use_categories:
        # Sections → BoQCtgy (nested BoQBody / Itemlist). X84 BoQCtgy has no
        # LblTx (label only exists in X83) but REQUIRES a Totals child.
        for section in boq_data.sections:
            sec_ordinal = str(getattr(section, "ordinal", "") or "")
            ctgy = ET.SubElement(
                boq_body,
                "BoQCtgy",
                ID=_mint_id("oeCtgy"),
                RNoPart=_rnopart(_leaf_segment(sec_ordinal, ""), 0),
            )
            if not is_priced:
                _set_ml_text(ctgy, "LblTx", section.description or sec_ordinal)
            ctgy_body = ET.SubElement(ctgy, "BoQBody")
            if section.positions:
                itemlist = ET.SubElement(ctgy_body, "Itemlist")
                for pos in section.positions:
                    _emit_item(itemlist, pos, sec_ordinal)
            if is_priced:
                subtotal = _to_dec(getattr(section, "subtotal", None))
                if subtotal is None:
                    subtotal = sum(
                        (_to_dec(getattr(p, "total", 0)) or Decimal("0") for p in section.positions),
                        Decimal("0"),
                    )
                _emit_category_totals(ctgy, subtotal)

        # Ungrouped positions → their own category (so the root stays a pure
        # category list). Kept distinct from sections; no label needed.
        if boq_data.positions:
            ung = ET.SubElement(boq_body, "BoQCtgy", ID=_mint_id("oeCtgy"), RNoPart=_rnopart("U", 0))
            if not is_priced:
                _set_ml_text(ung, "LblTx", "Ungrouped Positions")
            ung_body = ET.SubElement(ung, "BoQBody")
            ung_list = ET.SubElement(ung_body, "Itemlist")
            for pos in boq_data.positions:
                _emit_item(ung_list, pos, "")
            if is_priced:
                ung_sub = sum(
                    (_to_dec(getattr(p, "total", 0)) or Decimal("0") for p in boq_data.positions),
                    Decimal("0"),
                )
                _emit_category_totals(ung, ung_sub)

        # Markups → their own category (priced phase only).
        if is_priced and active_markups:
            mk_ctgy = ET.SubElement(boq_body, "BoQCtgy", ID=_mint_id("oeCtgy"), RNoPart=_rnopart("Z", 0))
            mk_body = ET.SubElement(mk_ctgy, "BoQBody")
            mk_list = ET.SubElement(mk_body, "Itemlist")
            running_subtotal = _to_dec(boq_data.direct_cost) or Decimal("0")
            for idx, m in enumerate(active_markups, start=1):
                base = _markup_base_for(m, running_subtotal)
                _emit_markup_item(mk_list, m, idx, base)
                running_subtotal += _to_dec(getattr(m, "amount", 0)) or Decimal("0")
            mk_total = sum(
                (_to_dec(getattr(m, "amount", 0)) or Decimal("0") for m in active_markups),
                Decimal("0"),
            )
            _emit_category_totals(mk_ctgy, mk_total)
    else:
        # Flat LV: a single root Itemlist holding the items, then any priced
        # MarkupItems (both are valid Itemlist children).
        root_itemlist = ET.SubElement(boq_body, "Itemlist")
        for pos in boq_data.positions:
            _emit_item(root_itemlist, pos, "")
        if is_priced and active_markups:
            running_subtotal = _to_dec(boq_data.direct_cost) or Decimal("0")
            for idx, m in enumerate(active_markups, start=1):
                base = _markup_base_for(m, running_subtotal)
                _emit_markup_item(root_itemlist, m, idx, base)
                running_subtotal += _to_dec(getattr(m, "amount", 0)) or Decimal("0")

    # ── BoQInfo / Totals (reconciliation), priced phase only ───────────────
    # The X84 schema places <Totals> as the last child of <BoQInfo> (the X83
    # schema forbids it - the request is unpriced). Total = sum of item ITs
    # (direct cost); TotalNet = the same total with the tax taken back out.
    #
    # TotalNet used to carry ``net_total`` unchanged, and this comment called
    # that "the markup-inclusive net total" as though it were a choice. It is
    # not one. ``net_total`` is the direct cost plus every active markup, and a
    # VAT line is one markup among the others, so the figure is tax-inclusive:
    # the field docstring in schemas.py says so, the editor screen says so by
    # computing its own Net Total with the tax markups filtered out, and
    # 906bd78cc already took the tax back out of the PDF exports for exactly
    # this reason. GAEB is a German exchange format, Netto there excludes VAT,
    # so a reader who trusted the label read a bill short by the whole tax.
    # This is that same decision applied to the site the PDF fix did not reach,
    # through the same helper rather than a second copy of the arithmetic,
    # because it was two copies that disagreed which produced the defect.
    if is_priced:
        from app.modules.boq.pdf_export import _tax_split

        _, _, subtotal_excluding_tax, _ = _tax_split(boq_data)
        totals_el = ET.SubElement(boq_info, "Totals")
        ET.SubElement(totals_el, "Total").text = _fmt_price(boq_data.direct_cost)
        ET.SubElement(totals_el, "TotalNet").text = _fmt_price(subtotal_excluding_tax)

    # ── Serialize to XML string ───────────────────────────────────────────
    # The provenance line is an XML COMMENT - every conformant parser (and
    # our own defusedxml import path, and the XSD validator) discards it, so
    # it never reaches the data model or breaks validation; it only travels
    # with the file at rest.
    xml_declaration = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml_provenance = f"<!-- TenderOps ERP · DataDrivenConstruction · {_xtok_gaeb} -->\n"
    xml_body = ET.tostring(gaeb, encoding="unicode", xml_declaration=False)
    return xml_declaration + xml_provenance + xml_body


# ── Import (CSV / Excel) ──────────────────────────────────────────────────────

logger = logging.getLogger(__name__)

# Column headers are read through the Excel importer's language-tagged table
# (``importers/excel.py``), so the legacy ``/import/excel/`` and the smart
# import's direct path read the same headers ``/import/auto/`` does. This file
# used to keep its own English and German list, so a bill headed in any other
# language imported through ``/import/auto/`` and was refused here.


def _detect_file_format(content_head: bytes) -> Literal["xlsx", "csv", "parquet", "unknown"]:
    """Identify an upload by its magic bytes (BUG-UPLOAD01).

    File extensions are attacker-controlled - a ``.exe`` renamed to ``.xlsx``
    would otherwise be handed to ``openpyxl`` (best case: a parse exception;
    worst case: the bytes get persisted alongside trusted attachments).
    Stdlib only - uses the existing ``app.core.file_signature.detect`` for
    container types and a UTF-8 round-trip to confirm CSV is readable text.

    Returns one of: ``"xlsx"``, ``"csv"``, ``"parquet"``, ``"unknown"``.
    """
    if not content_head:
        return "unknown"
    sig = detect_signature(content_head)
    # XLSX is an OOXML zip: starts with the standard PK\x03\x04 local-file
    # header. ``file_signature.detect`` returns ``"zip"`` for any zip
    # container; we treat that as XLSX here because it's the only zip
    # format the BOQ importer accepts.
    if sig == "zip":
        return "xlsx"
    # Apache Parquet files begin (and end) with the ``PAR1`` magic.
    if content_head[:4] == b"PAR1":
        return "parquet"
    # CSV has no magic - fall back to "is this valid UTF-8 / UTF-8-BOM /
    # latin-1 text?". Reject anything that contains a NUL byte (binary
    # garbage) or fails every common text codec. A short head is enough:
    # a 512-byte sample misclassifies astoundingly rarely on real CSVs.
    if b"\x00" in content_head:
        return "unknown"
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            decoded = content_head.decode(encoding)
        except UnicodeDecodeError:
            continue
        # A CSV header row usually contains at least one ASCII separator
        # (``,;\t|``) within the first kilobyte. A pure binary blob that
        # happens to decode as latin-1 would lack any of those.
        if any(sep in decoded for sep in (",", ";", "\t", "|", "\n")):
            return "csv"
    return "unknown"


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Parse a value to float, returning *default* on failure.

    Handles strings with comma decimal separators (e.g. "1.234,56" → 1234.56).
    """
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return default
    # Handle European-style numbers: "1.234,56" → "1234.56"
    if "," in text and "." in text:
        # Determine which is the decimal separator (last one wins)
        last_comma = text.rfind(",")
        last_dot = text.rfind(".")
        if last_comma > last_dot:
            # Comma is decimal separator: "1.234,56"
            text = text.replace(".", "").replace(",", ".")
        else:
            # Dot is decimal separator: "1,234.56"
            text = text.replace(",", "")
    elif "," in text:
        # Only commas - assume comma is decimal separator: "234,56"
        text = text.replace(",", ".")
    try:
        return float(text)
    except (ValueError, TypeError):
        return default


def _parse_numeric_cell(value: Any) -> tuple[float | None, str | None]:
    """Strict numeric parse for BOQ import (BUG-IMPORT02).

    Returns ``(parsed, error)``. ``error`` is ``None`` on success.
    Empty / ``None`` cells parse to ``0.0`` (the column was simply blank);
    non-empty strings that cannot be coerced surface a row-numbered error
    so callers can return a 400 with row + offending text rather than
    silently zero-filling and crashing later in the rollup.
    """
    if value is None:
        return 0.0, None
    if isinstance(value, bool):
        # ``bool`` is an ``int`` subclass - explicitly reject so True/False
        # is not silently accepted as 1/0 in a numeric column.
        return None, f"expected a number, got boolean {value!r}"
    if isinstance(value, (int, float)):
        return float(value), None
    text = str(value).strip()
    if not text:
        return 0.0, None
    parsed = _safe_float(text, default=float("nan"))
    if parsed != parsed:  # NaN check - ``_safe_float`` returns NaN on miss
        return None, f"expected a number, got {text!r}"
    return parsed, None


# ── Round-trip apply (GitHub #360) ────────────────────────────────────────────
#
# Shared by every spreadsheet import path (legacy /import/excel/ and the
# /import/auto/ dispatcher). The pure create/update/delete DECISION lives in
# ``app.modules.boq.roundtrip.diff_import_rows``; the helpers below only turn
# a validated row dict into a service call and enforce the safety rules:
#
#   * a row updates an existing position ONLY when its id belongs to THIS BOQ
#     (the id universe is built solely from ``get_boq_with_positions(boq_id)``);
#   * an update touches ONLY the human-facing columns the flat sheet faithfully
#     round-trips (description / unit / ordinal / quantity / unit_rate) and
#     preserves classification, metadata (resources / variants / custom fields),
#     parent_id and sort_order - so a re-import can never silently corrupt them;
#   * missing positions are deleted ONLY when the caller opts in.


def _dec4(value: Any) -> Decimal | None:
    """Quantise a numeric-ish value to 4 dp (the storage precision) so a
    re-imported cell compares equal to the stored value; ``None`` if it
    cannot be parsed."""
    try:
        return Decimal(str(value).strip() or "0").quantize(Decimal("0.0001"))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _prepared_row_to_create(
    boq_id: uuid.UUID,
    pr: Mapping[str, Any],
    parent_id: uuid.UUID | None = None,
) -> PositionCreate:
    """Map a validated round-trip row to a ``PositionCreate`` (new position).

    ``parent_id`` carries the section link resolved by the create loop -
    without it every imported row landed flat (parent NULL), so an imported
    GAEB LV kept its section rows but they had zero children and every real
    item fell into the ungrouped bucket.
    """
    return PositionCreate(
        boq_id=boq_id,
        parent_id=parent_id,
        ordinal=pr["ordinal"],
        description=pr.get("description", "") or "",
        unit=pr["unit"],
        quantity=float(pr.get("quantity", 0.0) or 0.0),
        unit_rate=Decimal(str(pr.get("unit_rate", 0) or 0)),
        classification=pr.get("classification") or {},
        source=pr.get("source", "excel_import"),
        metadata=dict(pr.get("metadata") or {}),
    )


# Sentinel distinguishing "row carries no section signal at all" (flat Excel /
# BC3 sheets) from "row explicitly says it is top-level" (a GAEB item outside
# any BoQCtgy carries ``gaeb_section: ""``).
_NO_SECTION_SIGNAL: Any = object()


def _resolve_import_parent(
    pr: Mapping[str, Any],
    section_id_by_ordinal: Mapping[str, uuid.UUID],
    last_section_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """Pick the parent for a freshly imported row from the sections before it.

    Importers emit hierarchy top-down (a section row precedes its children),
    so by the time a row is created every ancestor it can name already has an
    id. Three rules, most explicit first:

    * a SECTION nests under the deepest previously created section whose
      dotted ordinal is a proper prefix of its own ("01.02" under "01");
      no such ancestor means top-level;
    * an ITEM that names its enclosing section (the GAEB importer stamps
      ``gaeb_section`` into metadata/classification) attaches to that
      section's row; an explicitly empty name means top-level;
    * an ITEM with no signal at all (flat Excel / BC3 sheets) attaches to
      the nearest section row above it - exactly how the sheet reads. With
      no section rows in the upload this stays ``None``, so flat imports
      keep their historic behaviour.
    """
    if pr.get("is_section"):
        parts = [p for p in str(pr.get("ordinal") or "").strip().split(".") if p]
        for cut in range(len(parts) - 1, 0, -1):
            parent = section_id_by_ordinal.get(".".join(parts[:cut]))
            if parent is not None:
                return parent
        return None

    meta = pr.get("metadata") or {}
    cls = pr.get("classification") or {}
    explicit = meta.get("gaeb_section", cls.get("gaeb_section", _NO_SECTION_SIGNAL))
    if explicit is not _NO_SECTION_SIGNAL:
        key = str(explicit or "").strip()
        return section_id_by_ordinal.get(key) if key else None
    return last_section_id


def _prepared_row_to_update(pr: Mapping[str, Any], stored: Any) -> PositionUpdate | None:
    """Build a partial update carrying ONLY the changed human-facing fields.

    Returns ``None`` when nothing the sheet carries actually changed, so a
    re-import of an unedited export is idempotent (no version bump / audit
    noise). Classification, metadata, parent_id and sort_order are never
    written here - the flat sheet does not round-trip them losslessly, so
    preserving the stored values is the only safe choice.
    """
    changed: dict[str, Any] = {}

    new_desc = (pr.get("description") or "").strip()
    if stored is None or new_desc != ((getattr(stored, "description", "") or "").strip()):
        changed["description"] = new_desc

    new_unit = (pr.get("unit") or "").strip()
    if new_unit and (stored is None or new_unit.lower() != (getattr(stored, "unit", "") or "").strip().lower()):
        changed["unit"] = new_unit

    new_ordinal = (pr.get("ordinal") or "").strip()
    if new_ordinal and (stored is None or new_ordinal != ((getattr(stored, "ordinal", "") or "").strip())):
        changed["ordinal"] = new_ordinal

    new_qty = _dec4(pr.get("quantity", 0.0))
    if new_qty is not None and (stored is None or new_qty != _dec4(getattr(stored, "quantity", 0))):
        changed["quantity"] = float(new_qty)

    new_rate = _dec4(pr.get("unit_rate", 0))
    if new_rate is not None and (stored is None or new_rate != _dec4(getattr(stored, "unit_rate", 0))):
        changed["unit_rate"] = Decimal(str(new_rate))

    # A rig export carries its rate provenance in the sheet's `source`
    # column ('gaudi_norm'/'precedent_recipe'/ai_*). Re-importing such a
    # rate must not mint an OPR-* corpus row - the number was machine-
    # derived, not operator-stated (this is how decimal 'operator' prices
    # appeared in oe_costs_item). Person-side sources stay untouched.
    if "unit_rate" in changed:
        from app.modules.boq.service import _MACHINE_RATE_SOURCES

        sheet_source = str(pr.get("source") or "")
        if sheet_source in _MACHINE_RATE_SOURCES:
            changed["source"] = sheet_source

    if not changed:
        return None
    return PositionUpdate(**changed)


async def _apply_boq_roundtrip(
    boq_id: uuid.UUID,
    prepared_rows: list[dict[str, Any]],
    *,
    service: BOQService,
    delete_missing: bool = False,
    actor_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Apply validated import rows to a BOQ using the round-trip differ.

    ``prepared_rows`` items are dicts with keys ``row_index``,
    ``position_id`` (raw id cell or ``None``), ``ordinal``, ``description``,
    ``unit``, ``quantity`` (float), ``unit_rate`` (float), ``classification``
    (dict), ``metadata`` (dict) and ``source``.

    Returns a summary dict: ``created``, ``updated``, ``unchanged``,
    ``deleted``, ``would_delete``, ``round_trip``, ``problems`` and
    ``apply_errors``.
    """
    # The id universe is scoped to THIS BOQ only - the structural guarantee
    # that a foreign id can never be honoured as an update.
    existing = await service.get_boq_with_positions(boq_id)
    stored_by_id: dict[str, Any] = {str(p.id): p for p in existing.positions}

    rt_rows = [
        RoundTripRow(
            row_index=int(pr.get("row_index", 0) or 0),
            position_id=pr.get("position_id"),
            payload=pr,
        )
        for pr in prepared_rows
    ]
    # Round-trip is "active" only when the sheet actually carries at least one
    # Position ID. This gate is a safety floor: without it, a delete_missing
    # request against a sheet that has NO id column would treat EVERY existing
    # position as "missing" and wipe the BOQ. Deletes (and the would_delete
    # report) therefore require a genuine round-trip - a plain no-id append can
    # never remove anything.
    round_trip = any(normalise_id(pr.get("position_id")) for pr in prepared_rows)
    effective_delete = delete_missing and round_trip
    plan = diff_import_rows(rt_rows, stored_by_id.keys(), delete_missing=effective_delete)

    apply_errors: list[dict[str, Any]] = []
    created = 0
    updated = 0
    unchanged = 0
    deleted = 0

    # Deletes first: frees any ordinal a following rename / insert wants to
    # reuse. Sections with children raise 409 (cascade off) - caught + skipped
    # so an opt-in delete never silently orphans a still-present child.
    for pid in plan.deletes:
        try:
            await service.delete_position(uuid.UUID(pid))
            deleted += 1
        except HTTPException as exc:
            apply_errors.append({"position_id": pid, "error": f"delete skipped: {exc.detail}"})
        except Exception as exc:  # noqa: BLE001 - never abort a partial import
            apply_errors.append({"position_id": pid, "error": f"delete skipped: {exc}"})

    for action in plan.updates:
        pid = action.position_id or ""
        stored = stored_by_id.get(pid)
        try:
            update = _prepared_row_to_update(action.row.payload, stored)
            if update is None:
                unchanged += 1
                continue
            await service.update_position(uuid.UUID(pid), update, actor_id=actor_id)
            updated += 1
        except HTTPException as exc:
            apply_errors.append({"row": action.row.row_index, "position_id": pid, "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001 - surface, never abort
            apply_errors.append({"row": action.row.row_index, "position_id": pid, "error": str(exc)})

    # Section identity threading: ``plan.creates`` preserves document order
    # and importers emit a section row before its children, so each created
    # section is remembered by ordinal and every following row can resolve
    # its parent (see ``_resolve_import_parent``). Without this the entire
    # imported hierarchy flattened to parent_id NULL.
    section_id_by_ordinal: dict[str, uuid.UUID] = {}
    last_section_id: uuid.UUID | None = None

    # Creates go through ``bulk_add_positions`` in document order. Section
    # ids are pre-assigned at buffer time, so a child naming a still-
    # buffered section resolves its parent immediately - no mid-buffer
    # flush per section boundary (measured: interleaved files produced
    # ~6s micro-chunks, ~10 guard queries each). ``pending_tree`` hands the
    # validator the not-yet-inserted ancestry so the depth cap still runs.
    # A rejected batch falls back to per-row creates so ``apply_errors``
    # keeps its row-level granularity; ids stay stable because
    # ``add_position`` honours ``data.id``.
    pending: list[tuple[Any, Any]] = []
    pending_tree: dict[uuid.UUID, uuid.UUID | None] = {}

    for _action_idx, action in enumerate(plan.creates):
        # Same cooperative-timeslice contract as the bulk write loop: a
        # thousand pydantic PositionCreate builds is seconds of CPU where
        # the loop never gets a tick to answer any other request.
        if _action_idx and _action_idx % 32 == 0:
            await asyncio.sleep(0)
        row_payload = action.row.payload
        parent_id = _resolve_import_parent(row_payload, section_id_by_ordinal, last_section_id)
        try:
            pc = _prepared_row_to_create(boq_id, row_payload, parent_id=parent_id)
        except Exception as exc:  # noqa: BLE001 - surface, never abort
            apply_errors.append({"row": action.row.row_index, "error": str(exc)})
            continue
        pc.id = uuid.uuid4()
        pending_tree[pc.id] = parent_id
        pending.append((action, pc))
        if row_payload.get("is_section"):
            _ordinal_key = str(row_payload.get("ordinal") or "").strip()
            if _ordinal_key:
                section_id_by_ordinal[_ordinal_key] = pc.id
            last_section_id = pc.id
    # One batch, pending ancestry supplied so buffered parents validate.
    if pending:
        batch = pending[:]
        pending.clear()
        try:
            created_rows = await service.bulk_add_positions(
                boq_id, [pc for _, pc in batch], pending_tree=pending_tree,
            )
            created += len(batch)
        except Exception:  # noqa: BLE001 - re-try per row for error detail
            logger.debug("Bulk import batch fell back to per-row creates", exc_info=True)
            pending_tree.clear()
            for action, pc in batch:
                try:
                    await service.add_position(pc)
                    created += 1
                except HTTPException as exc:
                    apply_errors.append({"row": action.row.row_index, "error": str(exc.detail)})
                except Exception as exc:  # noqa: BLE001 - surface, never abort
                    apply_errors.append({"row": action.row.row_index, "error": str(exc)})

    return {
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "deleted": deleted,
        # Only meaningful for a genuine round-trip; a no-id append reports 0
        # (its existing positions are not "missing", there is just no identity
        # column to diff them against).
        "would_delete": len(plan.would_delete) if round_trip else 0,
        "round_trip": round_trip,
        "problems": plan.problems,
        "apply_errors": apply_errors,
    }


@router.post(
    "/boqs/{boq_id}/import/excel/",
    summary="Import positions from Excel/CSV (deprecated - use /import/auto/)",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def import_boq_excel(
    boq_id: uuid.UUID,
    response: Response,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    file: UploadFile = File(..., description="Excel (.xlsx) or CSV (.csv) file"),
    service: BOQService = Depends(_get_service),
    delete_missing: bool = Query(
        False,
        description=(
            "Round-trip delete (GitHub #360). When true, positions that "
            "currently exist in the BOQ but are absent from the uploaded "
            "sheet are DELETED. Off by default - the response always reports "
            "how many WOULD be deleted so nothing is ever removed silently."
        ),
    ),
) -> dict[str, Any]:
    """Import BOQ positions from an Excel or CSV file (round-trip aware).

    .. deprecated::
        Epic I5 - clients should call ``POST /import/auto/`` and let
        the dispatcher pick the importer. This route remains supported
        for backwards compatibility but emits a ``Deprecation: true``
        response header.

    Accepts a multipart file upload. The file must be .xlsx or .csv.

    Expected columns (all optional except Description):
    - **Position ID** - the stable UUID an export stamps. A row carrying an
      id that belongs to THIS BOQ UPDATES that position in place; a blank id
      CREATES a new position (GitHub #360 round-trip fidelity).
    - **Pos / Position / Ordinal / Nr.** - position ordinal number
    - **Description / Beschreibung / Text** - description (required)
    - **Unit / Einheit / ME** - unit of measurement
    - **Quantity / Qty / Menge** - quantity
    - **Unit Rate / Rate / EP / Einheitspreis** - unit rate
    - **Total** (ignored - auto-calculated from quantity x rate)
    - **Classification / DIN 276 / KG / NRM / Code** - classification code

    Returns:
        Summary with counts of created / updated / skipped / deleted (and
        ``would_delete``), plus per-row errors, warnings and round-trip
        problems.
    """
    # Epic I5: deprecation signal - clients should migrate to /import/auto/.
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = '</api/v1/boq/boqs/{boq_id}/import/auto/>; rel="successor-version"'
    response.headers["Sunset"] = "Wed, 31 Dec 2026 23:59:59 GMT"

    # Verify BOQ exists AND the caller owns its project (IDOR guard).
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    # Refuse a locked bill up front with the lock's own 409. Past this point
    # every row write is caught and collected per row, so a lock found there
    # came back as a row error (or a 200 with nothing imported) instead.
    await service._ensure_boq_writable(boq_id)

    # Validate file type
    filename = (file.filename or "").lower()
    if not filename.endswith((".xlsx", ".csv")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file type. Please upload an Excel (.xlsx) or CSV (.csv) file.",
        )

    # Read file content
    content = await file.read()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )

    # BUG-UPLOAD01: validate the actual file content, not just the
    # extension. A .exe renamed to .xlsx would otherwise be handed to
    # openpyxl (parse-time crash, but the bytes still hit our buffers and
    # logs first). Stdlib magic-byte sniff against an explicit allow-list.
    detected = _detect_file_format(content[:4096])
    expected = "xlsx" if filename.endswith(".xlsx") else "csv"
    if detected != expected:
        # Special-case: a CSV uploaded with a .xlsx extension (or vice
        # versa) is a user error, not an attack. Reject with a clear hint
        # rather than the generic "format mismatch" string. Anything that
        # detects as ``unknown`` is treated as suspicious.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"File content does not match its extension. Detected "
                f"{detected!r}, expected {expected!r}. "
                "Please upload a real .xlsx or .csv file."
            ),
        )

    # Zip-bomb guard: reject .xlsx whose uncompressed sheets exceed 50 MB.
    reject_if_xlsx_bomb(content)

    # BUG-PERF01: openpyxl's ``load_workbook`` and ``csv.reader`` are
    # synchronous and can spend seconds on a 10K-row import. Running them
    # on the event-loop thread starves every concurrent request. Defer to
    # the default thread executor so the loop stays responsive.
    import_meta: dict[str, Any] = {}
    try:
        if filename.endswith(".xlsx"):
            rows, import_meta = await asyncio.to_thread(_parse_rows_from_excel, content)
        else:
            rows = await asyncio.to_thread(_parse_rows_from_csv, content)
    except ValueError as exc:
        # ValueError covers the curated parse errors raised by our
        # ``_parse_rows_from_*`` helpers (missing header row, undecodable
        # text). Surface the message - it's already user-safe.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not parse file: {exc}",
        )
    except (zipfile.BadZipFile, KeyError) as exc:
        # BUG-UPLOAD02: openpyxl raises ``BadZipFile`` (zip header
        # corruption) and ``KeyError`` (missing sheet xml entries) on
        # malformed xlsx. Without this catch the request returns 500 with
        # a full traceback - a footgun for log-exposed deployments.
        logger.warning("Malformed xlsx upload (%s): %s", type(exc).__name__, exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not parse file: the xlsx archive is corrupt or truncated.",
        )
    except Exception as exc:
        # BUG-UPLOAD02: log the full traceback for ops, return a sanitised
        # message to the client. ``_log.exception`` honours structlog's
        # processor chain when configured.
        logger.exception("Unexpected error parsing import file: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not parse file: unexpected format error.",
        )

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No data rows found in file. Check that the header row names the columns.",
        )

    # Validate + normalise each row into a "prepared" dict; persistence is
    # deferred to the round-trip apply step (GitHub #360) so a row carrying a
    # known Position ID updates in place instead of duplicating.
    skipped = 0
    errors: list[dict[str, Any]] = []
    warnings_list: list[dict[str, Any]] = []
    prepared: list[dict[str, Any]] = []
    auto_ordinal = 1

    # Pre-compute a robust median unit-rate across the import set so we can
    # emit a "far above benchmark" warning on outliers (ENH-090). Absent a
    # reference catalog we use the imported file itself as its own baseline.
    _rate_samples: list[float] = []
    for _r in rows:
        try:
            v = _safe_float(_r.get("unit_rate"), default=0.0)
            if v > 0:
                _rate_samples.append(v)
        except Exception:
            pass
    _rate_samples.sort()
    _median_rate = _rate_samples[len(_rate_samples) // 2] if _rate_samples else 0.0

    # Section totals, tax lines and the recap page are not work: leave them
    # out and say so, instead of importing each one as an empty section.
    kept_rows, summary_rows = partition_summary_rows(rows, row_numbers=import_meta.get("row_numbers"))
    skipped += len(summary_rows)
    warnings_list.extend(summary_row_warning(report) for report in summary_rows)

    for row_idx, row in kept_rows:  # the sheet's own row numbers when it is an xlsx
        try:
            description = str(row.get("description", "")).strip()

            # Skip rows without a description (likely empty or total rows)
            if not description:
                skipped += 1
                continue

            # Skip rows that look like summary/total rows
            desc_lower = description.lower()
            if desc_lower in (
                "grand total",
                "total",
                "summe",
                "gesamt",
                "gesamtsumme",
                "subtotal",
                "zwischensumme",
                # Export artifacts of our own workbook - never re-import them
                # as positions on a round-trip (GitHub #360).
                "direct cost",
                "cost summary",
                "net total",
                "gross total",
            ):
                skipped += 1
                continue

            # Skip pure subtotal rows (exported with "Subtotal: <ord> <desc>")
            if desc_lower.startswith("subtotal:") or desc_lower.startswith("zwischensumme:"):
                skipped += 1
                continue

            # Round-trip identity: the stable Position ID an export stamped.
            raw_position_id = row.get("position_id")

            # Build ordinal: use from file or auto-generate
            ordinal = str(row.get("ordinal", "")).strip()
            if not ordinal:
                ordinal = str(auto_ordinal)
            auto_ordinal += 1

            # Parse unit
            unit_raw = str(row.get("unit", "")).strip()
            # Parse numeric fields with strict per-row validation
            # (BUG-IMPORT02). A non-empty cell that can't be coerced to a
            # number used to silently default to 0.0 - the bad value would
            # then crash later in the cost rollup. We now surface the
            # offending row + column to the user.
            quantity_raw = row.get("quantity")
            unit_rate_raw = row.get("unit_rate")
            quantity, q_err = _parse_numeric_cell(quantity_raw)
            unit_rate, r_err = _parse_numeric_cell(unit_rate_raw)
            if q_err is not None:
                errors.append(
                    {
                        "row": row_idx,
                        "ordinal": str(row.get("ordinal", "")).strip() or str(auto_ordinal),
                        "error": f"Invalid quantity at row {row_idx}: {q_err}",
                        "data": {k: str(v)[:100] for k, v in row.items()},
                    }
                )
                continue
            if r_err is not None:
                errors.append(
                    {
                        "row": row_idx,
                        "ordinal": str(row.get("ordinal", "")).strip() or str(auto_ordinal),
                        "error": f"Invalid unit_rate at row {row_idx}: {r_err}",
                        "data": {k: str(v)[:100] for k, v in row.items()},
                    }
                )
                continue
            assert quantity is not None  # narrowed: q_err was None
            assert unit_rate is not None

            # Section detection (ENH-087): a row with a description but no
            # unit, no quantity, no unit_rate is very likely a section header
            # emitted by our own CSV/Excel exporter. Preserve it as a
            # section-type position so re-import restores the hierarchy.
            is_section_row = (
                not unit_raw and (quantity_raw in (None, "", 0, 0.0)) and (unit_rate_raw in (None, "", 0, 0.0))
            )
            if is_section_row:
                section_meta: dict[str, Any] = {
                    "import_source": file.filename or "excel",
                    "import_row_index": row_idx,
                    "section_header": True,
                }
                prepared.append(
                    {
                        "row_index": row_idx,
                        "position_id": raw_position_id,
                        "ordinal": ordinal,
                        "description": description,
                        "unit": "section",
                        "quantity": 0.0,
                        "unit_rate": 0.0,
                        "classification": {},
                        "source": "excel_import",
                        "metadata": section_meta,
                        "is_section": True,
                    }
                )
                continue

            unit = unit_raw or "pcs"

            # Sanity caps: reject obvious tampering / typo errors before the
            # position reaches the DB. Numbers outside these bands are either
            # fat-fingered by the client or - per QA fuzz - a deliberate
            # attempt to inflate the BOQ through an edited export file.
            _IMPORT_MAX_QUANTITY = 1e9
            _IMPORT_MAX_UNIT_RATE = 1e8  # EUR/USD per unit - a steel beam is ~10k
            if not (0 <= quantity <= _IMPORT_MAX_QUANTITY):
                errors.append(
                    {
                        "row": row_idx,
                        "error": f"Quantity out of range: {quantity}",
                        "data": {k: str(v)[:100] for k, v in row.items()},
                    }
                )
                continue
            if not (0 <= unit_rate <= _IMPORT_MAX_UNIT_RATE):
                errors.append(
                    {
                        "row": row_idx,
                        "error": f"Unit rate out of range: {unit_rate}",
                        "data": {k: str(v)[:100] for k, v in row.items()},
                    }
                )
                continue

            # Soft checks - imported, but surfaced in the UI so the user
            # can spot tampered-export attacks (ENH-090 / BUG-154) and
            # data-quality issues.
            if _median_rate > 0 and unit_rate > _median_rate * 10 and not is_lump_sum_unit(unit):
                warnings_list.append(
                    {
                        "row": row_idx,
                        "ordinal": ordinal,
                        "severity": "warning",
                        "message": (
                            f"Unit rate {unit_rate:.2f} is >10× the file median "
                            f"({_median_rate:.2f}) - possible typo or tampered export."
                        ),
                    }
                )
            if quantity == 0:
                warnings_list.append(
                    {
                        "row": row_idx,
                        "ordinal": ordinal,
                        "severity": "info",
                        "message": "Quantity is zero - position imported but contributes no cost.",
                    }
                )
            if unit_rate == 0:
                warnings_list.append(
                    {
                        "row": row_idx,
                        "ordinal": ordinal,
                        "severity": "info",
                        "message": "Unit rate is zero - position imported without a rate.",
                    }
                )

            # Build classification from the classification column
            classification: dict[str, Any] = {}
            class_value = str(row.get("classification", "")).strip()
            if class_value:
                classification["code"] = class_value

            # Stamp import provenance for a later round-trip export.
            pos_metadata: dict[str, Any] = {}
            if import_meta:
                pos_metadata["import_source"] = file.filename or "excel"
                pos_metadata["import_row_index"] = row_idx
                pos_metadata["original_columns"] = import_meta.get("original_columns", [])

            prepared.append(
                {
                    "row_index": row_idx,
                    "position_id": raw_position_id,
                    "ordinal": ordinal,
                    "description": description,
                    "unit": unit,
                    "quantity": quantity,
                    "unit_rate": unit_rate,
                    "classification": classification,
                    "source": "excel_import",
                    "metadata": pos_metadata,
                    "is_section": False,
                }
            )

        except Exception as exc:
            errors.append(
                {
                    "row": row_idx,
                    "error": str(exc),
                    "data": {k: str(v)[:100] for k, v in row.items()},
                }
            )
            logger.warning("Import error at row %d for BOQ %s: %s", row_idx, boq_id, exc)

    # ── Round-trip apply (GitHub #360) ────────────────────────────────────
    # Update-in-place on known ids, create on blank/unknown ids, optional
    # delete of rows the sheet dropped. Cross-BOQ ids can never update.
    apply_summary = await _apply_boq_roundtrip(
        boq_id,
        prepared,
        service=service,
        delete_missing=delete_missing,
        actor_id=_user_id,
    )
    created = int(apply_summary["created"])
    updated = int(apply_summary["updated"])
    unchanged = int(apply_summary["unchanged"])
    deleted = int(apply_summary["deleted"])
    # DB-level apply errors join the per-row parse errors.
    errors.extend(apply_summary["apply_errors"])

    # Save import metadata at BOQ level for round-trip export
    if (created + updated) > 0 and import_meta:
        try:
            boq = await service.get_boq(boq_id)
            meta = dict(boq.metadata_) if isinstance(boq.metadata_, dict) else {}
            meta["last_import"] = {
                "source_filename": file.filename,
                "source_format": "xlsx" if filename.endswith(".xlsx") else "csv",
                "original_columns": import_meta.get("original_columns", []),
                "column_mapping": import_meta.get("column_mapping", {}),
                "total_imported": created,
                "total_updated": updated,
                "import_date": datetime.now(UTC).isoformat(),
            }
            boq.metadata_ = meta
            await service.session.flush()
            await service.session.commit()
        except Exception:
            logger.warning("Failed to save import metadata for BOQ %s", boq_id, exc_info=True)

    logger.info(
        "BOQ import complete for %s: created=%d, updated=%d, deleted=%d, skipped=%d, errors=%d",
        boq_id,
        created,
        updated,
        deleted,
        skipped,
        len(errors),
    )

    # BUG-IMPORT02: when nothing was applied (no create / update / delete) but
    # errors were collected, surface a 400 with the first row's diagnostic so
    # the client shows "row 2: invalid quantity" rather than a confusing 200
    # with imported=0. Any successful create/update/delete keeps it a 200 with
    # the per-row error list intact.
    if not created and not updated and not deleted and errors:
        first = errors[0]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(f"Import failed at row {first.get('row', '?')}: {first.get('error', 'unknown error')}"),
        )

    # Run validation inline so DIN276 / NRM / GAEB / MasterFormat / DPGF /
    # boq_quality issues surface in the import response instead of only
    # via the later /validate/ call (philosophy: validation is a first-
    # class citizen of the core workflow). Gated by IMPORT_INLINE_VALIDATION.
    validation_report = None
    if (created + updated) > 0:
        validation_report = await _run_import_validation(boq_id, service, service.session)

    return {
        # ``imported`` == created rows (kept for backwards compatibility).
        "imported": created,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "deleted": deleted,
        "would_delete": int(apply_summary["would_delete"]),
        "round_trip": bool(apply_summary["round_trip"]),
        "skipped": skipped,
        "errors": errors,
        "warnings": warnings_list,
        "problems": apply_summary["problems"],
        "total_rows": len(rows),
        "source_format": import_meta.get("source_format", "unknown") if import_meta else "unknown",
        "original_columns": import_meta.get("original_columns", []) if import_meta else [],
        "validation_report": validation_report,
        "summary": {
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "skipped": skipped,
            "deleted": deleted,
            "would_delete": int(apply_summary["would_delete"]),
            "delete_missing": delete_missing,
            "round_trip": bool(apply_summary["round_trip"]),
        },
    }


# ── GAEB XML import ──────────────────────────────────────────────────────────


@router.post(
    "/boqs/{boq_id}/import/gaeb/",
    summary="Import positions from GAEB XML 3.3 (deprecated - use /import/auto/)",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def import_boq_gaeb(
    boq_id: uuid.UUID,
    response: Response,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    file: UploadFile = File(..., description="GAEB XML file (.x83, .x84, .xml)"),
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Import BOQ positions from a GAEB XML 3.3 file (BUG-153).

    .. deprecated::
        Epic I5 - clients should call ``POST /import/auto/`` and let
        the dispatcher pick the importer. This route remains supported
        for backwards compatibility but emits a ``Deprecation: true``
        response header.

    Supports the GAEB DA XML formats used across DACH tendering:
      - **X81 / DP 81** - Leistungsverzeichnis (BOQ skeleton)
      - **X83 / DP 83** - Angebotsaufforderung (call for bids, unpriced)
      - **X84 / DP 84** - Angebotsabgabe (priced bid submission)

    Namespace-agnostic parser - falls back to tag-local-name matching so
    files from different GAEB toolchains (any mainstream GAEB authoring
    tool) all import without pre-normalization.

    Security: the upload is parsed by ``GAEBXMLImporter``, which reads it
    through ``defusedxml`` to harden against XXE, billion-laughs and other
    XML-parser-level attacks on user-uploaded files. Nothing in this module
    parses the bytes any more, so grep for the hardening in the importer.
    """
    # Epic I5: deprecation signal - clients should migrate to /import/auto/.
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = '</api/v1/boq/boqs/{boq_id}/import/auto/>; rel="successor-version"'
    response.headers["Sunset"] = "Wed, 31 Dec 2026 23:59:59 GMT"

    # Verify BOQ exists AND the caller owns its project (IDOR guard).
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    # Refuse a locked bill up front with the lock's own 409. Past this point
    # every row write is caught and collected per row, so a lock found there
    # came back as a row error (or a 200 with nothing imported) instead.
    await service._ensure_boq_writable(boq_id)

    filename = (file.filename or "").lower()
    if not filename.endswith((".x81", ".x83", ".x84", ".xml")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=("Unsupported file type. Please upload a GAEB XML file (.x81, .x83, .x84, or .xml)."),
        )

    content = await file.read()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )
    # No upload size cap - per product policy.

    # ── Epic I5: this route runs the registered GAEB importer ──────────────
    # It used to walk the XML inline instead, and that walker never worked on
    # a conformant GAEB file. GAEB DA XML 3.3 puts an item's wording in
    # Description/CompleteText/DetailTxt/Text/p/span, and every text helper it
    # carried read only an element's own ``.text``: it located <Text>, read the
    # whitespace sitting between <Text> and its <p> child, found nothing, then
    # fell back to <OutlineText>.text, which was whitespace for the same
    # reason. Its ``_extract_description`` therefore returned "" for every
    # Item, and an Item with no description is skipped. Measured over every
    # GAEB fixture in this repo, the walker imported 0 of 27 items from the
    # X84, 0 of 27 from the X83 and 0 of 21 from the Frankfurt X83, and
    # reported the whole file as skipped.
    #
    # The registered importer reads the nested text, threads each BoQCtgy as a
    # parent section row, keeps the real OZ as the ordinal instead of the
    # opaque Item/@ID handle, reconstructs an X84's quantity from IT/UP, and
    # surfaces the Zuschlagsposition as a native markup. It parses through the
    # same defusedxml entry point, so the XXE protection is not lost.
    from app.modules.boq.importers import ImporterParseError
    from app.modules.boq.importers.gaeb_xml import GAEBXMLImporter

    try:
        imported_boq = await GAEBXMLImporter.parse(content, locale=get_locale())
    except ImporterParseError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to parse GAEB XML: {exc}",
        ) from exc

    apply_summary = await _persist_imported_boq(
        boq_id,
        imported_boq,
        file_name=file.filename or "gaeb",
        service=service,
        actor_id=_user_id,
    )

    # ``imported`` keeps its historic meaning of line items only. The importer
    # also emits one parent row per BoQCtgy and ``_persist_imported_boq``
    # counts those in ``created`` - 39 rows for a 27-position LV. Returning
    # ``created`` would keep the field name and silently change what it counts,
    # so the section rows are subtracted here and reported under ``sections``,
    # which is where this route has always reported them.
    section_positions = [p for p in imported_boq.positions if p.is_section]
    created = int(apply_summary["created"])
    line_items_created = max(created - len(section_positions), 0)
    sections_seen = [{"ordinal": p.ordinal or "", "label": p.description or ""} for p in section_positions]

    # Persist lightweight import metadata at the BOQ level (unchanged keys).
    if created > 0:
        try:
            boq_obj = await service.get_boq(boq_id)
            meta = dict(boq_obj.metadata_) if isinstance(boq_obj.metadata_, dict) else {}
            meta["last_import"] = {
                "source_filename": file.filename,
                "source_format": imported_boq.source_format,
                "gaeb_currency": imported_boq.currency,
                "total_imported": line_items_created,
                "total_sections": len(sections_seen),
                "import_date": datetime.now(UTC).isoformat(),
            }
            boq_obj.metadata_ = meta
            await service.session.flush()
            await service.session.commit()
        except Exception:
            logger.warning("Failed to persist GAEB import metadata for BOQ %s", boq_id, exc_info=True)

    validation_report = None
    if created > 0:
        validation_report = await _run_import_validation(boq_id, service, service.session)

    logger.info(
        "GAEB import complete for %s: imported=%d, sections=%d, skipped=%d, errors=%d",
        boq_id,
        line_items_created,
        len(sections_seen),
        imported_boq.skipped,
        len(imported_boq.errors) + len(apply_summary["apply_errors"]),
    )

    return {
        "imported": line_items_created,
        "skipped": imported_boq.skipped,
        "errors": imported_boq.errors + apply_summary["apply_errors"],
        "sections": sections_seen,
        "source_format": imported_boq.source_format,
        "currency": imported_boq.currency,
        "validation_report": validation_report,
    }


# ── Auto-detect dispatcher (Epic I4) ─────────────────────────────────────────


async def _persist_imported_boq(
    boq_id: uuid.UUID,
    imported: "ImportedBOQ",  # noqa: F821 - imported inside function body at call site
    *,
    file_name: str,
    service: BOQService,
    delete_missing: bool = False,
    actor_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Persist an :class:`ImportedBOQ` via the round-trip differ (GitHub #360).

    A parsed row carrying a Position ID that belongs to THIS BOQ updates that
    position in place; a blank / unknown id creates a new one; and, when
    ``delete_missing`` is set, positions absent from the upload are deleted.
    Every non-Excel importer leaves ``position_id`` unset, so all of its rows
    are creates - behaviour is unchanged for GAEB / BC3.

    Returns the apply summary dict (``created`` / ``updated`` / ``unchanged``
    / ``deleted`` / ``would_delete`` / ``round_trip`` / ``problems`` /
    ``apply_errors``).
    """
    prepared: list[dict[str, Any]] = []
    for idx, row in enumerate(imported.positions, start=1):
        meta = row.metadata if isinstance(row.metadata, dict) else {}
        prepared.append(
            {
                "row_index": int(meta.get("import_row_index", idx) or idx),
                "position_id": getattr(row, "position_id", None),
                # Blank ordinals are auto-numbered (parity with the historic
                # persistence loop); the Excel importer already numbers them.
                "ordinal": row.ordinal or str(idx),
                "description": row.description,
                "unit": row.unit,
                "quantity": row.quantity,
                "unit_rate": row.unit_rate,
                "classification": row.classification,
                "source": row.source,
                "metadata": {**meta, "import_source": file_name},
                "is_section": bool(getattr(row, "is_section", False)),
            }
        )

    summary = await _apply_boq_roundtrip(
        boq_id,
        prepared,
        service=service,
        delete_missing=delete_missing,
        actor_id=actor_id,
    )

    # Persist parsed markups (GAEB Zuschlagsposition / MarkupItem). The GAEB
    # importer surfaces them as ``metadata['markup_items']`` but they used to
    # be recorded only in metadata and never applied, so an imported tender
    # silently lost its markup and under-stated the cost. Map each one onto a
    # native BOQMarkup row so an imported BOQ carries markup exactly like a
    # natively created one (and a later GAEB export round-trips it).
    if (summary["created"] + summary["updated"] + summary["deleted"]) > 0:
        await _persist_imported_markups(boq_id, imported, service=service, errors=summary["apply_errors"])

    return summary


async def _persist_imported_markups(
    boq_id: uuid.UUID,
    imported: "ImportedBOQ",  # noqa: F821 - resolved at call site
    *,
    service: BOQService,
    errors: list[dict[str, Any]],
) -> None:
    """Convert an importer's parsed markups into native ``BOQMarkup`` rows.

    Reads ``imported.metadata['markup_items']`` (the GAEB importer's parsed
    Zuschlagspositionen: ``{ordinal, it, it_markup_base, percentage}``) and
    attaches each at BOQ level via the service's ``add_markup`` so the rows
    are indistinguishable from manually entered markups and feed the same
    totals engine.

    Mapping (matches ``BOQMarkup`` / ``MarkupCreate`` semantics):
      * a parseable positive amount (``it``, the GAEB authoritative resulting
        surcharge) -> FIXED markup carrying that exact amount. GAEB computes
        ``<IT>`` against ITMarkup (the partial base = only the surcharged
        positions), so re-deriving it from the percentage against the full
        BOQ direct cost would inflate the total; the engine adds a fixed
        markup verbatim, so the LV reconciles to its declared grand total.
        The source percentage and partial base are kept in metadata.
      * otherwise a parseable positive ``percentage`` -> percentage markup on
        the subtotal (the unpriced X83 fallback where the file carries a
        Zuschlag percent but no ``<IT>``); clamped to the schema's 0..100 range.
      * a markup that maps to neither (no usable percentage or amount) is
        skipped SILENTLY here: an unpriced X83 legitimately ships its
        Zuschlagspositionen as empty placeholders the bidder prices later,
        and the importer already surfaces every parsed markup as a parse-time
        warning - repeating it as an import ERROR made the official
        certification file look broken.

    Failures here never abort the import (positions are already committed);
    each is appended to ``errors`` so the caller surfaces it.
    """
    from decimal import Decimal, InvalidOperation

    from app.modules.boq.schemas import MarkupCreate

    meta = getattr(imported, "metadata", None)
    markup_items = meta.get("markup_items") if isinstance(meta, dict) else None
    if not isinstance(markup_items, list) or not markup_items:
        return

    def _dec_or_none(raw: Any) -> Decimal | None:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            return None
        if not value.is_finite():
            return None
        return value

    for mk in markup_items:
        if not isinstance(mk, dict):
            continue
        ordinal = str(mk.get("ordinal") or "").strip()
        name = f"Zuschlag {ordinal}".strip() if ordinal else "Markup (GAEB)"
        pct = _dec_or_none(mk.get("percentage"))
        amount = _dec_or_none(mk.get("it"))
        try:
            if amount is not None and amount > 0:
                # GAEB authority: the <IT> is the exact resulting surcharge
                # amount, computed by the source against ITMarkup (the partial
                # base = sum of only the surcharged positions), NOT against the
                # full BOQ direct cost. Persist it as a FIXED markup so the
                # totals engine adds it verbatim and the LV reconciles to its
                # declared grand total. Re-deriving it from the percentage
                # against the full direct cost would inflate the total. The
                # original percentage and partial base are kept in metadata.
                data = MarkupCreate(
                    name=name,
                    markup_type="fixed",
                    category="overhead",
                    fixed_amount=amount,
                    apply_to="subtotal",
                    metadata={
                        "source": "gaeb_import",
                        "gaeb_ordinal": ordinal,
                        "gaeb_it": str(amount),
                        "gaeb_it_markup_base": str(mk.get("it_markup_base") or ""),
                        "gaeb_markup_percentage": str(pct) if pct is not None else "",
                    },
                )
            elif pct is not None and pct > 0:
                # Unpriced fallback (e.g. an X83 with a percentage but no <IT>):
                # clamp into the schema's [0, 100] band (a malformed file can
                # carry an out-of-range surcharge) and let the engine derive the
                # amount on the subtotal.
                pct_clamped = min(max(pct, Decimal("0")), Decimal("100"))
                data = MarkupCreate(
                    name=name,
                    markup_type="percentage",
                    category="overhead",
                    percentage=float(pct_clamped),
                    apply_to="subtotal",
                    metadata={
                        "source": "gaeb_import",
                        "gaeb_ordinal": ordinal,
                        "gaeb_it": str(amount) if amount is not None else "",
                        "gaeb_it_markup_base": str(mk.get("it_markup_base") or ""),
                        "gaeb_markup_percentage": str(pct),
                    },
                )
            else:
                # No percentage and no amount: an unpriced placeholder
                # Zuschlagsposition (normal in an X83 Angebotsaufforderung).
                # The importer's parse-time warning already surfaces it; an
                # error entry here would flag a conformant file as broken.
                continue
            await service.add_markup(boq_id, data)
        except Exception as exc:  # noqa: BLE001 - never abort an import on a markup
            errors.append({"ordinal": ordinal, "error": f"Markup persistence failed: {exc}"})
            logger.warning(
                "GAEB markup persistence error (BOQ %s, ord %s): %s",
                boq_id,
                ordinal,
                exc,
            )


@router.post(
    "/boqs/{boq_id}/import/auto/",
    summary="Auto-detect format and import BOQ positions",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def import_boq_auto(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    file: UploadFile = File(
        ...,
        description=(
            "Any BOQ file. Dispatcher tries native importers (GAEB XML, "
            "BC3 / FIEBDC-3, Excel/CSV) first; falls back to smart_import "
            "(LLM) only on no match."
        ),
    ),
    service: BOQService = Depends(_get_service),
    session: SessionDep = None,  # type: ignore[assignment]
    delete_missing: bool = Query(
        False,
        description=(
            "Round-trip delete (GitHub #360). When true and the upload is an "
            "Excel/CSV carrying a Position ID column, positions absent from "
            "the sheet are DELETED. Off by default; the response always "
            "reports how many WOULD be deleted so nothing is removed silently."
        ),
    ),
) -> dict[str, Any]:
    """Auto-detect a BOQ upload's format and dispatch to the matching importer.

    Walks :data:`REGISTERED_IMPORTERS` in order, calling ``detect()`` on
    each with the first 4 KB of the upload + the filename. The first
    importer whose ``detect()`` returns ``True`` wins; its ``parse()`` is
    invoked on the full buffer and the resulting positions persisted
    via :func:`_persist_imported_boq`.

    Excel/CSV uploads that carry the exported Position ID column round-trip:
    a row whose id belongs to THIS BOQ updates that position in place
    instead of duplicating it (a foreign id can never update across the
    boundary). Other formats behave exactly as before (all rows created).

    On no match the route delegates to the existing :func:`smart_import`
    (LLM) path so legacy ``smart_import`` behaviour remains the
    last-chance fallback.

    Returns:
        ``{imported, skipped, errors, warnings, source_format,
          format_id, currency, validation_report, metadata, method}``.
    """
    # Import here to avoid a circular at module load (importers package
    # depends on ``app.core.file_signature`` which is fine, but the
    # registry is consulted only at request time).
    from app.modules.boq.importers import REGISTERED_IMPORTERS, ImportedBOQ, ImporterParseError

    # Verify BOQ exists AND the caller owns its project (IDOR guard).
    await _verify_boq_owner(session, boq_id, user_id, payload)
    # Refuse a locked bill up front with the lock's own 409. Past this point
    # every row write is caught and collected per row, so a lock found there
    # came back as a row error (or a 200 with nothing imported) instead.
    await service._ensure_boq_writable(boq_id)

    content = await file.read()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )
    file_name = file.filename or "upload"

    head = content[:4096]
    chosen: type | None = None
    for importer in REGISTERED_IMPORTERS:
        try:
            if importer.detect(head, file_name):
                chosen = importer
                break
        except Exception as exc:  # noqa: BLE001 - detect() must never raise
            logger.warning(
                "Importer %s.detect() raised on %s: %s",
                importer.__name__,
                file_name,
                exc,
            )
            continue

    if chosen is None:
        _refuse_legacy_xls(file_name, head)
        # No native importer claimed the file - fall back to smart_import
        # (LLM). Reset the upload buffer's position so smart_import can
        # re-read it. UploadFile's underlying SpooledTemporaryFile
        # supports seek() on the in-memory and on-disk variants alike.
        try:
            await file.seek(0)
        except Exception:  # noqa: BLE001 - best-effort, smart_import is robust
            pass
        # Smart import owns its own Deprecation header but that is fine -
        # the dispatcher is the path the caller wanted, so we set our own
        # method marker on the response.
        from fastapi import Response as _Response

        fallback_response = _Response()
        result = await smart_import(
            boq_id=boq_id,
            user_id=user_id,
            payload=payload,
            response=fallback_response,
            file=file,
            service=service,
            session=session,
        )
        result["method"] = "smart_fallback"
        result["format_id"] = "smart"
        return result

    try:
        imported_boq: ImportedBOQ = await chosen.parse(content, locale=get_locale())
    except ImporterParseError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not parse file as {chosen.display_name}: {exc}",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - log + sanitise
        logger.exception(
            "Importer %s.parse() unexpected failure on BOQ %s: %s",
            chosen.__name__,
            boq_id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not parse file as {chosen.display_name}: unexpected error.",
        ) from exc

    apply_summary = await _persist_imported_boq(
        boq_id,
        imported_boq,
        file_name=file_name,
        service=service,
        delete_missing=delete_missing,
        actor_id=user_id,
    )
    created = int(apply_summary["created"])
    updated = int(apply_summary["updated"])
    deleted = int(apply_summary["deleted"])
    persistence_errors = apply_summary["apply_errors"]

    # Currency honesty: the sheet declares its own money ("в евро") while the
    # project may run in another currency (лева). Rates land verbatim - they
    # are NOT converted - so a mismatch must be a loud import warning, not a
    # quiet 'currency' field nobody diffs against the project.
    file_currency = (imported_boq.currency or "").strip().upper()
    if file_currency and (created + updated) > 0:
        project_currency = (await service._resolve_project_currency(boq_id) or "").strip().upper()
        if project_currency and project_currency != file_currency:
            imported_boq.warnings.append(
                {
                    "row": 0,
                    "ordinal": "",
                    "severity": "warning",
                    "code": "currency_mismatch",
                    "message": (
                        f"The file prices in {file_currency} but this project "
                        f"runs in {project_currency} - imported rates were kept "
                        "as written and are NOT converted."
                    ),
                }
            )

    # Persist top-level import metadata so the round-trip exporter can
    # reproduce the original layout.
    if (created + updated) > 0:
        try:
            boq_obj = await service.get_boq(boq_id)
            meta = dict(boq_obj.metadata_) if isinstance(boq_obj.metadata_, dict) else {}
            meta["last_import"] = {
                "source_filename": file_name,
                "source_format": imported_boq.source_format,
                "format_id": chosen.format_id,
                "currency": imported_boq.currency,
                "total_imported": created,
                "total_updated": updated,
                "import_date": datetime.now(UTC).isoformat(),
                **imported_boq.metadata,
            }
            boq_obj.metadata_ = meta
            await service.session.flush()
            await service.session.commit()
        except Exception:
            logger.warning(
                "Failed to persist auto-import metadata for BOQ %s",
                boq_id,
                exc_info=True,
            )

    # Run inline validation using the importer's declared rule packs
    # (philosophy: validation is a first-class citizen of every import).
    validation_report = None
    if (created + updated) > 0:
        validation_report = await _run_import_validation(boq_id, service, service.session)

    logger.info(
        "Auto-import (%s) for BOQ %s: created=%d, updated=%d, deleted=%d, skipped=%d, errors=%d",
        chosen.format_id,
        boq_id,
        created,
        updated,
        deleted,
        imported_boq.skipped,
        len(imported_boq.errors) + len(persistence_errors),
    )

    return {
        # ``imported`` == created rows (kept for backwards compatibility).
        "imported": created,
        "created": created,
        "updated": updated,
        "unchanged": int(apply_summary["unchanged"]),
        "deleted": deleted,
        "would_delete": int(apply_summary["would_delete"]),
        "round_trip": bool(apply_summary["round_trip"]),
        "skipped": imported_boq.skipped,
        "errors": imported_boq.errors + persistence_errors,
        "warnings": imported_boq.warnings,
        "problems": apply_summary["problems"],
        "source_format": imported_boq.source_format,
        "format_id": chosen.format_id,
        "currency": imported_boq.currency,
        "validation_report": validation_report,
        "metadata": imported_boq.metadata,
        "method": "native",
        "summary": {
            "created": created,
            "updated": updated,
            "unchanged": int(apply_summary["unchanged"]),
            "skipped": imported_boq.skipped,
            "deleted": deleted,
            "would_delete": int(apply_summary["would_delete"]),
            "delete_missing": delete_missing,
            "round_trip": bool(apply_summary["round_trip"]),
        },
    }


# ── Import preview endpoint ─────────────────────────────────────────────────

_PREVIEW_MAX_POSITIONS = 500


@router.post(
    "/import/preview/",
    summary="Preview a BOQ file without importing",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def import_preview(
    file: UploadFile = File(
        ...,
        description=(
            "Any BOQ file. The dispatcher tries native importers (GAEB XML, "
            "BC3 / FIEBDC-3, Excel/CSV) and returns parsed positions as "
            "JSON without persisting anything."
        ),
    ),
) -> dict[str, Any]:
    """Parse a BOQ upload and return positions without persisting to the database.

    Walks :data:`REGISTERED_IMPORTERS` in order, calling ``detect()`` on
    each with the first 4 KB of the upload + the filename. The first
    importer whose ``detect()`` returns ``True`` wins; its ``parse()`` is
    invoked on the full buffer. Unlike ``/import/auto/``, this endpoint
    never writes to the database and never falls back to the LLM path.

    The response is capped at 500 positions. When the parsed file contains
    more, ``truncated`` is set to ``True`` and the aggregate counts still
    reflect the entire file.

    Returns:
        :class:`~app.modules.boq.schemas.ImportPreviewResponse` as a dict.
    """
    from app.modules.boq.importers import REGISTERED_IMPORTERS, ImportedBOQ, ImporterParseError
    from app.modules.boq.schemas import ImportPreviewPosition, ImportPreviewResponse

    content = await file.read()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )
    file_name = file.filename or "upload"

    head = content[:4096]
    chosen: type | None = None
    for importer in REGISTERED_IMPORTERS:
        try:
            if importer.detect(head, file_name):
                chosen = importer
                break
        except Exception as exc:  # noqa: BLE001 - detect() must never raise
            logger.warning(
                "Preview: importer %s.detect() raised on %s: %s",
                importer.__name__,
                file_name,
                exc,
            )
            continue

    if chosen is None:
        _refuse_legacy_xls(file_name, head)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "No native importer recognised this file format. "
                "Supported formats: GAEB XML, BC3 / FIEBDC-3, Excel (.xlsx), CSV."
            ),
        )

    try:
        imported_boq: ImportedBOQ = await chosen.parse(content, locale=get_locale())
    except ImporterParseError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not parse file as {chosen.display_name}: {exc}",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - log + sanitise
        logger.exception(
            "Preview: importer %s.parse() unexpected failure: %s",
            chosen.__name__,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not parse file as {chosen.display_name}: unexpected error.",
        ) from exc

    all_positions = imported_boq.positions
    total_positions = len(all_positions)
    total_sections = sum(1 for p in all_positions if p.is_section)
    truncated = total_positions > _PREVIEW_MAX_POSITIONS

    preview_positions = [
        ImportPreviewPosition(
            ordinal=p.ordinal,
            description=p.description,
            unit=p.unit,
            quantity=p.quantity,
            unit_rate=p.unit_rate,
            total=p.quantity * p.unit_rate,
            is_section=p.is_section,
            classification=p.classification,
            metadata=p.metadata,
        )
        for p in all_positions[:_PREVIEW_MAX_POSITIONS]
    ]

    response = ImportPreviewResponse(
        source_format=imported_boq.source_format,
        currency=imported_boq.currency,
        total_positions=total_positions,
        total_sections=total_sections,
        skipped=imported_boq.skipped,
        positions=preview_positions,
        warnings=imported_boq.warnings,
        errors=imported_boq.errors,
        metadata=imported_boq.metadata,
        truncated=truncated,
    )

    return response.model_dump()


def _refuse_legacy_xls(file_name: str, head: bytes) -> None:
    """Refuse an Excel 97-2003 workbook with a message that says what to do.

    A ``.xls`` is an OLE2 container and no importer here reads it: the
    spreadsheet reader opens OOXML only. The preview used to answer with the
    generic "no importer" message while listing ``.xls`` among the formats it
    reads, and the auto import handed the file to the smart path, which fails
    on it the same way.

    Raises:
        HTTPException: 400 when the upload is a legacy ``.xls`` workbook.
    """
    if file_name.lower().endswith(".xls") and detect_signature(head) == "ole":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This is an Excel 97-2003 workbook (.xls), which cannot be read directly. "
                "Open it in Excel or LibreOffice, save it as an Excel workbook (.xlsx) and upload that file."
            ),
        )


# ── Smart import helpers ─────────────────────────────────────────────────────


def _extract_from_pdf(content: bytes) -> dict[str, Any]:
    """Extract text and tables from a PDF file.

    Uses pdfplumber to extract tabular data first, falling back to plain text.

    Args:
        content: Raw PDF file bytes.

    Returns:
        Dict with ``text`` (extracted content) and ``structured`` flag.
    """
    import pdfplumber

    text_parts: list[str] = []
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables()
            if tables:
                for table in tables:
                    for row in table:
                        text_parts.append("\t".join(str(cell or "") for cell in row))
            else:
                page_text = page.extract_text()
                if page_text:
                    text_parts.append(page_text)

    return {"text": "\n".join(text_parts), "structured": False}


def _extract_from_image(content: bytes, ext: str) -> dict[str, Any]:
    """Prepare an image for AI vision analysis.

    Encodes the raw image bytes as base64 and determines the MIME type.

    Args:
        content: Raw image file bytes.
        ext: File extension (e.g. ``jpg``, ``png``).

    Returns:
        Dict with ``image_base64``, ``mime``, empty ``text``, and ``structured`` flag.
    """
    import base64

    mime = f"image/{'jpeg' if ext in ('jpg', 'jpeg') else ext}"
    b64 = base64.b64encode(content).decode()
    return {"text": "", "image_base64": b64, "mime": mime, "structured": False}


def _extract_from_excel_for_smart(content: bytes) -> dict[str, Any]:
    """Extract data from Excel for smart import.

    Tries to parse as structured rows first. If columns can be detected, returns
    structured data. Otherwise returns the raw cell text for AI processing.

    Args:
        content: Raw Excel file bytes.

    Returns:
        Dict with ``text``, ``structured`` flag, and optionally ``rows``.
    """
    try:
        rows, meta = _parse_rows_from_excel(content)
        if rows:
            # Check if we have enough structure for a direct import
            has_description = any(r.get("description") for r in rows)
            if has_description:
                return {
                    "text": "",
                    "structured": True,
                    "rows": rows,
                    "row_numbers": meta.get("row_numbers"),
                    "header_language": meta.get("header_language"),
                }
    except Exception:
        logger.debug("Smart import: structured Excel parsing failed, using raw text", exc_info=True)

    # Fall back to extracting raw text from all cells
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.active
    text_parts: list[str] = []
    if ws is not None:
        for row in ws.iter_rows(values_only=True):
            cells = [str(cell or "") for cell in row]
            line = "\t".join(cells).strip()
            if line:
                text_parts.append(line)
    wb.close()
    return {"text": "\n".join(text_parts), "structured": False}


def _extract_from_csv_for_smart(content: bytes) -> dict[str, Any]:
    """Extract data from CSV for smart import.

    Tries structured parsing first. If column detection fails, falls back to
    raw text extraction for AI processing.

    Args:
        content: Raw CSV file bytes.

    Returns:
        Dict with ``text``, ``structured`` flag, and optionally ``rows``.
    """
    try:
        rows, meta = _parse_csv(content)
        if rows:
            has_description = any(r.get("description") for r in rows)
            if has_description:
                return {
                    "text": "",
                    "structured": True,
                    "rows": rows,
                    "row_numbers": meta.get("row_numbers"),
                    "header_language": meta.get("header_language"),
                }
    except Exception:
        logger.debug("Smart import: structured CSV parsing failed, using raw text", exc_info=True)

    # Fall back to raw text
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = content.decode("latin-1", errors="replace")

    return {"text": text, "structured": False}


async def _extract_from_cad(content: bytes, ext: str, filename: str) -> dict[str, Any]:
    """Extract data from a CAD/BIM file using DDC Community converters.

    Saves the uploaded file to a temp directory, runs the appropriate DDC
    converter (.exe) to produce an Excel file, then parses the Excel output
    into an element summary for AI processing.

    Args:
        content: Raw CAD file bytes.
        ext: Lowercase file extension without dot (e.g. ``"rvt"``).
        filename: Original file name for temp file creation.

    Returns:
        Dict with ``text`` (element summary), ``structured`` flag, and metadata.
        If no converter is installed, returns a helpful message with download link.
    """
    from app.modules.boq.cad_import import (
        ConverterUnavailableError,
        convert_cad_to_excel,
        ensure_converter_async,
        parse_cad_excel,
        summarize_cad_elements,
    )
    from app.modules.boq.dxf_native import is_natively_readable

    # Resolve the converter, auto-downloading it on first use if missing.
    # Only when it genuinely cannot be provisioned (unsupported platform /
    # download failed) do we fall back to the help message + the
    # ``cad_no_converter`` flag the AI summary path branches on.
    #
    # Formats the platform reads in-process skip this entirely. A .dxf needs no
    # binary, so demanding one here would answer "no converter available" for a
    # file the next call reads without difficulty.
    try:
        if not is_natively_readable(ext):
            await ensure_converter_async(ext)
    except ConverterUnavailableError as exc:
        return {
            "text": (
                f"CAD file detected (.{ext}) but no DDC converter is available.\n{exc}\n"
                f"You can also place the converter .exe files in one of:\n"
                f"  - converters/bin/ (project root)\n"
                f"  - ~/.openestimator/converters/\n"
                f"  - Set OPENESTIMATOR_CONVERTERS_DIR environment variable"
            ),
            "structured": False,
            "cad_no_converter": True,
        }

    # Strip any directory components from the uploaded filename before
    # we use it to build a path inside the tempdir. Without this a
    # filename like "../../etc/passwd" would land outside ``tmpdir``.
    safe_name = Path(filename).name
    if not safe_name or safe_name in ("..", "."):
        raise HTTPException(status_code=400, detail="Invalid filename")

    # Save to temp dir, convert, parse
    with tempfile.TemporaryDirectory() as tmpdir:
        input_path = Path(tmpdir) / safe_name
        input_path.write_bytes(content)

        output_dir = Path(tmpdir) / "output"
        output_dir.mkdir()

        excel_path = await convert_cad_to_excel(input_path, output_dir, ext)
        if not excel_path:
            return {
                "text": (
                    f"CAD conversion failed for .{ext} file. "
                    "Check that the converter is properly installed and the file is valid."
                ),
                "structured": False,
            }

        elements = parse_cad_excel(excel_path)
        summary = summarize_cad_elements(elements)

        return {
            "text": summary,
            "structured": False,
            "cad_elements": len(elements),
            "cad_format": ext,
        }


# ── Smart import endpoint ────────────────────────────────────────────────────

# The extensions the smart-import dispatch below really handles, grouped by the
# extractor that reads each one. The refusal message joins the union instead of
# restating it: it used to be a hand-written list that had lost xls, jpeg and
# bmp, so three formats this endpoint happily accepts were named as unsupported
# to whoever uploaded something else.
_SMART_IMPORT_EXCEL_EXTS: tuple[str, ...] = ("xlsx", "xls")
_SMART_IMPORT_IMAGE_EXTS: tuple[str, ...] = ("jpg", "jpeg", "png", "tiff", "bmp")
_SMART_IMPORT_CAD_EXTS: tuple[str, ...] = ("rvt", "ifc", "dwg", "dgn")
_SMART_IMPORT_EXTS: frozenset[str] = frozenset(
    _SMART_IMPORT_EXCEL_EXTS + ("csv", "pdf") + _SMART_IMPORT_IMAGE_EXTS + _SMART_IMPORT_CAD_EXTS
)


@router.post(
    "/boqs/{boq_id}/import/smart/",
    summary="Smart import: any file via AI (deprecated - use /import/auto/)",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def smart_import(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    response: Response,
    file: UploadFile = File(
        ...,
        description=(
            "Any document file (Excel, CSV, PDF, image, or CAD/BIM). Accepted extensions: "
            ".xlsx, .xls, .csv, .pdf, .jpg, .jpeg, .png, .tiff, .bmp, .rvt, .ifc, .dwg, .dgn"
        ),
    ),
    service: BOQService = Depends(_get_service),
    session: SessionDep = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """Smart import: parse ANY file into BOQ positions using AI.

    .. deprecated::
        Epic I5 - clients should call ``POST /import/auto/`` instead.
        The dispatcher picks a native importer first (GAEB / BC3 /
        Excel) and only falls back to the LLM smart path on no match,
        which is usually what callers actually want. This route remains
        supported for backwards compatibility but emits a
        ``Deprecation: true`` response header.

    Accepted extensions: .xlsx, .xls, .csv, .pdf, .jpg, .jpeg, .png, .tiff,
    .bmp, .rvt, .ifc, .dwg, .dgn

    For structured Excel/CSV with
    recognisable column headers, performs a direct import. For CAD/BIM
    files, runs a DDC converter to extract element data. Otherwise,
    sends the extracted text (or image) to the user's configured AI
    provider for intelligent parsing into BOQ positions.

    Returns:
        Summary with imported/error counts, method used, and AI model if applicable.
    """
    # Epic I5: deprecation signal - clients should migrate to /import/auto/.
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = '</api/v1/boq/boqs/{boq_id}/import/auto/>; rel="successor-version"'
    response.headers["Sunset"] = "Wed, 31 Dec 2026 23:59:59 GMT"

    # Verify BOQ exists AND the caller owns its project (IDOR guard).
    await _verify_boq_owner(session, boq_id, user_id, payload)
    # Refuse a locked bill up front with the lock's own 409. Past this point
    # every row write is caught and collected per row, so a lock found there
    # came back as a row error (or a 200 with nothing imported) instead.
    await service._ensure_boq_writable(boq_id)

    # Capture project currency for downstream LLM prompts.
    boq_obj = await service.get_boq(boq_id)
    _project_currency: str = ""
    try:
        from app.modules.projects.repository import ProjectRepository

        _proj = await ProjectRepository(session).get_by_id(boq_obj.project_id)
        _project_currency = (getattr(_proj, "currency", "") or "").strip()
    except Exception:  # noqa: BLE001 - currency is best-effort, prompt tolerates blank
        _project_currency = ""

    filename = (file.filename or "unknown").lower()
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""

    content = await file.read()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )

    # No upload size cap - per product policy.

    # ── 1. Extract text/data based on file type ────────────────────────
    if ext in _SMART_IMPORT_EXCEL_EXTS:
        # BUG-UPLOAD01b: smart-import path used to skip the xlsx-bomb
        # guard that import_boq_excel calls - same DoS surface via this
        # endpoint. Apply the same defence here before parsing.
        from app.core.upload_guards import reject_if_xlsx_bomb

        reject_if_xlsx_bomb(content)
        extracted = _extract_from_excel_for_smart(content)
    elif ext == "csv":
        extracted = _extract_from_csv_for_smart(content)
    elif ext == "pdf":
        extracted = _extract_from_pdf(content)
    elif ext in _SMART_IMPORT_IMAGE_EXTS:
        extracted = _extract_from_image(content, ext)
    elif ext in _SMART_IMPORT_CAD_EXTS:
        extracted = await _extract_from_cad(content, ext, file.filename or f"model.{ext}")
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(f"Unsupported file type: .{ext}. Supported: {', '.join(sorted(_SMART_IMPORT_EXTS))}."),
        )

    # ── 1b. Handle missing CAD converter (return early) ────────────────
    if extracted.get("cad_no_converter"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=extracted["text"],
        )

    # ── 2. Direct import for structured Excel/CSV ──────────────────────
    if extracted.get("structured") and extracted.get("rows"):
        # The same row reader ``/import/auto/`` uses: sections stay sections,
        # section totals, tax lines and the recap page are left out and
        # reported, and a row carrying an exported Position ID updates that
        # position instead of duplicating it. This branch used to create every
        # row, headings and totals included, as a priced "pcs" line.
        rows = extracted["rows"]
        imported_boq = _rows_to_positions(
            rows,
            source="smart_import",
            row_numbers=extracted.get("row_numbers"),
            header_language=extracted.get("header_language"),
        )
        apply_summary = await _persist_imported_boq(
            boq_id,
            imported_boq,
            file_name=file.filename or "upload",
            service=service,
            actor_id=user_id,
        )
        created = int(apply_summary["created"])
        updated = int(apply_summary["updated"])
        errors = imported_boq.errors + apply_summary["apply_errors"]

        logger.info(
            "Smart import (direct) for BOQ %s: created=%d, updated=%d, skipped=%d, errors=%d",
            boq_id,
            created,
            updated,
            imported_boq.skipped,
            len(errors),
        )

        return {
            "imported": created,
            "updated": updated,
            "skipped": imported_boq.skipped,
            "errors": errors,
            "warnings": imported_boq.warnings,
            "total_items": len(rows),
            "method": "direct",
            "model_used": None,
        }

    # ── 3. AI-powered import ───────────────────────────────────────────
    from app.modules.ai.ai_client import call_ai, extract_json, resolve_provider_key_model
    from app.modules.ai.prompts import (
        CAD_IMPORT_PROMPT,
        SMART_IMPORT_PROMPT,
        SMART_IMPORT_VISION_PROMPT,
        SYSTEM_PROMPT,
    )
    from app.modules.ai.repository import AISettingsRepository

    settings_repo = AISettingsRepository(session)
    user_uuid = uuid.UUID(user_id)
    ai_settings = await settings_repo.get_by_user_id(user_uuid)

    try:
        provider, api_key, model_override = resolve_provider_key_model(ai_settings)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    # Build prompt
    image_b64: str | None = None
    image_mime: str = "image/jpeg"

    if extracted.get("image_base64"):
        # Image-based: use vision prompt
        prompt = SMART_IMPORT_VISION_PROMPT.format(filename=file.filename or "image")
        image_b64 = extracted["image_base64"]
        image_mime = extracted.get("mime", "image/jpeg")
    elif extracted.get("cad_format"):
        # CAD/BIM data: use specialized CAD prompt with larger context
        text_content = extracted.get("text", "")[:12000]
        if not text_content.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CAD conversion produced no element data. The file may be empty or corrupt.",
            )
        prompt = CAD_IMPORT_PROMPT.format(text=text_content, currency=_project_currency)
    else:
        # Text-based: use text prompt (truncate to 8000 chars for context window)
        text_content = extracted.get("text", "")[:8000]
        if not text_content.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Could not extract any text from the file. Try a different format.",
            )
        prompt = SMART_IMPORT_PROMPT.format(
            text=text_content,
            filename=file.filename or "document",
        )

    # Call AI
    try:
        raw_response, _tokens = await call_ai(
            provider=provider,
            api_key=api_key,
            system=SYSTEM_PROMPT,
            prompt=prompt,
            image_base64=image_b64,
            image_media_type=image_mime,
            max_tokens=4096,
            model=model_override,
        )
    except Exception as exc:
        logger.exception("Smart import AI call failed for BOQ %s: %s", boq_id, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"AI service error: {exc}",
        ) from exc

    items = extract_json(raw_response)
    if not isinstance(items, list):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="AI did not return a valid list of items. Please try again.",
        )

    # ── 4. Create positions from AI response ───────────────────────────
    is_cad_import = bool(extracted.get("cad_format"))
    import_source = "cad_import_ai" if is_cad_import else "smart_import_ai"

    imported = 0
    errors = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        try:
            description = str(item.get("description", "")).strip()
            if len(description) < 2:
                continue

            ordinal = str(item.get("ordinal", "")).strip()
            if not ordinal:
                prefix = "CAD" if is_cad_import else "AI"
                ordinal = f"{prefix}.{imported + 1:04d}"

            unit = str(item.get("unit", "lsum")).strip() or "lsum"

            try:
                quantity = float(item.get("quantity", 0))
            except (ValueError, TypeError):
                quantity = 0.0

            try:
                unit_rate = float(item.get("unit_rate", 0))
            except (ValueError, TypeError):
                unit_rate = 0.0

            classification = item.get("classification", {})
            if not isinstance(classification, dict):
                classification = {}

            position_data = PositionCreate(
                boq_id=boq_id,
                ordinal=ordinal,
                description=description,
                unit=unit,
                quantity=max(quantity, 0.0),
                unit_rate=max(unit_rate, 0.0),
                classification=classification,
                source=import_source,
                confidence=0.7,
            )
            await service.add_position(position_data)
            imported += 1
        except Exception as exc:
            errors.append(
                {
                    "item": str(item.get("description", "?"))[:100],
                    "error": str(exc),
                }
            )
            logger.warning(
                "Smart import AI item error at index %d for BOQ %s: %s",
                idx,
                boq_id,
                exc,
            )

    method = "cad_ai" if is_cad_import else "ai"
    logger.info(
        "Smart import (%s) for BOQ %s: imported=%d, errors=%d, provider=%s",
        method,
        boq_id,
        imported,
        len(errors),
        provider,
    )

    result: dict[str, Any] = {
        "imported": imported,
        "errors": errors,
        "total_items": len(items),
        "method": method,
        "model_used": provider,
    }
    if is_cad_import:
        result["cad_format"] = extracted.get("cad_format")
        result["cad_elements"] = extracted.get("cad_elements", 0)
    return result


# ── Sustainability / CO2 Calculator ──────────────────────────────────────────

from app.modules.boq.epd_materials import (
    EPD_CATEGORIES,
    EPD_INDEX,
    EU_CPR_BENCHMARKS,
    detect_epd_material,
    search_epd_materials,
)


def _co2_rating(benchmark_per_m2: float) -> tuple[str, str]:
    """Determine CO2 rating based on benchmark per m2."""
    if benchmark_per_m2 < 80:
        return "A", "Excellent"
    if benchmark_per_m2 < 150:
        return "B", "Good"
    if benchmark_per_m2 < 250:
        return "C", "Average"
    return "D", "Poor"


def _eu_cpr_compliance(gwp_per_m2_year: float) -> str:
    """Determine EU CPR 2024/3110 compliance level."""
    if gwp_per_m2_year <= EU_CPR_BENCHMARKS["excellent"]:
        return "excellent"
    if gwp_per_m2_year <= EU_CPR_BENCHMARKS["good"]:
        return "good"
    if gwp_per_m2_year <= EU_CPR_BENCHMARKS["acceptable"]:
        return "acceptable"
    return "non-compliant"


def _get_position_co2(pos: Any) -> dict[str, Any] | None:
    """Extract stored CO2 data from position metadata, or auto-detect."""
    meta = pos.metadata_ if hasattr(pos, "metadata_") else (pos.metadata or {})
    if isinstance(meta, dict) and "co2" in meta:
        return meta["co2"]
    return None


# ── Resource Summary ──────────────────────────────────────────────────────────


@router.get(
    "/boqs/{boq_id}/resource-summary/",
    response_model=ResourceSummaryResponse,
    summary="Get resource summary",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_resource_summary(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> ResourceSummaryResponse:
    """Aggregate all resources across a BOQ's positions.

    Loads every position's ``metadata_.resources`` list, combines resources
    that share the same (name, type) key, sums quantities and costs, and
    groups totals by resource type (material, labor, equipment, etc.).

    When a position has no explicit resources in metadata, falls back to
    looking up the matching cost item from the database and using its
    ``components`` list as the resource data.

    Returns:
        ResourceSummaryResponse with per-type counts/totals and a flat
        resource list sorted by total_cost descending.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_with_positions(boq_id)

    # Resolve the project's base currency + FX table so resources priced in a
    # foreign currency are converted to the base before they are aggregated.
    # Without this the per-type totals and grand_total would blend currencies
    # (adding raw EUR and USD numbers). Mirrors BOQService.get_cost_breakdown;
    # a foreign currency with no FX rate is left in its own units (never zeroed).
    base_currency, fx_map = await service.get_export_fx(boq_id)
    _base_cur = (base_currency or "").strip().upper()

    # Aggregation key: (name_lower, type_lower) → accumulator
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    # Foreign-currency money that reached ``grand_total`` without conversion,
    # keyed by the currency it is still in. Populated by ``_add_resource``.
    unconverted: dict[str, float] = {}

    def _add_resource(
        raw: dict[str, Any],
        pos_id: str,
        pos_qty: float = 1.0,
        resource_idx: int | None = None,
    ) -> None:
        """Add a single resource dict to the aggregation map.

        ``resource_idx`` is captured so the frontend can fan a re-pick out
        to every (position, slot) where this aggregated resource lives.
        It is ``None`` only for synthetic resources derived from
        ``position.description`` (no real slot to patch).
        """
        name = str(raw.get("name", raw.get("code", ""))).strip()
        rtype = str(raw.get("type", "other")).strip().lower()
        if not name:
            return

        unit = str(raw.get("unit", "")).strip()
        try:
            qty = float(raw.get("quantity", 1.0))
            rate = float(raw.get("unit_rate", 0))
        except (ValueError, TypeError):
            return

        cost = qty * rate * max(pos_qty, 1.0)
        # Convert this resource's subtotal into the project base currency
        # before aggregating, so mixed-currency BOQs never blend raw numbers.
        # A foreign currency whose rate is missing/non-positive is left in its
        # own units (deterministic, never zeroed) - same policy as
        # BOQService._resource_total_in_base.
        #
        # That amount still enters ``grand_total``, so it is recorded here in
        # the currency it is still denominated in. The total is unchanged by
        # this; what changes is that the response can now say how much of it
        # was never converted, instead of leaving the reader to assume none of
        # it. The missing-rate warning elsewhere carries the code only, and a
        # code without an amount cannot be weighed.
        # The policy itself now lives in ``resource_fx_factor`` rather than
        # being written out again here. This block previously carried its own
        # copy, including an ``and fx_map`` guard that skipped the whole branch
        # when a project had no FX table at all - which is the case where the
        # most value goes unconverted, and so the worst one to stay silent
        # about. Conversion behaviour is unchanged, since no rate is no rate.
        rcur = str(raw.get("currency") or "").strip().upper()
        factor = resource_fx_factor(rcur, _base_cur, fx_map)
        if factor is None:
            unconverted[rcur] = unconverted.get(rcur, 0.0) + cost
        else:
            cost = cost * factor
        key = (name.lower(), rtype)

        if key not in agg:
            agg[key] = {
                "name": name,
                "type": rtype,
                "unit": unit,
                "total_quantity": 0.0,
                "total_cost": 0.0,
                "rates": [],
                "positions": set(),
                # Variant surface - first-seen wins for the catalog/stats,
                # since variants are intrinsic to the abstract resource.
                "available_variants": None,
                "variant_stats": None,
                "currency": None,
                "resource_code": None,
                # Distinct (label, default) tuples observed across positions:
                # if all entries agree we surface that pick; mixed → "__mixed__".
                "variant_labels": set(),
                "variant_defaults": set(),
                "position_refs": [],
            }

        entry = agg[key]
        entry["total_quantity"] += qty * max(pos_qty, 1.0)
        entry["total_cost"] += cost
        entry["rates"].append(rate)
        entry["positions"].add(pos_id)

        # Capture variant catalog / stats / currency / code on first sighting.
        avail = raw.get("available_variants")
        if entry["available_variants"] is None and isinstance(avail, list) and len(avail) >= 2:
            entry["available_variants"] = avail
        vstats = raw.get("variant_stats") or raw.get("available_variant_stats")
        if entry["variant_stats"] is None and isinstance(vstats, dict):
            entry["variant_stats"] = vstats
        cur = raw.get("currency")
        if entry["currency"] is None and isinstance(cur, str) and cur:
            entry["currency"] = cur
        rc = raw.get("code")
        if entry["resource_code"] is None and isinstance(rc, str) and rc.strip():
            entry["resource_code"] = rc.strip()

        # Track current pick / default per position so the UI can show a
        # consistent pill (or flag "mixed" when positions disagree).
        variant = raw.get("variant")
        if isinstance(variant, dict):
            label = variant.get("label")
            if isinstance(label, str) and label:
                entry["variant_labels"].add(label)
        else:
            entry["variant_labels"].add("__unset__")
        vdef = raw.get("variant_default")
        if isinstance(vdef, str) and vdef in ("mean", "median"):
            entry["variant_defaults"].add(vdef)

        # Record a pointer back to this exact resource slot for fan-out
        # re-pick. Skip for synthetic rows (resource_idx is None) - they
        # have no slot to patch.
        if resource_idx is not None:
            entry["position_refs"].append(ResourcePositionRef(position_id=pos_id, resource_idx=resource_idx))

    for pos in boq_data.positions:
        meta = pos.metadata or {}
        resources = meta.get("resources")
        pos_qty = float(pos.quantity or 0) if hasattr(pos, "quantity") else 1.0

        if isinstance(resources, list) and len(resources) > 0:
            for idx, raw in enumerate(resources):
                if not isinstance(raw, dict):
                    continue
                _add_resource(raw, str(pos.id), resource_idx=idx)
        else:
            # Fast heuristic: classify by description and create a synthetic resource
            desc = pos.description or ""
            if not desc.strip():
                continue
            rate = float(pos.unit_rate or 0) if hasattr(pos, "unit_rate") else 0.0
            total = rate * max(pos_qty, 1.0)
            if total <= 0:
                continue
            cat = BOQService._classify_position_category(desc)
            _add_resource(
                {
                    "name": desc[:80],
                    "type": cat,
                    "unit": str(getattr(pos, "unit", "") or ""),
                    "quantity": pos_qty,
                    "unit_rate": rate,
                },
                str(pos.id),
            )

    # Build flat resource list sorted by total_cost descending
    from decimal import ROUND_HALF_UP as _RHU2
    from decimal import Decimal as _Dec2

    _Q2_RATE = _Dec2("0.01")
    resource_items: list[ResourceSummaryItem] = []
    for entry in agg.values():
        rates_list: list[float] = entry["rates"]
        # Quantity-weighted unit rate so avg_unit_rate * total_quantity
        # reconciles with total_cost. Fall back to the unweighted arithmetic
        # mean only when total_quantity is zero (no quantity to weight by).
        total_qty = entry["total_quantity"]
        if total_qty:
            avg_rate = _Dec2(str(entry["total_cost"])) / _Dec2(str(total_qty))
        else:
            avg_rate = _Dec2(str(sum(rates_list) / len(rates_list))) if rates_list else _Dec2("0")
        avg_rate = avg_rate.quantize(_Q2_RATE, rounding=_RHU2)

        # Resolve consensus pick across positions:
        #   * single non-"__unset__" label  → that pick
        #   * many                          → "__mixed__"
        #   * only "__unset__"              → None (no explicit pick)
        labels: set[str] = entry["variant_labels"]
        explicit_labels = labels - {"__unset__"}
        if len(explicit_labels) == 1 and "__unset__" not in labels:
            current_label = next(iter(explicit_labels))
        elif len(explicit_labels) >= 2:
            current_label = "__mixed__"
        else:
            current_label = None

        defaults: set[str] = entry["variant_defaults"]
        variant_default = next(iter(defaults)) if len(defaults) == 1 else None

        resource_items.append(
            ResourceSummaryItem(
                name=entry["name"],
                type=entry["type"],
                unit=entry["unit"],
                total_quantity=round(entry["total_quantity"], 3),
                avg_unit_rate=avg_rate,
                total_cost=round(entry["total_cost"], 2),
                positions_used=len(entry["positions"]),
                available_variants=entry["available_variants"],
                variant_stats=entry["variant_stats"],
                current_variant_label=current_label,
                variant_default=variant_default,
                # Totals are now base-currency denominated (foreign resources
                # were converted above), so report the base currency; fall back
                # to the first-seen resource currency when no base is set.
                currency=_base_cur or entry["currency"],
                resource_code=entry["resource_code"],
                position_refs=entry["position_refs"],
            )
        )

    # v3 §10 - item.total_cost is Decimal now; sort key still works.
    resource_items.sort(key=lambda r: r.total_cost, reverse=True)

    # Dedupe variant pickers across summary rows. Two collapse scenarios:
    #   1. Two rows share the same ``resource_code`` (CWICR
    #      KADX_KATO_KAKASA_KATO: two component rows under KALI-RI-KATO-KANE
    #      with identical 3-variant catalogs).
    #   2. Two rows carry the same variant-label set even with different
    #      codes - happens when a position persisted the synthetic top-level
    #      resource alongside a component that mirrors it (BG_SOFIA shape:
    #      "Стоманени конструкции" appears as both the cost item's top
    #      variants and as component[0]).
    # In both cases strip ``available_variants`` / ``variant_stats`` from
    # secondary rows so the UI only renders one ▾N picker per unique
    # catalog. Picker fan-out via ``position_refs`` covers all linked
    # positions already.
    seen_codes: set[str] = set()
    seen_hashes: set[str] = set()
    for it in resource_items:
        if not it.available_variants:
            continue
        label_hash = "|".join((v.get("label") or "").strip() for v in it.available_variants if isinstance(v, dict))
        already = (it.resource_code and it.resource_code in seen_codes) or (label_hash and label_hash in seen_hashes)
        if already:
            it.available_variants = None
            it.variant_stats = None
            it.current_variant_label = None
            it.variant_default = None
        else:
            if it.resource_code:
                seen_codes.add(it.resource_code)
            if label_hash:
                seen_hashes.add(label_hash)

    # v3 §10 - totals stay in Decimal so cents don't drift. ABC percentages
    # are ratios (0-100) and stay float - they index into the response's
    # ``abc_percentage`` field which is still float.
    from decimal import ROUND_HALF_UP as _RHU
    from decimal import Decimal as _Dec

    _Q2 = _Dec("0.01")
    Decimal = _Dec  # alias for clarity in the rest of this block

    # Build by_type summary
    by_type: dict[str, ResourceTypeSummary] = {}
    for item in resource_items:
        if item.type not in by_type:
            by_type[item.type] = ResourceTypeSummary(count=0, total_cost=Decimal("0"))
        by_type[item.type].count += 1
        by_type[item.type].total_cost = (by_type[item.type].total_cost + item.total_cost).quantize(_Q2, rounding=_RHU)

    # Issue #106 - Pareto / ABC analysis. Items are already sorted by total_cost
    # descending above, so we walk the cumulative percentage and assign the
    # standard 80/15/5 buckets. The thresholds are conventional, not
    # ISO-prescribed; they match the user's "what hurts the budget most" intent
    # (A = ~top 20 % of items that drive ~80 % of cost). When grand_total is 0
    # (e.g. fresh BOQ with no rates yet) we skip ABC entirely so we don't
    # divide by zero.
    grand_total: Decimal = sum((it.total_cost for it in resource_items), start=Decimal("0")).quantize(
        _Q2, rounding=_RHU
    )
    if grand_total > 0:
        cumulative = 0.0
        gt_f = float(grand_total)
        for item in resource_items:
            pct = (float(item.total_cost) / gt_f) * 100.0
            item.abc_percentage = round(pct, 2)
            # Classify on the cumulative percentage *before* adding this
            # item, then advance the running total. Standard Pareto: the
            # item that crosses the 80 % boundary still belongs to A (A
            # items are the top run that cumulatively reach ~80 % of cost).
            # The previous code incremented first and compared after, so an
            # item taking the cumulative from 75 % to 85 % was demoted to B
            # even though it is part of the 80 % cohort - contradicting this
            # very comment and under-counting the A bucket.
            if cumulative < 80.0:
                item.abc_class = "A"
            elif cumulative < 95.0:
                item.abc_class = "B"
            else:
                item.abc_class = "C"
            cumulative += pct

    return ResourceSummaryResponse(
        total_resources=len(resource_items),
        by_type=by_type,
        resources=resource_items,
        grand_total=grand_total,
        # Quantised with the same quantum AND the same rounding mode as
        # ``grand_total`` just above. A reader subtracting one from the other
        # is the whole point of publishing it, and two figures rounded
        # differently do not subtract cleanly.
        unconverted={
            code: Decimal(str(amount)).quantize(_Q2, rounding=_RHU) for code, amount in sorted(unconverted.items())
        },
    )


@router.post(
    "/boqs/{boq_id}/enrich-resources/",
    summary="Enrich position resources",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def enrich_resources(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Auto-populate metadata.resources for positions that don't have them.

    For each position without explicit resources:
    1. If metadata has cost_item_code → look up cost item → copy components
    2. Else → fuzzy match by description via _lookup_cost_item_components

    Returns count of enriched positions. A locked bill is refused with 409.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    await service._ensure_boq_writable(boq_id)
    boq_data = await service.get_boq_with_positions(boq_id)
    cost_repo = CostItemRepository(session)
    enriched_count = 0
    total_positions = 0

    for pos in boq_data.positions:
        # Skip sections (positions with children / no unit)
        if not pos.unit:
            continue
        total_positions += 1

        # Pydantic strips the trailing underscore from the SQLAlchemy
        # column name - PositionResponse exposes it as `metadata`.
        raw_meta = getattr(pos, "metadata", None) or getattr(pos, "metadata_", None)
        meta = dict(raw_meta) if raw_meta else {}
        existing_resources = meta.get("resources")
        if isinstance(existing_resources, list) and len(existing_resources) > 0:
            continue  # Already has resources

        # Try lookup by cost_item_code first
        components: list[dict[str, Any]] = []
        cost_item_code = meta.get("cost_item_code")
        if cost_item_code:
            try:
                items, _, _ = await cost_repo.search(q=str(cost_item_code), limit=1)
                if items and items[0].components:
                    raw = items[0].components
                    if isinstance(raw, str):
                        import json as _json

                        raw = _json.loads(raw)
                    if isinstance(raw, list):
                        components = raw
            except Exception:
                logger.debug("Assembly expand: component lookup by code failed", exc_info=True)

        # Fallback: lookup by description
        if not components:
            components = await BOQService._lookup_cost_item_components(cost_repo, pos.description or "")

        if components:
            resources = []
            for c in components:
                res = {
                    "name": c.get("name", ""),
                    "code": c.get("code", ""),
                    "type": c.get("type", "other"),
                    "unit": c.get("unit", ""),
                    "quantity": float(c.get("quantity", 0)),
                    "unit_rate": float(c.get("unit_rate", 0)),
                    "total": float(c.get("cost", 0)) or float(c.get("quantity", 0)) * float(c.get("unit_rate", 0)),
                }
                resources.append(res)

            meta["resources"] = resources
            await service.position_repo.update_fields(pos.id, metadata_=meta)
            enriched_count += 1

    await session.commit()

    return {
        "enriched_count": enriched_count,
        "total_positions": total_positions,
    }


@router.get(
    "/epd-materials/",
    summary="List EPD materials",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_epd_materials(
    category: str | None = Query(default=None, description="Filter by category"),
    search: str | None = Query(default=None, description="Search by name or ID"),
) -> dict[str, Any]:
    """List available EPD materials with optional filtering."""
    materials = search_epd_materials(category=category, query=search)
    return {
        "materials": materials,
        "categories": EPD_CATEGORIES,
        "total": len(materials),
    }


@router.post(
    "/boqs/{boq_id}/enrich-co2/",
    response_model=CO2EnrichResponse,
    summary="Enrich BOQ with CO2 data",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def enrich_co2(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> CO2EnrichResponse:
    """Auto-detect EPD materials for all BOQ positions and store CO2 data.

    Loops through positions, matches descriptions to the 77 EPD materials,
    calculates GWP totals, and stores results in position metadata.
    Skips positions that already have manually assigned CO2 data. A locked
    bill is refused with 409.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    await service._ensure_boq_writable(boq_id)
    boq_data = await service.get_boq_with_positions(boq_id)
    enriched = 0
    skipped = 0
    total = 0

    for pos in boq_data.positions:
        if not pos.unit:
            continue  # Skip section headers
        total += 1

        # Same Pydantic-vs-ORM duality as enrich-resources above.
        raw_meta = getattr(pos, "metadata", None) or getattr(pos, "metadata_", None)
        meta = dict(raw_meta) if raw_meta else {}
        existing_co2 = meta.get("co2", {})

        # Skip manually assigned (source=manual)
        if existing_co2.get("source") == "manual":
            skipped += 1
            continue

        epd = detect_epd_material(pos.description)
        if epd is None:
            skipped += 1
            continue

        qty = float(pos.quantity) if pos.quantity else 0.0
        gwp_total = qty * epd["gwp"]

        meta["co2"] = {
            "epd_id": epd["id"],
            "epd_name": epd["name"],
            "category": epd["category"],
            "gwp_per_unit": epd["gwp"],
            "gwp_total": round(gwp_total, 2),
            "unit": epd["unit"],
            "source": "auto",
            "stages": epd["stages"],
            "data_source": epd["source"],
        }
        await service.position_repo.update_fields(pos.id, metadata_=meta)
        enriched += 1

    await session.commit()
    return CO2EnrichResponse(enriched=enriched, skipped=skipped, total=total)


@router.put(
    "/positions/{position_id}/co2/",
    summary="Assign CO2 data to position",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def assign_position_co2(
    position_id: uuid.UUID,
    payload: CO2AssignRequest,
    session: SessionDep,
    _user_id: CurrentUserId,
    auth_payload: CurrentUserPayload,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Manually assign an EPD material to a BOQ position.

    Updates the position's metadata with CO2 data from the specified EPD material.
    A position in a locked bill is refused with 409.
    """
    from fastapi import HTTPException

    epd = EPD_INDEX.get(payload.epd_id)
    if not epd:
        raise HTTPException(
            status_code=404,
            detail=f"EPD material '{payload.epd_id}' not found. Use GET /epd-materials to list available materials.",
        )

    pos = await service.position_repo.get_by_id(position_id)
    if not pos:
        raise HTTPException(status_code=404, detail=translate("errors.position_not_found", locale=get_locale()))

    await _verify_boq_owner(session, pos.boq_id, _user_id, auth_payload)
    await service._ensure_boq_writable(pos.boq_id)

    meta = dict(pos.metadata_) if pos.metadata_ else {}
    qty = float(pos.quantity) if pos.quantity else 0.0
    gwp_total = qty * epd["gwp"]

    meta["co2"] = {
        "epd_id": epd["id"],
        "epd_name": epd["name"],
        "category": epd["category"],
        "gwp_per_unit": epd["gwp"],
        "gwp_total": round(gwp_total, 2),
        "unit": epd["unit"],
        "source": "manual",
        "stages": epd["stages"],
        "data_source": epd["source"],
    }
    await service.position_repo.update_fields(position_id, metadata_=meta)
    await session.commit()

    return {"status": "ok", "co2": meta["co2"]}


@router.get(
    "/boqs/{boq_id}/sustainability/",
    response_model=SustainabilityResponse,
    summary="Get sustainability analysis",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_sustainability(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    area_m2: float = Query(default=0.0, ge=0.0, description="Project gross floor area in m2"),
    service: BOQService = Depends(_get_service),
) -> SustainabilityResponse:
    """Calculate CO2 emissions for a BOQ using EPD data.

    Two-pass approach:
    1. Use stored metadata.co2 data (from enrich-co2 or manual assignment)
    2. Fall back to auto-detection for positions without stored CO2

    Returns per-position detail, category breakdown, benchmarks, and EU CPR compliance.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_with_positions(boq_id)

    positions_detail: list[PositionCO2Detail] = []
    category_totals: dict[str, dict[str, Any]] = {}  # category -> {co2, qty, count}
    positions_matched = 0
    enriched_count = 0
    total_positions = 0

    for pos in boq_data.positions:
        if not pos.unit:
            continue  # Skip section headers
        total_positions += 1
        qty = float(pos.quantity) if pos.quantity else 0.0

        # Try stored CO2 data first
        stored = _get_position_co2(pos)
        if stored and stored.get("epd_id"):
            epd_id = stored["epd_id"]
            epd_name = stored.get("epd_name", "")
            gwp_per_unit = float(stored.get("gwp_per_unit", 0))
            gwp_total = qty * gwp_per_unit  # Recalculate with current quantity
            category = stored.get("category", "")
            source = "enriched" if stored.get("source") != "manual" else "manual"
            enriched_count += 1
            positions_matched += 1
        else:
            # Auto-detect fallback
            epd = detect_epd_material(pos.description)
            if epd:
                epd_id = epd["id"]
                epd_name = epd["name"]
                gwp_per_unit = epd["gwp"]
                gwp_total = qty * gwp_per_unit
                category = epd["category"]
                source = "auto-detected"
                positions_matched += 1
            else:
                epd_id = None
                epd_name = None
                gwp_per_unit = 0.0
                gwp_total = 0.0
                category = ""
                source = "none"

        positions_detail.append(
            PositionCO2Detail(
                position_id=str(pos.id),
                ordinal=pos.ordinal,
                description=pos.description[:120],
                quantity=qty,
                unit=pos.unit,
                epd_id=epd_id,
                epd_name=epd_name,
                gwp_per_unit=round(gwp_per_unit, 4),
                gwp_total=round(gwp_total, 2),
                category=category,
                source=source,
            )
        )

        # Accumulate by category
        if category and gwp_total != 0:
            if category not in category_totals:
                cat_info = next((c for c in EPD_CATEGORIES if c["id"] == category), {})
                category_totals[category] = {
                    "label": cat_info.get("label", category),
                    "co2": 0.0,
                    "qty": 0.0,
                    "count": 0,
                    "unit": pos.unit,
                }
            category_totals[category]["co2"] += gwp_total
            category_totals[category]["qty"] += qty
            category_totals[category]["count"] += 1

    total_co2_kg = sum(ct["co2"] for ct in category_totals.values())
    total_co2_tons = total_co2_kg / 1000.0
    abs_total = sum(abs(ct["co2"]) for ct in category_totals.values()) or 1.0

    # Build breakdown sorted by absolute CO2 descending
    breakdown: list[CO2MaterialBreakdown] = []
    for cat, info in sorted(category_totals.items(), key=lambda x: abs(x[1]["co2"]), reverse=True):
        breakdown.append(
            CO2MaterialBreakdown(
                material=info["label"],
                category=cat,
                quantity=round(info["qty"], 2),
                unit=info["unit"],
                co2_kg=round(info["co2"], 1),
                percentage=round(abs(info["co2"]) / abs_total * 100, 1),
                positions_count=info["count"],
            )
        )

    # Benchmark per m2 and rating
    benchmark: float | None = None
    rating = ""
    rating_label = ""
    eu_cpr_compliance = ""
    eu_cpr_gwp_per_m2_year: float | None = None

    if area_m2 > 0:
        benchmark = round(total_co2_kg / area_m2, 1)
        rating, rating_label = _co2_rating(benchmark)
        # EU CPR uses annualized value (50-year reference service period)
        eu_cpr_gwp_per_m2_year = round(total_co2_kg / area_m2 / 50, 2)
        eu_cpr_compliance = _eu_cpr_compliance(eu_cpr_gwp_per_m2_year)

    # Data quality
    if enriched_count == positions_matched and enriched_count > 0:
        data_quality = "enriched"
    elif enriched_count > 0:
        data_quality = "mixed"
    else:
        data_quality = "estimated"

    return SustainabilityResponse(
        total_co2_kg=round(total_co2_kg, 1),
        total_co2_tons=round(total_co2_tons, 2),
        breakdown=breakdown,
        benchmark_per_m2=benchmark,
        rating=rating,
        rating_label=rating_label,
        project_area_m2=area_m2 if area_m2 > 0 else None,
        positions_analyzed=total_positions,
        positions_matched=positions_matched,
        lifecycle_stages="A1-A3",
        data_quality=data_quality,
        positions_detail=positions_detail,
        eu_cpr_compliance=eu_cpr_compliance,
        eu_cpr_gwp_per_m2_year=eu_cpr_gwp_per_m2_year,
    )


# ── Cost Breakdown ──────────────────────────────────────────────────────────


_COST_BREAKDOWN_TTL_CACHE: dict[str, tuple[float, Any]] = {}


@router.get(
    "/boqs/{boq_id}/cost-breakdown/",
    response_model=CostBreakdownResponse,
    summary="Get cost breakdown",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_cost_breakdown(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> CostBreakdownResponse:
    """Get a cost breakdown for a BOQ split by resource category."""
    import time as _time
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    bk = str(boq_id)
    now_m = _time.monotonic()
    hit = _COST_BREAKDOWN_TTL_CACHE.get(bk)
    if hit and (now_m - hit[0]) < 8.0:
        return hit[1]
    res = await service.get_cost_breakdown(boq_id)
    _COST_BREAKDOWN_TTL_CACHE[bk] = (now_m, res)
    return res


@router.get(
    "/price-analysis/presets/",
    summary="Presentation presets a price analysis can be read in",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def list_price_analysis_presets() -> dict[str, Any]:
    """Return every presentation preset, straight from the preset table.

    A price analysis is a document handed to somebody who expects it in their
    own market's shape, so the product offers a switch between those shapes.
    The list behind that switch was written out by hand in the frontend and
    named two of the six presets, the international one and the German EFB
    sheets; the UK, US, Hungarian and cost-plus presets existed, were complete,
    and could not be reached from the interface at all. A hand-kept copy of a
    table that lives in the backend goes stale in exactly that direction, and
    it did.

    Each entry is the preset's own ``to_dict``: its name, its English label,
    the stable i18n key for that label, the market it is written for, and its
    resource kinds in the preset's own display order with a label and an i18n
    key each. The order matters and is not decoration: the Hungarian sheet
    opens with material rather than labour, because that is the column order
    the Hungarian client reads a tender against.
    """
    from app.modules.price_breakdown import PRESETS

    return {"presets": [preset.to_dict() for preset in PRESETS.values()]}


@router.get(
    "/positions/{position_id}/price-analysis/",
    summary="Unit-price breakdown for a position",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def get_position_price_analysis(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    fmt: str = Query(default="json", alias="format"),
    preset: str | None = Query(
        default=None,
        description=(
            "Presentation preset, one of: "
            f"{', '.join(sorted(PRICE_BREAKDOWN_PRESETS))}. "
            "Omit it to resolve the preset from the project's own country."
        ),
    ),
    service: BOQService = Depends(_get_service),
) -> StreamingResponse | dict[str, Any]:
    """Return the detailed unit-price breakdown (price analysis) of a position.

    Splits the unit rate into labour, material, machinery, equipment,
    subcontract and other, then stacks the BoQ overhead and profit markups, so
    an estimator can see and justify how the rate is built.
    ``format=markdown`` streams a readable table.

    Omitting ``preset`` means "decide from the project" rather than "use the
    international one". A price analysis is a document an estimator hands to
    somebody who expects it in their own market's shape, and reading a
    Hungarian bill as a single unit rate rather than as anyag and dij is not a
    translation of that bill but a different document. The preset that does
    this has shipped since the Hungarian pack landed and nothing chose it: the
    default was the international preset by name, so a Hungarian estimator got
    the international shape unless they knew the preset's own slug. A market
    with no preset of its own still gets the international one, which is what
    every caller used to get.

    The list of preset names is read from the preset table rather than written
    out here, because it was written out here: the docstring named exactly one
    of the six, the German sheet, and had never mentioned the UK, US, Hungarian
    or cost-plus presets at all.

    Reads the resource split already stored on the position
    (``metadata.resources``); positions without one show the whole rate as a
    single line so the sheet always renders.
    """
    from app.modules.price_breakdown import (
        efb_221_view,
        from_position,
        get_preset,
        preset_for_country,
        render_markdown,
    )

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    markups = await service.markup_repo.list_for_boq(existing.boq_id)
    markup_dicts = [{"category": m.category, "markup_type": m.markup_type, "percentage": m.percentage} for m in markups]
    position_dict = {
        "ordinal": existing.ordinal,
        "reference_code": getattr(existing, "reference_code", None),
        "description": existing.description,
        "unit": existing.unit,
        "quantity": existing.quantity,
        "unit_rate": existing.unit_rate,
        "metadata_": existing.metadata_ or {},
    }
    breakdown = from_position(position_dict, markups=markup_dicts)

    if preset is None:
        project = await service.project_for_boq(existing.boq_id)
        preset = preset_for_country(getattr(project, "country_code", None))

    if fmt == "markdown":
        text = render_markdown(breakdown, preset=preset)
        safe = str(existing.ordinal or "position").replace("/", "-").replace(" ", "_")
        return StreamingResponse(
            io.BytesIO(text.encode("utf-8")),
            media_type="text/markdown",
            headers={"Content-Disposition": attachment_disposition(f"price_analysis_{safe}.md")},
        )

    result = breakdown.to_dict()
    # Say which preset produced this. The caller may have omitted it and let
    # the project's country decide, and without this the answer is invisible:
    # nothing else in the payload differs between presets except the ``efb``
    # block, so a reader could not tell a Hungarian sheet from an international
    # one. It also carries the preset's own per-kind wording and display order,
    # which is the whole of what a preset is for a JSON reader.
    result["preset"] = get_preset(preset).to_dict()
    # Say what the stored split actually IS: a УСН norm recipe, an observed
    # contractor анализ, or neither. A precedent-applied line carries no
    # norm_jifwr at all, and without this the sheet shows numbers whose
    # origin the operator cannot see - the precedent's own name + source
    # document is the provenance the apply recorded.
    _pos_meta = existing.metadata_ or {}
    _na = _pos_meta.get("norm_analysis") or {}
    _prec = _na.get("precedent")
    _applied_jifwr = _pos_meta.get("norm_jifwr") or _na.get("jifwr")
    if _prec:
        result["norm_source"] = {
            "kind": "precedent",
            "id": _prec.get("id"),
            "name": _prec.get("name"),
            "unit": _prec.get("unit"),
            "source_doc": _prec.get("source_doc"),
            "instance_count": _prec.get("instance_count"),
        }
    elif _applied_jifwr:
        from app.modules.norm_expansion import gaudi_analysis as _ga

        _task = await _ga.norm_by_jifwr(session, _applied_jifwr)
        result["norm_source"] = {
            "kind": "norm",
            "jifwr": _applied_jifwr,
            "name": (_task or {}).get("name"),
            "unit": (_task or {}).get("unit"),
        }
    else:
        result["norm_source"] = None
    if preset == "efb":
        result["efb"] = efb_221_view(breakdown)
    return result


# ---------------------------------------------------------------------------
# Norm-derived analysis (УСН recipe -> resource split -> себестойност)
# ---------------------------------------------------------------------------


def _norm_markups(markup_dicts: list[dict[str, Any]]) -> dict[str, str]:
    """Percentage markups by category, the same read the analysis uses."""
    from app.modules.price_breakdown.mapping import _markup_pct

    return {
        "overhead_pct": str(_markup_pct(markup_dicts, "overhead")),
        "risk_pct": str(_markup_pct(markup_dicts, "risk")),
        "profit_pct": str(_markup_pct(markup_dicts, "profit")),
    }


def _norm_component_rows(
    explosion: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Split explosion components into breakdown dicts and unpriced keys."""
    priced: list[dict[str, Any]] = []
    missing: list[str] = []
    for c in explosion["components"]:
        if c["rate"] is None:
            missing.append(f"{c['kod']}|{c['group_id']}")
            continue
        priced.append({
            "kind": c["kind"],
            "description": c["name"],
            "quantity": c["quantity"],
            "unit_cost": c["rate"],
            "unit": c["unit"],
            "amount": c["amount"],
        })
    return priced, missing


_NORM_DISCOVERY_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


@router.get(
    "/positions/{position_id}/norm-analysis/",
    summary="УСН norm-derived resource analysis for a position",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def get_position_norm_analysis(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    jifwr: str | None = Query(
        default=None,
        description="Explode this norm шифър instead of the stored/best match.",
    ),
    authority: str | None = Query(
        default=None,
        description="Authority-assigned шифър to verify against (KCC code column).",
    ),
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Derive a себестойност breakdown from the УСН norm library.

    Matches the position's description against ``oe_norm_task`` and reports
    the scored candidate norms; when a шифър is chosen (``?jifwr=``, else a
    previously applied one, else the best unit-compatible candidate), its
    recipe is exploded into per-resource rows: per-unit quantities, the
    mapped rate where the res→corpus map resolved one, and the candidate
    shortlist where it did not. Unpriced resources are reported, never
    zero-filled - the derived totals state which lines they cover. This is
    the read behind the "Анализ на цената" derive view; applying the split
    is the POST next door.
    """
    from app.modules.norm_expansion import gaudi_analysis
    from sqlalchemy import text as _sql

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    # The section headers above the line carry the work family the bill
    # itself may not repeat ("Демонтажни работи", "III. Електромонтажни
    # работи"): walk parent_id up and collect every ancestor's title. The
    # nearest is the matcher's context; all of them anchor the norm books
    # the family lives in.
    from app.modules.boq.service import SECTION_UNITS as _SECTION_UNITS

    section_context: str | None = None
    section_headers: list[str] = []
    ancestor_id = existing.parent_id
    for _ in range(6):
        if ancestor_id is None:
            break
        ancestor = await service.position_repo.get_by_id(ancestor_id)
        if ancestor is None:
            break
        if (ancestor.unit or "").strip().lower() in _SECTION_UNITS:
            if section_context is None:
                section_context = ancestor.description
            if ancestor.description:
                section_headers.append(ancestor.description)
        ancestor_id = ancestor.parent_id

    catalog = await gaudi_analysis.book_catalog(session)
    # The operator's own book pick wins over the section-derived anchors -
    # a misfiled line ('Демонтаж кабелна кутия' under a demolition header)
    # gets books that never cover it, so the position stores its chosen
    # book_ids in metadata.norm_books and browsing scores the whole book.
    override_ids: frozenset[int] | None = None
    stored_books = (existing.metadata_ or {}).get("norm_books")
    if stored_books:
        override_ids = frozenset(
            int(b) for b in stored_books if str(b).isdigit()
        ) or None
    if override_ids is not None:
        anchored = [b for b in catalog if b["book_id"] in override_ids]
        anchored_ids = override_ids
        books_source = "operator"
    else:
        anchored = gaudi_analysis.anchor_books(section_headers, catalog)
        anchored_ids = frozenset(
            b["book_id"] for b in anchored if b["book_id"] is not None
        )
        books_source = "section"

    # The bill's Показатели: flat часова ставка + the СЕК percentages.
    boq_meta = (
        await session.execute(
            _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"),
            {"b": str(existing.boq_id)},
        )
    ).scalar() or {}
    sec_params, sec_params_declared = gaudi_analysis.sec_params_for_sheet(
        boq_meta, existing.metadata_
    )
    pos_currency = str(
        (existing.metadata_ or {}).get("position_currency")
        or (existing.metadata_ or {}).get("project_currency")
        or "EUR"
    )
    labor_rate = sec_params.get("labor_rate") if sec_params else None

    # Compound lines ('почистване; премахване; заравняване') are several
    # works in one position when separated by ';'. Comma-enumerated single
    # KCC lines ('Изкоп, натоварване и транспортиране') are answered by one
    # composite norm or precedent analysis without multiplying norm_candidates 4x.
    import copy as _copy

    _cls = existing.classification or {}
    _cls_raw = str(_cls.get("code") or _cls.get("nrm") or "").strip()
    _auth_raw = (authority or "").strip() or (
        (existing.metadata_ or {}).get("authority_jifwr") or _cls_raw or ""
    ).strip()
    _disc_key = (
        (existing.description or "").strip(),
        (existing.unit or "").strip(),
        section_context or "",
        tuple(sorted(anchored_ids)) if anchored_ids else (),
        tuple(sorted(override_ids)) if override_ids else None,
        _auth_raw,
    )
    _cached_disc = _NORM_DISCOVERY_CACHE.get(_disc_key)
    if _cached_disc is not None:
        element_texts = list(_cached_disc["element_texts"])
        candidates = _copy.deepcopy(_cached_disc["candidates"])
        elements = _copy.deepcopy(_cached_disc["elements"])
        supply = _copy.deepcopy(_cached_disc["supply"])
        authority_block = _copy.deepcopy(_cached_disc["authority_block"])
    else:
        raw_desc = existing.description or ""
        element_texts = (
            gaudi_analysis.split_work_clauses(raw_desc)
            if ";" in raw_desc
            else [raw_desc]
        )
        candidates = await gaudi_analysis.norm_candidates(
            session, raw_desc, existing.unit,
            context=section_context, books=anchored_ids,
            books_only=override_ids,
            limit=40 if override_ids is not None else 12,
        )
        if len(element_texts) > 1:
            elements = [
                {
                    "text": el,
                    "candidates": await gaudi_analysis.norm_candidates(
                        session, el, existing.unit,
                        context=section_context, books=anchored_ids,
                        books_only=override_ids,
                        limit=40 if override_ids is not None else 12,
                    ),
                }
                for el in element_texts
            ]
        else:
            elements = [{"text": element_texts[0] if element_texts else "", "candidates": candidates}]
        supply = await gaudi_analysis.supply_candidates(
            session, raw_desc, existing.unit
        )

        _auth_custom = _auth_raw.startswith("*")
        auth_jifwr = _auth_raw.lstrip("*").strip()
        authority_block = None
        if auth_jifwr:
            auth_task = await gaudi_analysis.norm_by_jifwr(session, auth_jifwr)
            if auth_task is not None:
                auth_task = {
                    **auth_task,
                    "authority": True,
                    "unit_compatible": gaudi_analysis.norm_unit_compatible(
                        auth_task["unit"], existing.unit
                    ),
                    "score": None,
                }
                candidates = [c for c in candidates if c["jifwr"] != auth_jifwr]
                candidates.insert(0, auth_task)
                for el in elements:
                    found = False
                    for c in el["candidates"]:
                        if c["jifwr"] == auth_jifwr:
                            c["authority"] = True
                            found = True
                        else:
                            for v in c.get("variants") or []:
                                if v["jifwr"] == auth_jifwr:
                                    v["authority"] = True
                    if not found:
                        el["candidates"] = [auth_task] + el["candidates"]
                authority_block = {
                    "jifwr": _auth_raw,
                    "in_book": True,
                    "custom": _auth_custom,
                }
            else:
                family = (
                    []
                    if _auth_custom
                    else await gaudi_analysis.authority_family_candidates(
                        session, auth_jifwr
                    )
                )
                authority_block = {
                    "jifwr": _auth_raw,
                    "in_book": False,
                    "custom": _auth_custom,
                    "family": family,
                }
                for f in family:
                    f["score"] = None
                    f["unit_compatible"] = gaudi_analysis.norm_unit_compatible(
                        f["unit"], existing.unit
                    )
                fam_jifwrs = {f["jifwr"] for f in family}
                for c in candidates:
                    if c["jifwr"] in fam_jifwrs:
                        c["authority_family"] = True
                seen = {c["jifwr"] for c in candidates}
                candidates = [f for f in family if f["jifwr"] not in seen] + candidates
                for el in elements:
                    for c in el["candidates"]:
                        if c["jifwr"] in fam_jifwrs:
                            c["authority_family"] = True
                    eseen = {c["jifwr"] for c in el["candidates"]}
                    el["candidates"] = [
                        f for f in family if f["jifwr"] not in eseen
                    ] + el["candidates"]
        if len(_NORM_DISCOVERY_CACHE) > 2048:
            _NORM_DISCOVERY_CACHE.clear()
        _NORM_DISCOVERY_CACHE[_disc_key] = {
            "element_texts": list(element_texts),
            "candidates": _copy.deepcopy(candidates),
            "elements": _copy.deepcopy(elements),
            "supply": _copy.deepcopy(supply),
            "authority_block": _copy.deepcopy(authority_block),
        }

    stored = (existing.metadata_ or {}).get("norm_jifwr")
    stored_list = (existing.metadata_ or {}).get("norm_jifwrs") or (
        [stored] if stored else []
    )
    # ``?jifwr=a,,c`` previews a multi-norm allocation: slots pair
    # positionally with ``elements`` and stay sparse - an empty slot is
    # an element not yet allocated, previewed as a partial recipe.
    slots = [j.strip() for j in (jifwr or "").split(",")] if jifwr else []
    picked = [j for j in slots if j]
    preview = slots if len(slots) > 1 else picked
    if not preview and len(stored_list) > 1:
        preview = stored_list
    if len(elements) > 1 and not any(preview):
        # Compound line with nothing picked yet: preview each element's
        # best unit-compatible norm so the operator reviews a full
        # suggested allocation instead of a blank - still their call.
        preview = [
            next(
                (c["jifwr"] for c in el["candidates"] if c["unit_compatible"]),
                "",
            )
            for el in elements
        ]
    # A picked or stored шифър that never scored into the candidate list
    # still has to render in the dropdown - otherwise the select can't
    # display the operator's own browse pick or the applied norm. Inject
    # it flagged `picked`, score-less like the authority pin.
    inject: dict[int, list[str]] = {}
    if len(preview) > 1:
        for i, j in enumerate(preview[: len(elements)]):
            if j:
                inject.setdefault(i, []).append(j)
    for j in stored_list:
        if j and len(elements) == 1:
            inject.setdefault(0, []).append(j)
    if len(preview) == 1 and preview[0]:
        inject.setdefault(0, []).append(preview[0])
    for i, codes in inject.items():
        if i >= len(elements):
            break
        for j in codes:
            el_cands = elements[i]["candidates"]
            found = next((c for c in el_cands if c["jifwr"] == j), None)
            if found is None:
                # The pick may be a variant inside a family row - flag the
                # member and lift the family, never synthesize a second row.
                for c in el_cands:
                    hit = next(
                        (
                            v
                            for v in c.get("variants") or []
                            if v["jifwr"] == j
                        ),
                        None,
                    )
                    if hit is not None:
                        hit["picked"] = True
                        found = c
                        break
            if found is not None:
                # Already scored into the list: flag it and lift it to the
                # top - the operator's pick must be visible, not buried
                # under ranked options it beat.
                found["picked"] = True
                for v in found.get("variants") or []:
                    if v["jifwr"] == j:
                        # The rep is a copy of this member - flag the
                        # member too so the variant option renders ⌖.
                        v["picked"] = True
                el_cands.remove(found)
                el_cands.insert(0, found)
            else:
                t = await gaudi_analysis.norm_by_jifwr(session, j)
                if t is not None:
                    t["picked"] = True
                    t["score"] = None
                    t["unit_compatible"] = gaudi_analysis.norm_unit_compatible(
                        t["unit"], existing.unit
                    )
                    el_cands.insert(0, t)
            if len(elements) == 1:
                top = next((c for c in candidates if c["jifwr"] == j), None)
                if top is not None:
                    top["picked"] = True
                    candidates.remove(top)
                    candidates.insert(0, top)
                elif el_cands and el_cands[0]["jifwr"] == j:
                    candidates.insert(0, {**el_cands[0], "op_mismatch": False})

    chosen: str | None = None
    if len(preview) > 1:
        explosion = await gaudi_analysis.explode_allocations(
            session,
            [
                {"element": i, "jifwr": j}
                for i, j in enumerate(preview[: len(elements)])
                if j
            ],
            to_unit=existing.unit,
            labor_rate=labor_rate,
            labor_currency=pos_currency,
        )
    else:
        # The authority's own code outranks the best-score candidate when
        # the bill declared one - matching becomes verification.
        # Auto-explode floor: a compatible-but-weak norm (score under
        # _RESOLVE_FLOOR - vocabulary neighbours like shaft/flange work on
        # a знаци line) must not mint a recipe silently; the operator sees
        # the picker + precedent evidence and chooses explicitly. Rows a
        # recalled анализ anchored (resolved_by_analysis) and the stored
        # pick are observed mapping evidence - they keep auto-exploding.
        chosen = (preview[0] if preview else None) or stored or next(
            (c["jifwr"] for c in candidates
             if c["unit_compatible"] and c.get("authority")), None
        ) or next(
            (c["jifwr"] for c in candidates
             if c["unit_compatible"]
             and (
                 c.get("resolved_by_analysis")
                 or (c.get("score") or 0) >= gaudi_analysis._RESOLVE_FLOOR
             )), None
        )
        explosion = (
            await gaudi_analysis.explode_norm(
                session, chosen, to_unit=existing.unit,
                labor_rate=labor_rate, labor_currency=pos_currency,
            )
            if chosen
            else None
        )

    # When the line was last priced from an observed анализ, the split IS
    # that analysis - its stored rows plus the charge ladder it declared.
    # A norm preview under it would mislead (and applying it would swap
    # the анализ for a norm silently), so the derive view renders the
    # applied recipe until the operator deliberately picks a шифър.
    na_meta = (existing.metadata_ or {}).get("norm_analysis") or {}
    applied_prec = na_meta.get("precedent")
    preview_prec_id: str | None = None
    if (jifwr or "").strip().startswith("prec:"):
        preview_prec_id = (jifwr or "").strip()[5:].strip()
        jifwr = None
    if (applied_prec and not (jifwr or "").strip()) or preview_prec_id:
        target_prec_id = preview_prec_id or (str(applied_prec.get("id")) if applied_prec and applied_prec.get("id") else None)
        stored_rows = [] if preview_prec_id else ((existing.metadata_ or {}).get("resources") or [])
        charges = None if preview_prec_id else (na_meta.get("charges") or (applied_prec.get("charges") if applied_prec else None))
        prec_db_row = None
        if target_prec_id:
            prec_db_row = (
                await session.execute(
                    _sql(
                        "SELECT id, name, resources, charges, unit, total "
                        "FROM oe_norm_precedent WHERE id = :p"
                    ),
                    {"p": target_prec_id},
                )
            ).mappings().first()
            if prec_db_row and not charges:
                charges = prec_db_row["charges"] or {}
        charges = charges or {}
        comps: list[dict[str, Any]] = []
        cls_amounts: dict[str, Decimal] = {}
        direct_sum = Decimal("0")
        _KIND_TO_CLS = {
            "labor": "labor", "machinery": "machinery", "material": "materials",
            "service": "services", "transport": "transport",
            "assembly": "assembly", "other": "other",
        }
        for i, r in enumerate(stored_rows):
            if r.get("source") not in ("precedent_recipe", "delivered_object"):
                continue
            rtype = str(r.get("type") or "other")
            amt = _decimal_param(r.get("total")) or Decimal("0")
            if rtype not in ("overhead", "profit"):
                direct_sum += amt
                clsk = _KIND_TO_CLS.get(rtype, "other")
                cls_amounts[clsk] = cls_amounts.get(clsk, Decimal("0")) + amt
            comps.append(
                {
                    "kod": r.get("kod") or f"АНАЛОГ:{i}",
                    "group_id": 0,
                    "kind": rtype,
                    "name": r.get("name") or "",
                    "unit": r.get("unit") or "",
                    "quantity": str(r.get("quantity") or ""),
                    "rate": str(r.get("unit_rate")) if r.get("unit_rate") is not None else None,
                    "currency": r.get("currency") or pos_currency,
                    "amount": str(amt),
                    "ordinal": i,
                    "status": "resolved" if r.get("unit_rate") is not None else "unresolved",
                    "candidates": [],
                    "source": r.get("source"),
                    "norm_jifwr": r.get("norm_jifwr"),
                    "element": r.get("element"),
                    "koef": str(r.get("koef")) if r.get("koef") is not None else None,
                    "pct": str(r.get("pct")) if r.get("pct") is not None else None,
                    "base": str(r.get("base")) if r.get("base") is not None else None,
                }
            )
        has_ladder = any(
            str(r.get("type")) in ("overhead", "profit") for r in stored_rows
        )
        # Also merge any unpriced rows from norm_analysis.unpriced or hydrate full recipe from prec_db_row
        stored_by_kod = {str(c["kod"]): c for c in comps}
        if prec_db_row and (not comps or na_meta.get("unpriced") or preview_prec_id):
            prec_factor = gaudi_analysis.unit_rate_factor(
                prec_db_row["unit"] or (applied_prec.get("unit") if applied_prec else None), existing.unit
            ) or Decimal("1")
            _CLS_TO_KIND = {
                "labor": "labor", "machinery": "machinery", "materials": "material",
                "material": "material", "services": "service", "service": "service",
                "transport": "transport", "assembly": "assembly", "other": "other",
            }
            rebuilt_comps: list[dict[str, Any]] = []
            direct_sum = Decimal("0")
            cls_amounts = {}
            for i, pr in enumerate(prec_db_row["resources"] or []):
                kod_key = f"АНАЛОГ:{i}"
                if kod_key in stored_by_kod and not preview_prec_id:
                    sc = stored_by_kod[kod_key]
                    sc["ordinal"] = i
                    s_amt = _decimal_param(sc.get("amount")) or Decimal("0")
                    direct_sum += s_amt
                    clsk = _KIND_TO_CLS.get(str(sc.get("kind") or "other"), "other")
                    cls_amounts[clsk] = cls_amounts.get(clsk, Decimal("0")) + s_amt
                    rebuilt_comps.append(sc)
                    continue
                raw_cls = str(pr.get("cls") or pr.get("kind") or "other").lower()
                rtype = _CLS_TO_KIND.get(raw_cls, "other")
                q_val = (_decimal_param(pr.get("qty") or pr.get("quantity")) or Decimal("0")) * prec_factor
                k_val = _decimal_param(pr.get("koef")) or Decimal("1")
                r_val = _decimal_param(pr.get("rate"))
                amt_raw = _decimal_param(pr.get("amount"))
                eff_q = q_val * k_val
                if r_val is None and amt_raw is not None and eff_q > 0:
                    r_val = amt_raw / eff_q
                has_price = (r_val is not None and r_val > 0) or (amt_raw is not None and amt_raw > 0)
                if has_price:
                    amt = (amt_raw * prec_factor) if amt_raw is not None else (eff_q * (r_val or Decimal("0")))
                    direct_sum += amt
                    clsk = _KIND_TO_CLS.get(rtype, "other")
                    cls_amounts[clsk] = cls_amounts.get(clsk, Decimal("0")) + amt
                else:
                    r_val = None
                    amt = None
                rebuilt_comps.append(
                    {
                        "kod": kod_key,
                        "group_id": 0,
                        "kind": rtype,
                        "name": pr.get("name") or "",
                        "unit": pr.get("unit") or "",
                        "quantity": str(round(eff_q, 4)),
                        "rate": str(round(r_val, 4)) if r_val is not None else None,
                        "currency": pos_currency,
                        "amount": str(round(amt, 4)) if amt is not None else None,
                        "ordinal": i,
                        "status": "resolved" if has_price else "unresolved",
                        "candidates": [],
                        "source": "precedent_recipe",
                        "koef": str(k_val),
                    }
                )
            comps = rebuilt_comps
            has_ladder = False
        if not has_ladder and charges:
            prec_unit_ref = (
                (prec_db_row["unit"] if prec_db_row else None)
                or (applied_prec.get("unit") if applied_prec else None)
            )
            prec_factor = gaudi_analysis.unit_rate_factor(
                prec_unit_ref, existing.unit
            ) or Decimal("1")
            for lr in gaudi_analysis.precedent_ladder_rows(
                cls_amounts, direct_sum, charges,
                factor=prec_factor, currency=pos_currency,
                stated_total=(
                    prec_db_row["total"]
                    if (prec_db_row and prec_db_row["total"] is not None)
                    else (applied_prec.get("observed_total") if applied_prec else None)
                ),
            ):
                lr_total = _decimal_param(lr.get("total")) or Decimal("0")
                comps.append(
                    {
                        "kod": lr["kod"],
                        "group_id": 0,
                        "kind": lr["type"],
                        "name": lr["name"],
                        "unit": lr["unit"],
                        "quantity": str(lr.get("quantity") or ""),
                        "rate": lr["unit_rate"],
                        "currency": lr["currency"],
                        "amount": str(lr_total),
                        "ordinal": len(comps),
                        "status": "resolved",
                        "candidates": [],
                        "source": "precedent_recipe",
                        "pct": lr.get("pct"),
                        "base": lr.get("base"),
                    }
                )
        unpriced_cnt = sum(1 for c in comps if c.get("rate") is None)
        explosion = {
            "jifwr": None,
            "components": comps,
            "totals": {
                "labor": None,
                "material": None,
                "machinery": None,
                "direct": str(direct_sum),
                "priced": len(comps) - unpriced_cnt,
                "unpriced": unpriced_cnt,
            },
            "name": (prec_db_row["name"] if prec_db_row else (applied_prec.get("name") if applied_prec else "")) or "",
            "unit": (prec_db_row["unit"] if prec_db_row else (applied_prec.get("unit") if applied_prec else None)) or existing.unit,
            "book_id": None,
            "group_id": None,
            "source": "precedent_applied",
            "precedent_id": str(target_prec_id or ""),
            "charges": charges,
            "stated_total": (
                str(prec_db_row["total"])
                if (prec_db_row and prec_db_row["total"] is not None)
                else (applied_prec.get("observed_total") if applied_prec else None)
            ),
        }
        chosen = None

    markups = await service.markup_repo.list_for_boq(existing.boq_id)
    markup_dicts = [
        {"category": m.category, "markup_type": m.markup_type, "percentage": m.percentage}
        for m in markups
    ]

    derived: dict[str, Any] | None = None
    if explosion and explosion["components"]:
        priced, missing = _norm_component_rows(explosion)
        if priced:
            from app.modules.price_breakdown import build_breakdown

            prec_view = explosion.get("source") == "precedent_applied"
            mk = _norm_markups(markup_dicts)
            sheet = build_breakdown(
                position_ref=str(existing.ordinal or ""),
                description=existing.description or "",
                unit=existing.unit or "",
                position_quantity=existing.quantity or 1,
                components=priced,
                overhead_pct=mk["overhead_pct"] if not prec_view else 0,
                risk_pct=mk["risk_pct"] if not prec_view else 0,
                profit_pct=mk["profit_pct"] if not prec_view else 0,
            )
            derived = sheet.to_dict()
            derived["all_priced"] = not missing
            derived["unpriced_keys"] = missing
        # The СЕК sheet (Показатели): ТСР% on materials, ДРТ% on labor,
        # ДРМ% on machinery, печалба% on себестойност - the legal formula
        # every awarded анализ uses. Always returned; unset params read
        # as 0%, never hidden.
        derived = derived or {}
        derived["sec"] = gaudi_analysis.sec_breakdown(
            [
                c for c in priced
                if explosion.get("source") != "precedent_applied"
                or c.get("kind") not in ("overhead", "profit")
            ],
            sec_params,
        )
        derived["sec_params_set"] = sec_params_declared
        derived["sec_params_default"] = not sec_params_declared

    # Аналоги anchored to the line's шифър(и): a complete observed recipe
    # canon-prices the line - the corpus bows to the анализ на цената.
    anchor_js = [
        j
        for j in (
            preview
            if len(preview) > 1
            else ([chosen] if chosen else [])
        )
        if j
    ]
    _prec_disc_key = (*_disc_key, tuple(anchor_js))
    _cached_prec_disc = _NORM_DISCOVERY_CACHE.get(_prec_disc_key)
    if _cached_prec_disc is not None:
        precedents_block = _copy.deepcopy(_cached_prec_disc["precedents_block"])
        candidates = _copy.deepcopy(_cached_prec_disc["lifted_candidates"])
    else:
        precedents_block = (
            await gaudi_analysis.precedent_candidates(
                session, anchor_js, unit=existing.unit,
                line_text=existing.description,
            )
            if anchor_js
            else []
        )
        if _auth_raw:
            code_hits = await gaudi_analysis.precedents_by_bill_code(
                session, _auth_raw, unit=existing.unit,
                line_text=existing.description,
            )
            if code_hits:
                seen_c = {p["id"] for p in precedents_block}
                precedents_block += [
                    p for p in code_hits if p["id"] not in seen_c
                ]
        prec_recall = await gaudi_analysis.precedent_suggestions(
            session, existing.description or "", existing.unit,
            context=section_context,
        )
        if prec_recall:
            seen_prec = {p["id"] for p in precedents_block}
            precedents_block += [
                p for p in prec_recall if p["id"] not in seen_prec
            ]

        candidates = await gaudi_analysis.lift_resolved_norms(
            session, candidates, precedents_block, unit=existing.unit,
            line_text=existing.description, context=section_context,
        )
        _NORM_DISCOVERY_CACHE[_prec_disc_key] = {
            "precedents_block": _copy.deepcopy(precedents_block),
            "lifted_candidates": _copy.deepcopy(candidates),
        }
    if not chosen and not explosion and len(preview) <= 1:
        lifted_choice = next(
            (
                c["jifwr"]
                for c in candidates
                if c["unit_compatible"]
                and (
                    c.get("resolved_by_analysis")
                    or (c.get("score") or 0) >= gaudi_analysis._RESOLVE_FLOOR
                )
            ),
            None,
        )
        if lifted_choice:
            chosen = lifted_choice
            explosion = await gaudi_analysis.explode_norm(
                session,
                chosen,
                to_unit=existing.unit,
                labor_rate=labor_rate,
                labor_currency=pos_currency,
            )

    return {
        "position": {
            "id": str(existing.id),
            "boq_id": str(existing.boq_id),
            "ordinal": existing.ordinal,
            "description": existing.description,
            "unit": existing.unit,
            "quantity": str(existing.quantity or ""),
            "unit_rate": str(existing.unit_rate or ""),
        },
        "candidates": candidates,
        "elements": elements,
        "supply": supply,
        "stored_jifwr": stored,
        "jifwr": chosen,
        "jifwrs": preview if len(preview) > 1 else None,
        "explosion": explosion,
        "markups": _norm_markups(markup_dicts),
        "params": sec_params or {},
        "params_defaults": dict(gaudi_analysis.SEC_PARAM_DEFAULTS),
        "anchored_books": anchored,
        "books_source": books_source,
        "norm_books": sorted(override_ids) if override_ids is not None else [],
        "authority": authority_block,
        "derived": derived,
        "precedents": precedents_block,
        # What the position's stored split was applied FROM - a precedent
        # анализ leaves no norm_jifwr behind, so without this the editor
        # re-opens on a bare candidate list and the operator sees a norm
        # they never picked. The applied precedent stays visible as itself.
        "applied_precedent": (
            (existing.metadata_ or {}).get("norm_analysis") or {}
        ).get("precedent"),
    }


@router.get(
    "/norm-books/",
    summary="The УСН norm-book catalog (60 books) for the operator picker",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def list_norm_books(
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    """Every norm book the library holds - the 'Раздел → книги' dropdown's
    option list. No position needed; book_ids are the ``norm_books``
    override values on positions."""
    from app.modules.norm_expansion import gaudi_analysis

    return {"books": await gaudi_analysis.book_catalog(session)}


@router.put(
    "/positions/{position_id}/norm-books/",
    summary="Pin a position to operator-picked norm books",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def put_position_norm_books(
    position_id: uuid.UUID,
    data: dict[str, Any],
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Store the position's book override in ``metadata.norm_books``.

    The section headers anchor books by guesswork; when they guess wrong
    (a cable-dismantle line filed under 'Демонтажни работи' anchors machine
    and demolition books), the operator picks the book themselves and the
    next norm-analysis GET scores THAT book's whole contents against the
    line. ``books: []``/null clears the override and reverts to the
    section-derived anchors.
    """
    from app.modules.norm_expansion import gaudi_analysis

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    raw = data.get("books") or []
    try:
        ids = sorted({int(b) for b in raw})
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="books must be a list of norm-book ids",
        )
    known = {b["book_id"] for b in await gaudi_analysis.book_catalog(session)}
    bad = [b for b in ids if b not in known]
    if bad:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unknown norm books: {bad}",
        )

    meta = dict(existing.metadata_ or {})
    if ids:
        meta["norm_books"] = ids
    else:
        meta.pop("norm_books", None)
    await service.update_position(
        position_id, PositionUpdate(metadata=meta), actor_id=user_id
    )
    return {
        "norm_books": ids,
        "books_source": "operator" if ids else "section",
    }


@router.get(
    "/norm-resources/",
    summary="Search the УСН resource catalog for the recipe editor",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def search_norm_resources(
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    q: str = Query(default="", max_length=200),
    group_id: int | None = Query(default=None, ge=0, le=9),
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    """oe_norm_res picker for the norm-authoring form - token match on
    the resource name or a код prefix, optionally scoped to a bucket
    (0 труд / 1 материали / 2 механизация)."""
    from app.modules.norm_expansion import norm_admin

    return {
        "resources": await norm_admin.search_resources(
            session, q, group_id, limit
        )
    }


@router.put(
    "/norm-resources/{kod}/{group_id}",
    summary="Edit a shared resource card (name/unit/price)",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def update_norm_resource(
    kod: str,
    group_id: int,
    data: NormResourceUpdate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    """One resource card serves every recipe that references it - the
    edit lands system-wide immediately. ``price`` becomes the
    explosion's rate at ``rate_source='resource_price'`` (an explicit
    operator corpus map pick still outranks it)."""
    from app.modules.norm_expansion import norm_admin

    try:
        detail = await norm_admin.update_resource(
            session,
            kod,
            group_id,
            name=data.name,
            unit=data.unit,
            price=data.price,
            price_currency=data.price_currency,
            clear_price=data.clear_price,
        )
    except LookupError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )
    await session.commit()
    return detail


@router.get(
    "/norms/{jifwr}",
    summary="Norm detail (recipe + provenance) for the authoring hub",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def get_norm(
    jifwr: str,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    from app.modules.norm_expansion import norm_admin

    detail = await norm_admin.norm_detail(session, jifwr)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.not_found", locale=get_locale()),
        )
    return detail


@router.post(
    "/norms/",
    summary="Author a new norm inside an existing book (auto-шифър)",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def create_norm_endpoint(
    data: NormCreateRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    """The 'Нова норма' button: book + name + unit + recipe rows in, the
    hub allocates the book's next шифър and the norm is recallable by
    norm_candidates immediately. ``origin='operator'`` makes the row
    survive library reloads."""
    from app.modules.norm_expansion import norm_admin

    try:
        detail = await norm_admin.create_norm(
            session,
            book_id=data.book_id,
            name=data.name,
            unit=data.unit,
            resources=[r.model_dump() for r in data.resources],
        )
    except LookupError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        )
    await session.commit()
    return detail


@router.put(
    "/norms/{jifwr}",
    summary="Edit a norm's name/unit/recipe (library rows mark edited)",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def update_norm_endpoint(
    jifwr: str,
    data: NormUpdateRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    from app.modules.norm_expansion import norm_admin

    try:
        detail = await norm_admin.update_norm(
            session,
            jifwr,
            name=data.name,
            unit=data.unit,
            resources=(
                [r.model_dump() for r in data.resources]
                if data.resources is not None
                else None
            ),
        )
    except LookupError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )
    await session.commit()
    return detail


@router.delete(
    "/norms/{jifwr}",
    summary="Delete an operator-authored norm (library norms refuse)",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def delete_norm_endpoint(
    jifwr: str,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    """Library norms are source evidence - 409, correct them by editing
    (the importer treats the edited copy as authoritative)."""
    from app.modules.norm_expansion import norm_admin

    try:
        await norm_admin.delete_norm(session, jifwr)
    except LookupError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(e)
        )
    except PermissionError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(e)
        )
    await session.commit()
    return {"deleted": jifwr}


@router.get(
    "/positions/{position_id}/norm-analysis/search/",
    summary="Browse the whole УСН library for a position's шифър pick",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def search_position_norms(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    q: str = Query(default="", max_length=200),
    books: str | None = Query(
        default=None,
        description="Comma-separated book_ids - scope the search inside the "
                    "operator's picked book(s).",
    ),
    limit: int = Query(default=30, ge=1, le=60),
    offset: int = Query(default=0, ge=0),
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Operator-driven norm browse - the dropdown's free-text half.

    The scored candidate list answers the line's description; this
    answers the OPERATOR's own query against the same library (digit
    queries are шифър prefixes, words go through norm_candidates). The
    line's unit still gates compatibility flags so a browsed pick shows
    the same warnings a scored one would. ``?books=`` narrows the search
    to the operator's chosen books.
    """
    from app.modules.norm_expansion import gaudi_analysis

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)
    book_ids = frozenset(
        int(x) for x in (books or "").split(",") if x.strip().isdigit()
    ) or None
    # The анализи carry their own identity - an operator who knows the
    # analysis's name or the шифър it anchored finds it directly, not
    # only through the norm it resolved to.
    precedents = await gaudi_analysis.precedent_search(
        session, q, existing.unit,
        line_text=existing.description, limit=10
    )
    results = await gaudi_analysis.norm_search(
        session, q, existing.unit, books=book_ids,
        line_text=existing.description, limit=limit,
        offset=offset,
    )
    # The typed анализ's resolved_jifwr is won-tender evidence for a norm
    # in the result list - hoist it above same-token rivals, and inject
    # it when the typed tokens never recalled the norm at all.
    results = await gaudi_analysis.lift_resolved_norms(
        session, results, precedents, unit=existing.unit,
        line_text=existing.description,
    )
    return {"results": results, "precedents": precedents}


_AUTO_APPLY_BOQ_CTX: contextvars.ContextVar[tuple[uuid.UUID, dict[str, Any]] | None] = (
    contextvars.ContextVar("_auto_apply_boq_ctx", default=None)
)


@router.post(
    "/positions/{position_id}/norm-analysis/apply",
    summary="Write a derived УСН resource split onto a position",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def apply_position_norm_analysis(
    position_id: uuid.UUID,
    data: NormAnalysisApplyRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Apply the norm-derived resource split as ``metadata.resources``.

    The explosion is recomputed server-side - the client supplies only the
    шифър and any missing rates; quantities and mapped rates are never
    trusted from the request. Every supplied ``"<kod>|<group_id>"`` rate is
    learned into ``oe_norm_res_map`` as an operator pick so the same
    resource resolves itself next time. Applying requires every component
    priced: a partial decomposition would leave a hole in the derived unit
    rate dressed as a complete one, so unresolved rows return 422 naming
    the keys that still need a rate. ``set_unit_rate`` additionally writes
    the derived rate onto the position - off by default so the committed
    price is never silently overwritten.
    """
    from app.modules.norm_expansion import gaudi_analysis
    from app.modules.cost_match.matcher import spec_conflicts as _spec_conflicts
    from sqlalchemy import text as _sql

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    ctx_boq = _AUTO_APPLY_BOQ_CTX.get()
    if ctx_boq is not None and existing.boq_id == ctx_boq[0]:
        boq_meta_prefetched: dict[str, Any] | None = ctx_boq[1]
    else:
        await _verify_boq_owner(session, existing.boq_id, user_id, payload)
        boq_meta_prefetched = None

    # Приведени анализни цени — double gate: the request alone is never
    # enough, the operator's explicit confirmation flag must ride with it.
    if data.scale_to_position_rate and not data.scale_confirm:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "scale_to_position_rate requires scale_confirm - the operator must explicitly confirm conforming this analysis to the KCC price",
                "scale_confirm_required": True,
            },
        )
    if data.scale_to_position_rate and (
        _decimal_param(existing.unit_rate) is None
        or _decimal_param(existing.unit_rate) <= 0
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "the KCC line has no committed unit rate - there is no target to conform the analysis to",
                "scale_no_target": True,
            },
        )

    # Compound lines carry one шифър per work element: ``jifwrs`` pairs
    # positionally with the line's elements and every element must be
    # covered - a partial allocation would price only part of the
    # declared work and that silence is exactly the legal risk. The plain
    # ``jifwr`` path stays valid for single-element lines (and for the
    # rare compound the operator prices with one norm deliberately).
    element_texts = gaudi_analysis.split_work_clauses(existing.description)
    precedent: dict[str, Any] | None = None
    if data.precedent_id is not None:
        # The аналог path: the awarded analysis IS the recipe. Canon
        # gate - every ingredient priced, positive total - else the row
        # is evidence and applying it would fabricate a price.
        prec = (
            await session.execute(
                _sql(
                    "SELECT id, jifwr, resolved_jifwr, resolve_score, name, "
                    "unit, resources, charges, direct_total, total, "
                    "source_doc, source_obj, instance_count, bill_refs "
                    "FROM oe_norm_precedent WHERE id = :p"
                ),
                {"p": str(data.precedent_id)},
            )
        ).mappings().first()
        if prec is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="precedent not found",
            )
        # Operator is sovereign (2026-10-18 / 2026-10-24 canon): an incomplete
        # precedent recipe is no longer blocked by 422 - the priced subset lands
        # and unpriced rows audit to metadata.norm_analysis.unpriced so the
        # operator can select the analysis and fill in or edit rates directly.
        gate = gaudi_analysis.precedent_unit_gate(prec["unit"], existing.unit)
        prec_factor = gate["factor"]
        unit_assumed = gate["unit_assumed"]
        if prec_factor is None:
            prec_factor = Decimal("1")
            unit_assumed = True
        precedent = dict(prec)
        # The stored anchor was resolved by whatever matcher ran at harvest
        # time - spec-blind resolutions from before the diameter gate pinned
        # e.g. a ф25 анализ onto the ф50 norm. Re-resolve with the current
        # matcher (spec-conflicted candidates cannot anchor); a fresh
        # verdict that disagrees heals the stored row so the next line sees
        # the repaired link, and a stored anchor the current matcher would
        # flag as spec-conflicted is dropped rather than re-written onto
        # the position.
        anchor = prec["jifwr"]
        if anchor is None:
            fresh = await gaudi_analysis.resolve_norm_anchor(
                session, prec["name"], prec["unit"]
            )
            if fresh is not None:
                # Corpus write-fence (operator policy 2026-12-21): never mutate
                # the shared oe_norm_precedent table from BOQ flows. Use the
                # freshly resolved anchor in memory for this position only.
                anchor = fresh["jifwr"]
            elif prec["resolved_jifwr"]:
                stored_norm = await gaudi_analysis.norm_by_jifwr(
                    session, prec["resolved_jifwr"]
                )
                if stored_norm is not None and gaudi_analysis.spec_conflicts(
                    prec["name"], stored_norm["name"]
                ):
                    anchor = None
                else:
                    anchor = prec["resolved_jifwr"]
            else:
                anchor = None
        allocations = [{"element": None, "jifwr": anchor}]
    elif data.jifwrs is not None:
        covered = [j.strip() for j in data.jifwrs]
        missing_els = [
            i for i in range(len(element_texts))
            if i >= len(covered) or not covered[i]
        ]
        if missing_els:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "detail": "every work element needs its norm шифър",
                    "unallocated_elements": missing_els,
                    "elements": element_texts,
                },
            )
        allocations = [
            {"element": i, "jifwr": covered[i]} for i in range(len(element_texts))
        ]
    else:
        if not data.jifwr:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="jifwr or precedent_id required",
            )
        allocations = [{"element": None, "jifwr": data.jifwr}]

    # The bill's Показатели reach apply exactly as they do preview: the
    # flat часова ставка prices unresolved labor rows so a full-allocation
    # apply doesn't 422 on labor the project rate already covers.
    if boq_meta_prefetched is not None:
        boq_meta = boq_meta_prefetched
    else:
        boq_meta = (
            await session.execute(
                _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"),
                {"b": str(existing.boq_id)},
            )
        ).scalar() or {}
    sec_params, _sec_declared = gaudi_analysis.sec_params_for_sheet(
        boq_meta, existing.metadata_
    )
    pos_currency = str(
        (existing.metadata_ or {}).get("position_currency")
        or (existing.metadata_ or {}).get("project_currency")
        or "EUR"
    )
    labor_rate = sec_params.get("labor_rate") if sec_params else None

    if precedent is not None:
        # Recipe-shaped components: the shared priced/missing tail runs
        # unchanged, but every row arrives already priced (the canon gate
        # required it) and marked ``precedent_recipe`` so neither the
        # corpus map nor its learning path is ever consulted for them.
        # ``norm_jifwr`` rides the УСН anchor when the analysis resolved
        # to one - the semantic link back to the line's шифър.
        prec_comps: list[dict[str, Any]] = []
        prec_direct = Decimal("0")
        prec_class_amounts: dict[str, Decimal] = {}
        for i, r in enumerate(precedent["resources"]):
            qty = _decimal_param(
                r.get("qty") if r.get("qty") is not None else r.get("quantity")
            ) or Decimal("0")
            koef_raw = _decimal_param(r.get("koef"))
            rate = _decimal_param(r.get("rate"))
            stated_amt = _decimal_param(r.get("amount"))
            koef, qty_suspect_kind = gaudi_analysis.precedent_row_koef(
                koef_raw, qty, rate, stated_amt
            )
            eff = qty * koef * prec_factor
            if rate is None:
                amt = _decimal_param(r.get("amount"))
                if amt is not None and eff > 0:
                    rate = amt / eff
            if qty_suspect_kind == "koef_unreadable":
                rate = None
                row_total = Decimal("0")
            elif (rate is None or rate <= 0) and (stated_amt is None or stated_amt <= 0):
                # Unpriced component in an incomplete precedent template: keep rate=None
                # so the operator's supplied rate in data.rates['АНАЛОГ:i|0'] can price it,
                # or else it lands in norm_analysis.unpriced for editing in the drawer.
                rate = None
                row_total = Decimal("0")
            else:
                rate = rate or Decimal("0")
                row_total = (
                    stated_amt * prec_factor
                    if stated_amt is not None and stated_amt > 0
                    else eff * rate
                )
            prec_direct += row_total
            cls_key = str(r.get("cls") or "other")
            prec_class_amounts[cls_key] = (
                prec_class_amounts.get(cls_key, Decimal("0")) + row_total
            )
            prec_comps.append(
                {
                    # Per-row keys - a shared "АНАЛОГ" key would make every
                    # operator-supplied rate land on every precedent row.
                    "kod": f"АНАЛОГ:{i}",
                    "group_id": 0,
                    "kind": gaudi_analysis._PRECEDENT_KIND.get(
                        str(r.get("cls") or "other"), "other"
                    ),
                    "name": r.get("name") or "",
                    "unit": r.get("unit") or "",
                    "quantity": str(eff),
                    "rate": str(rate) if rate is not None else None,
                    "currency": r.get("currency") or pos_currency,
                    "norm_jifwr": allocations[0]["jifwr"],
                    "source": "precedent_recipe",
                    "koef": str(koef),
                    "unit_factor": str(prec_factor),
                    "norm_quantity": str(qty),
                    "stated_amount": (
                        str(row_total)
                        if qty_suspect_kind != "koef_unreadable"
                        else None
                    ),
                    **(
                        {"qty_suspect": qty_suspect_kind}
                        if qty_suspect_kind
                        else {}
                    ),
                }
            )
        explosion = {
            "components": prec_comps,
            "totals": {"direct": str(prec_direct)},
            "name": precedent["name"],
            "unit": precedent["unit"],
            "unit_assumed": unit_assumed,
        }
    else:
        explosion = await gaudi_analysis.explode_allocations(
            session, allocations, to_unit=existing.unit,
            labor_rate=labor_rate, labor_currency=pos_currency,
        )
    if explosion is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="norm not found")
    if explosion.get("unit_factor_known") is False:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "norm unit cannot be converted to the position unit - applying it would misprice the recipe",
                "inconvertible_units": True,
                "norm_unit": explosion.get("unit"),
                "position_unit": existing.unit,
            },
        )

    markups = await service.markup_repo.list_for_boq(existing.boq_id)
    markup_dicts = [
        {"category": m.category, "markup_type": m.markup_type, "percentage": m.percentage}
        for m in markups
    ]

    # Fold operator rates in, then decide per line.
    missing: list[dict[str, Any]] = []
    missing_keys: set[str] = set()
    unpriced_comps: list[dict[str, Any]] = []
    learned: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []
    for c in explosion["components"]:
        key = f"{c['kod']}|{c['group_id']}"
        mapped_rate = Decimal(c["rate"]) if c["rate"] is not None else None
        supplied = data.rates.get(key)
        rate = supplied if supplied is not None else mapped_rate
        if rate is None and int(c.get("group_id") or 0) == 0 and (
            # Precedent rows all carry group_id 0 regardless of class - the
            # flat часова ставка fallback is for LABOR only, else an unpriced
            # pole would silently price at the labor rate instead of landing
            # in the unpriced audit.
            c.get("source") != "precedent_recipe" or c.get("kind") == "labor"
        ):
            rate = Decimal(str(labor_rate or "10.00"))
        if rate is None:
            if data.scale_to_position_rate and (_decimal_param(c.get("quantity")) or Decimal("0")) > 0:
                unpriced_comps.append(c)
                continue
            if key not in missing_keys:
                missing_keys.add(key)
                missing.append({
                    "kod": c["kod"],
                    "group_id": c["group_id"],
                    "name": c["name"],
                    "unit": c["unit"],
                    "quantity": c["quantity"],
                    "norm_jifwr": c.get("norm_jifwr") or data.jifwr,
                })
            continue
        qty = Decimal(c["quantity"])
        comp_currency = c["currency"] or pos_currency
        # Observed-анализ rows carry the sheet's stated amount cell; every
        # other writer stores qty x rate. ``stated_amount`` was filled at
        # component build from the parsed row, unit-scaled like the qty.
        row_total = (
            c.get("stated_amount")
            if c.get("source") == "precedent_recipe" and c.get("stated_amount")
            else str(qty * rate)
        )
        row = {
            "type": c["kind"],
            "name": c["name"],
            "unit": c["unit"],
            "quantity": float(qty),
            "unit_rate": str(rate),
            "total": row_total,
            "currency": comp_currency,
            "source": c.get("source") or "gaudi_norm",
            "kod": c["kod"],
            "norm_jifwr": c.get("norm_jifwr") or data.jifwr,
        }
        if supplied is not None and supplied != mapped_rate:
            # Operator override of an already-priced row - the audit reads
            # source/mapped rates from the corpus side, this marks the row
            # the operator actually decided.
            row["rate_source"] = "operator"
        if c.get("koef") is not None:
            row["koef"] = c["koef"]
        if c.get("source") == "precedent_recipe":
            row["precedent_id"] = str(data.precedent_id)
        if c.get("element") is not None:
            row["element"] = c["element"]
        if c.get("unit_factor") is not None:
            row["unit_factor"] = c["unit_factor"]
            row["norm_quantity"] = c.get("norm_quantity")
        if c.get("qty_suspect"):
            row["qty_suspect"] = c["qty_suspect"]
        resources.append(row)
        # Every supplied rate is an operator pick - learned so the same
        # resource resolves itself next time. Precedent-recipe rows carry
        # no real (kod, group_id) and must never pollute the map.
        if supplied is not None and c.get("source") != "precedent_recipe":
            learned.append({"kod": c["kod"], "group_id": c["group_id"], "rate": rate,
                            "name": c["name"], "unit": c["unit"], "currency": comp_currency,
                            "card_code": data.card_codes.get(key)})
    # The доставка half: when the line declares a supply, the fixture is
    # the dominant cost and the norm never prices it - a derived rate
    # without it is silently wrong. The operator either picks a card
    # (``supply``) or records the deliberate skip; neither silently.
    supply_declared = gaudi_analysis.declares_supply(existing.description)
    supply_state = "not_declared"
    if data.supply is not None:
        s = data.supply
        s_desc = s.description or "Доставяем обект"
        s_unit = s.unit or existing.unit
        if s.card_code:
            card = (
                await session.execute(
                    _sql(
                        "SELECT description, unit FROM oe_costs_item "
                        "WHERE code = :c AND is_active LIMIT 1"
                    ),
                    {"c": s.card_code},
                )
            ).mappings().first()
            if card is not None:
                s_desc = card["description"]
                s_unit = s.unit or card["unit"]
        resources.append({
            "type": "material",
            "name": s_desc,
            "unit": s_unit,
            "quantity": float(s.quantity),
            "unit_rate": str(s.rate),
            "total": str(s.quantity * s.rate),
            "currency": pos_currency,
            "source": "delivered_object",
            "kod": "ДОСТАВКА",
            "card_code": s.card_code,
        })
        supply_state = f"applied:{s.card_code or 'manual'}"
    elif supply_declared and not data.supply_skipped:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "line declares доставка; pick a delivered-object card or set supply_skipped",
                "supply_missing": True,
            },
        )
    elif supply_declared:
        supply_state = "skipped"

    if unpriced_comps and data.scale_to_position_rate:
        kcc_target = _decimal_param(existing.unit_rate) or Decimal("0")
        sec_p_rem, _ = gaudi_analysis.sec_params_for_sheet(
            boq_meta, dict(existing.metadata_ or {})
        )
        profit_pct_rem = _decimal_param((sec_p_rem or {}).get("profit_pct")) or Decimal("0")
        target_self_cost = kcc_target / (Decimal("1") + profit_pct_rem / Decimal("100"))
        priced_self_cost = Decimal("0")
        for r in resources:
            if r.get("type") in ("overhead", "profit"):
                continue
            rt = _decimal_param(r.get("total")) or Decimal("0")
            rkind = str(r.get("type") or "material")
            oh_pct = Decimal("0")
            if sec_p_rem:
                if rkind == "labor":
                    oh_pct = _decimal_param(sec_p_rem.get("drt_pct")) or Decimal("0")
                elif rkind == "material":
                    oh_pct = _decimal_param(sec_p_rem.get("tsr_pct")) or Decimal("0")
                elif rkind == "machinery":
                    oh_pct = _decimal_param(sec_p_rem.get("drm_pct")) or Decimal("0")
            priced_self_cost += rt * (Decimal("1") + oh_pct / Decimal("100"))
        rem_self_cost = target_self_cost - priced_self_cost
        if rem_self_cost <= Decimal("0.01"):
            rem_self_cost = max(target_self_cost * Decimal("0.20"), Decimal("0.01"))
        n_unp = Decimal(len(unpriced_comps))
        share_self = rem_self_cost / n_unp
        for c in unpriced_comps:
            qty = Decimal("1") if c.get("qty_suspect") else Decimal(c["quantity"])
            ckind = str(c.get("kind") or "material")
            oh_pct = Decimal("0")
            if sec_p_rem:
                if ckind == "labor":
                    oh_pct = _decimal_param(sec_p_rem.get("drt_pct")) or Decimal("0")
                elif ckind == "material":
                    oh_pct = _decimal_param(sec_p_rem.get("tsr_pct")) or Decimal("0")
                elif ckind == "machinery":
                    oh_pct = _decimal_param(sec_p_rem.get("drm_pct")) or Decimal("0")
            direct_share = (share_self / (Decimal("1") + oh_pct / Decimal("100"))).quantize(Decimal("0.0001"))
            if direct_share <= 0:
                direct_share = Decimal("0.0001")
            comp_rate = (direct_share / qty).quantize(Decimal("0.0001"))
            comp_currency = c["currency"] or pos_currency
            row = {
                "type": c["kind"],
                "name": c["name"],
                "unit": c["unit"],
                "quantity": float(qty),
                "unit_rate": str(comp_rate),
                "total": str(direct_share),
                "currency": comp_currency,
                "source": c.get("source") or "gaudi_norm",
                "kod": c["kod"],
                "norm_jifwr": c.get("norm_jifwr") or data.jifwr,
                "rate_source": "kcc_remainder",
            }
            if c.get("koef") is not None:
                row["koef"] = c["koef"]
            if c.get("element") is not None:
                row["element"] = c["element"]
            if c.get("unit_factor") is not None:
                row["unit_factor"] = c["unit_factor"]
                row["norm_quantity"] = c.get("norm_quantity")
            resources.append(row)

    if precedent is not None:
        # The observed анализ carries its own ДОП.Р.<клас>/ПЕЧАЛБА ladder -
        # applying it byte-for-byte means those rows ride the split verbatim,
        # tail-last exactly as the source sheet lists them. Amounts are the
        # analysis's stated ones where the parser captured them, else the
        # declared pct over the (unit-scaled) class subtotal.
        resources.extend(
            gaudi_analysis.precedent_ladder_rows(
                prec_class_amounts,
                prec_direct,
                precedent.get("charges") or {},
                factor=prec_factor,
                currency=pos_currency,
                precedent_id=str(data.precedent_id),
                stated_total=precedent.get("total"),
            )
        )

    # Learn the operator's picks before writing the position: the map row is
    # per-resource, survives both mapper and norm-library reruns. When the
    # rate came from a clicked card hint the card's code rides along so the
    # learned pick keeps its provenance instead of becoming anonymous.
    # Corpus write-fence (operator policy 2026-12-21): only the platform
    # administrator may mutate the shared oe_norm_res_map table.
    from app.modules.accounts.scope import current_scope

    _res_map_scope = current_scope()
    _can_write_res_map = _res_map_scope is not None and _res_map_scope.is_platform_admin is True
    card_descs: dict[str, str] = {}
    if _can_write_res_map and learned:
        codes = [l["card_code"] for l in learned if l["card_code"]]
        if codes:
            rows = (
                await session.execute(
                    _sql("SELECT code, description FROM oe_costs_item WHERE code = ANY(:codes)"),
                    {"codes": codes},
                )
            ).mappings().all()
            card_descs = {r["code"]: r["description"] for r in rows}

        for l in learned:
            await session.execute(
                _sql(
                    """
                    INSERT INTO oe_norm_res_map
                        (id, kod, group_id, status, method, costs_code, matched, candidates)
                    VALUES (:id, :kod, :gid, 'resolved', 'operator', :cc,
                            CAST(:matched AS jsonb), '[]'::jsonb)
                    ON CONFLICT (kod, group_id)
                    DO UPDATE SET status = 'resolved', method = 'operator',
                                  costs_code = COALESCE(:cc, oe_norm_res_map.costs_code),
                                  matched = CAST(:matched AS jsonb),
                                  updated_at = now()
                    """
                ),
                {
                    "id": str(uuid.uuid4()),
                    "kod": l["kod"],
                    "gid": l["group_id"],
                    "cc": l["card_code"],
                    "matched": json.dumps(
                        {"code": l["card_code"],
                         "description": card_descs.get(l["card_code"] or "", l["name"]),
                         "unit": l["unit"],
                         "rate": str(l["rate"]), "currency": l["currency"],
                         "seed_file": "operator", "region": None}
                    ),
                },
            )

    metadata = dict(existing.metadata_ or {})
    metadata["resources"] = resources
    jifwrs_used = [a["jifwr"] for a in allocations]
    # The in-house analysis's own СЕК ladder belongs to the analysis this
    # apply replaces; the new one carries its ladder in norm_analysis.
    metadata.pop("sec_price_breakdown", None)
    if jifwrs_used[0] is not None:
        metadata["norm_jifwr"] = jifwrs_used[0]
        metadata["norm_jifwrs"] = jifwrs_used
        metadata["norm_name"] = explosion["name"]
    else:
        # An awarded analysis with no resolved шифър replaces the previous
        # analysis whole (2026-12-03): the шифър that analysis left behind -
        # a norm the batch picked, an ФА-N - no longer prices the line, and
        # left in place the bill kept naming the replaced, wrong norm. The
        # authority's own шифър is the one exception: it is the legal
        # основание the КСС declared, whatever analysis prices the line.
        authority = (data.authority_jifwr or metadata.get("authority_jifwr") or "").strip()
        stored = str(metadata.get("norm_jifwr") or "").strip()
        if stored and stored != authority:
            for _stale in ("norm_jifwr", "norm_jifwrs", "norm_name"):
                metadata.pop(_stale, None)
    metadata["norm_analysis"] = {
        "jifwr": jifwrs_used[0],
        "jifwrs": jifwrs_used,
        "unit": explosion["unit"],
        # The precedent's own unit was never recorded - the position unit
        # was adopted at factor 1. The audit says so instead of leaving
        # the empty string to look like a stated measure.
        "unit_assumed": (
            {"adopted": existing.unit, "precedent": precedent["unit"]}
            if precedent is not None and explosion.get("unit_assumed")
            else None
        ),
        "direct": explosion["totals"]["direct"],
        "applied_components": len(resources),
        # element -> шифър allocation per work clause; the audit that says
        # WHICH norm priced which part of the line. A single-norm apply on
        # a compound line records the same шифър against every element -
        # the operator's stated choice that one norm covers it whole.
        "elements": (
            [
                {
                    "text": t,
                    "jifwr": next(
                        (a["jifwr"] for a in allocations if a["element"] == i),
                        allocations[0]["jifwr"],
                    ),
                }
                for i, t in enumerate(element_texts)
            ]
            if len(element_texts) > 1
            else None
        ),
        # applied:<code> / applied:manual / skipped / not_declared -
        # the доставка clause's audit state.
        "supply": supply_state,
        # Which recipe components landed without a rate - the operator's
        # worklist of what still needs pricing. ``incomplete`` marks the
        # apply as a partial recipe so no reader mistakes the priced
        # subset for the whole split.
        "unpriced": missing or None,
        "incomplete": bool(missing),
        # The authority's own шифър when the bill declared one - recorded
        # so the анализ export can cite the основание the КСС carried.
        "authority_jifwr": (
            data.authority_jifwr
            or (existing.metadata_ or {}).get("authority_jifwr")
        ),
        # The аналог audit: which awarded analysis priced this line, its
        # УСН anchor, and the rate it actually charged - the canon chain
        # source_doc → recipe → applied price stays inspectable forever.
        "precedent": (
            {
                "id": str(precedent["id"]),
                "name": precedent["name"],
                "anchor": allocations[0]["jifwr"],
                "resolved_jifwr": precedent.get("resolved_jifwr"),
                "resolve_score": (
                    str(precedent["resolve_score"])
                    if precedent.get("resolve_score") is not None
                    else None
                ),
                "source_doc": precedent["source_doc"],
                "source_obj": precedent["source_obj"],
                "instance_count": precedent["instance_count"],
                "observed_total": (
                    str(precedent["total"])
                    if precedent.get("total") is not None
                    else None
                ),
                "charges": precedent.get("charges") or {},
                "canon": True,
            }
            if precedent is not None
            else None
        ),
        # Spec-coherence audit: the analysis name carries its own spec
        # (XPS 10 СМ) — when it disagrees with the line's declared spec
        # (d = 5см) the applied recipe is under-spec'd for the line. The
        # conflict list rides the audit and the apply response; the
        # divergence 422 surfaces it to the operator at decision time.
        "spec_conflicts": (
            _spec_conflicts(existing.description, precedent["name"])
            if precedent is not None
            else None
        ),
    }
    if data.authority_jifwr:
        metadata["authority_jifwr"] = data.authority_jifwr

    # Hard canon rule: assigning a norm/analysis to a priced KCC line MUST NEVER
    # change position.unit_rate unless the operator explicitly checked
    # data.set_unit_rate ("Запиши изведената цена върху позицията").
    metadata["norm_analysis"]["keep_position_unit_rate"] = not bool(data.set_unit_rate)
    existing_rate_dec = _decimal_param(existing.unit_rate)
    update = PositionUpdate(
        metadata=metadata,
        **(
            {"unit_rate": existing_rate_dec}
            if not data.set_unit_rate and existing_rate_dec is not None
            else {}
        ),
    )
    derived_rate: Decimal | None = None
    if data.scale_to_position_rate and missing:
        # A partial recipe has no honest total to conform - the operator
        # fills the unpriced rows first, then привежда към КСС цената.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "recipe is incomplete - price the unpriced rows first, then conform the analysis to the KCC price",
                "scale_incomplete_recipe": True,
                "unpriced": missing,
            },
        )
    # A partial split (unpriced components remain) must not mint a unit
    # rate - summing only the priced rows and writing it as ед.цена would
    # be a fabricated price. The position keeps its prior rate until the
    # operator fills the unpriced rows and re-applies.
    if resources and not missing:
        from app.modules.price_breakdown import build_breakdown

        pct = _norm_markups(markup_dicts)
        # Audit ladders recompute over the direct rows only - the observed
        # charge lines (ДОП.Р./ПЕЧАЛБА) ride the split as rows, so feeding
        # them to a markup ladder would count them twice.
        bd_rows = [r for r in resources if r.get("type") not in ("overhead", "profit")]
        sheet = build_breakdown(
            position_ref=str(existing.ordinal or ""),
            description=existing.description or "",
            unit=existing.unit or "",
            position_quantity=existing.quantity or 1,
            components=[
                {"kind": r["type"], "description": r["name"], "quantity": r["quantity"],
                 "unit_cost": r["unit_rate"], "unit": r["unit"], "amount": r["total"]}
                for r in bd_rows
            ],
            overhead_pct=pct["overhead_pct"],
            risk_pct=pct["risk_pct"],
            profit_pct=pct["profit_pct"],
        )
        derived_rate = sheet.unit_rate
        if precedent is not None:
            # The анализ IS its own ladder: the applied rate is the sum of
            # its stored rows verbatim (edited rates shift it honestly),
            # not a re-run of the bill's markups. СЕК and the generic
            # breakdown stay recorded as the comparison audits.
            derived_rate = sum(
                (
                    _decimal_param(r.get("total")) or Decimal("0")
                    for r in resources
                ),
                Decimal("0"),
            )
            # The sheet's declared ОБЩО ЕВРО IS the price - when it exists
            # and the stored rows reproduce it within display rounding
            # (the sheet sums unrounded cells into 2dp-stated totals, so
            # a few milli of gap is its own rounding, not a defect), the
            # applied rate is the stated one; the row sum stays recorded
            # as the audit trail of how it builds.
            stated = _decimal_param(precedent.get("total"))
            metadata["norm_analysis"]["rows_sum"] = str(derived_rate)
            stated_pos = stated * prec_factor if stated is not None else None
            divergent = (
                stated_pos is not None
                and stated_pos > 0
                and derived_rate > 0
                # A partially-priced recipe's sum is knowingly partial
                # (unpriced rows flat-rate or zero) - the unpriced-row
                # audit owns that case, not this gate. ``missing`` stays
                # empty for precedent rows (group_id 0 flat-rates), so
                # judge by the recipe's own stored completeness.
                and gaudi_analysis.recipe_complete(precedent)
                and not (
                    stated_pos * Decimal("0.5")
                    <= derived_rate
                    <= stated_pos * Decimal("2")
                )
            )
            if divergent and data.divergence_choice is None:
                # A precedent carries two honest prices that here disagree
                # beyond 2x: the bill's declared total and the recipe's own
                # recomputed sum. A silent pick is never defensible - a
                # broken/discounted bid's components say one thing, its
                # charged line another. The operator names which lands.
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail={
                        "detail": "precedent_divergence",
                        "precedent_id": str(data.precedent_id),
                        "precedent_name": precedent["name"],
                        "observed_total": str(stated_pos),
                        "recipe_total": str(derived_rate),
                        "ratio": str((derived_rate / stated_pos).quantize(Decimal("0.01"))),
                        "spec_conflicts": metadata["norm_analysis"].get("spec_conflicts") or [],
                    },
                )
            if stated_pos is not None and (
                abs(stated_pos - derived_rate) <= Decimal("0.02")
                or (divergent and data.divergence_choice == "observed")
            ):
                derived_rate = stated_pos
                metadata["norm_analysis"]["derived_formula"] = (
                    "precedent_observed" if divergent else "precedent_stated"
                )
            else:
                metadata["norm_analysis"]["derived_formula"] = (
                    "precedent_recipe" if divergent else "precedent_stated"
                )
            metadata["norm_analysis"]["breakdown_unit_rate"] = str(sheet.unit_rate)
            if sec_params is not None:
                sec = gaudi_analysis.sec_breakdown(
                    [
                        {"kind": r["type"], "amount": r["total"]}
                        for r in bd_rows
                    ],
                    sec_params,
                )
                metadata["norm_analysis"]["sec"] = sec
        elif sec_params is not None:
            # When the bill carries Показатели the legal ед.цена is the СЕК
            # formula (ТСР/ДРТ/ДРМ/печалба), not the generic markup ladder;
            # both numbers are recorded, the audit states which formula won.
            sec = gaudi_analysis.sec_breakdown(
                [
                    {"kind": r["type"], "amount": r["total"]}
                    for r in bd_rows
                ],
                sec_params,
            )
            metadata["norm_analysis"]["sec"] = sec
            metadata["norm_analysis"]["derived_formula"] = "sec"
            metadata["norm_analysis"]["breakdown_unit_rate"] = str(sheet.unit_rate)
            derived_rate = Decimal(sec["unit_rate"])
        else:
            metadata["norm_analysis"]["derived_formula"] = "breakdown"
        metadata["norm_analysis"]["derived_unit_rate"] = str(derived_rate)
        if (
            precedent is None
            and not data.scale_to_position_rate
            and derived_rate is not None
            and derived_rate > 0
        ):
            # The norm lane's own divergence gate, symmetric with the
            # precedent branch above: a machine-derived recipe total that
            # disagrees >2x with the position's OBSERVED corpus median is
            # two honest prices arguing - a silent pick wrote 53.55 on the
            # demolition line while the observed pool median sat at 6.69 in
            # the same metadata. The operator names which lands; a position
            # without measured evidence has nothing to diverge from.
            _ps = (metadata.get("price_suggestion") or {}).get("median") or {}
            _observed = _decimal_param(_ps.get("median"))
            _obs_cur = _ps.get("currency")
            if (
                _observed is not None
                and _observed > 0
                and (not _obs_cur or _obs_cur == "EUR")
                and not (
                    _observed * Decimal("0.5")
                    <= derived_rate
                    <= _observed * Decimal("2")
                )
            ):
                if data.divergence_choice is None:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail={
                            "detail": "precedent_divergence",
                            "precedent_id": None,
                            "jifwr": data.jifwr,
                            "precedent_name": metadata.get("norm_name")
                            or data.jifwr,
                            "observed_total": str(_observed),
                            "recipe_total": str(derived_rate),
                            # What the recipe number IS: 'sec' = analysis
                            # total incl. charge %s (the 36.60-card vs
                            # 53.55-apply mismatch), 'breakdown' = direct
                            # row sum. The prompt labels it honestly.
                            "basis": metadata["norm_analysis"].get(
                                "derived_formula"
                            ),
                            "ratio": str(
                                (derived_rate / _observed).quantize(
                                    Decimal("0.01")
                                )
                            ),
                            "spec_conflicts": metadata["norm_analysis"].get(
                                "spec_conflicts"
                            )
                            or [],
                        },
                    )
                metadata["norm_analysis"]["divergence"] = {
                    "observed_total": str(_observed),
                    "recipe_total": str(derived_rate),
                    "choice": data.divergence_choice,
                }
                if data.divergence_choice == "observed":
                    derived_rate = _observed
                    metadata["norm_analysis"]["derived_formula"] = (
                        "norm_observed"
                    )
                    metadata["norm_analysis"]["derived_unit_rate"] = str(
                        derived_rate
                    )
                else:
                    metadata["norm_analysis"]["derived_formula"] = (
                        "norm_recipe"
                    )
        if data.scale_to_position_rate and derived_rate and derived_rate > 0:
            # PRICING DOCTRINE — приведени анализни цени: conform THIS
            # position's recipe to its committed KCC unit_rate. The target
            # is the line's own operator-approved price - never a caller-
            # supplied number. Количества and every ladder % stay byte-
            # identical; each row's amount scales by one factor, so every
            # ДОП.Р./ПЕЧАЛБА line still reads pct × (scaled base). The norm
            # library, oe_norm_precedent and oe_costs_item are never
            # written - the scaled recipe lives only on this position.
            #
            # Two honest recipe shapes exist here: a precedent анализ
            # stores its charge rows IN the split (overhead/profit rows),
            # so the row sum IS the price and factor = target / rows_sum.
            # A УСН norm stores only the direct split - the legal analysis
            # total is the СЕК/generic ladder over those rows, which is
            # linear: scaling every base by target/derived_rate lands the
            # ladder itself on the KCC cent while % stay untouched.
            target = existing_rate_dec
            has_ladder_rows = any(
                r.get("type") in ("overhead", "profit") for r in resources
            )
            total_now = sum(
                (_decimal_param(r.get("total")) or Decimal("0") for r in resources),
                Decimal("0"),
            )
            analysis_total = total_now if has_ladder_rows else derived_rate
            if analysis_total <= 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="recipe total is zero - nothing to scale",
                )
            factor = target / analysis_total
            if factor != 1:
                for r in resources:
                    rt = _decimal_param(r.get("total"))
                    if rt is None:
                        continue
                    new_total = (rt * factor).quantize(Decimal("0.0001"))
                    r["total"] = str(new_total)
                    r["scaled_to_kcc"] = True
                    qty_d = _decimal_param(r.get("quantity"))
                    if qty_d is not None and qty_d > 0:
                        if r.get("type") in ("overhead", "profit"):
                            # Ladder row: unit shows '%' and quantity 1 -
                            # the money amount is the rate. ``pct`` stays
                            # untouched; ``base`` reflects the scaled class
                            # subtotal so pct × base still equals total.
                            r["unit_rate"] = str(new_total)
                            base_d = _decimal_param(r.get("base"))
                            if base_d is not None:
                                r["base"] = str(
                                    (base_d * factor).quantize(Decimal("0.01"))
                                )
                        else:
                            r["unit_rate"] = str(new_total / qty_d)
                            r["rate_source"] = "kcc_scaled"
                    sa = _decimal_param(r.get("stated_amount"))
                    if sa is not None:
                        r["stated_amount"] = str(
                            (sa * factor).quantize(Decimal("0.0001"))
                        )
                # Land on the exact cent: the 0.0001-quantized rows leave a
                # milli residual the largest row absorbs. Precedent splits
                # reconcile their row sum to the target directly; norm
                # splits reconcile the direct sum to factor × total_now so
                # the re-derived СЕК ladder lands on the KCC cent.
                residual_target = (
                    target if has_ladder_rows else total_now * factor
                )
                residual = residual_target - sum(
                    (_decimal_param(r.get("total")) or Decimal("0") for r in resources),
                    Decimal("0"),
                )
                if residual != 0:
                    biggest = max(
                        (r for r in resources
                         if _decimal_param(r.get("total")) is not None),
                        key=lambda r: abs(_decimal_param(r["total"])),
                    )
                    bt = (_decimal_param(biggest["total"]) + residual).quantize(
                        Decimal("0.0001")
                    )
                    biggest["total"] = str(bt)
                    bq = _decimal_param(biggest.get("quantity"))
                    if biggest.get("type") in ("overhead", "profit"):
                        biggest["unit_rate"] = biggest["total"]
                    elif bq is not None and bq > 0:
                        biggest["unit_rate"] = str(bt / bq)
            metadata["norm_analysis"]["scaled_to_kcc"] = {
                "target": str(target),
                "recipe_total_before": str(analysis_total),
                "factor": str(factor),
                "pct_untouched": True,
                "scope": "this position only - norm library and corpus unchanged",
            }
            metadata["norm_analysis"]["derived_unit_rate"] = str(target)
            derived_rate = target
            bd_rows_after = [
                r for r in resources if r.get("type") not in ("overhead", "profit")
            ]
            direct_after = sum(
                (_decimal_param(r.get("total")) or Decimal("0") for r in bd_rows_after),
                Decimal("0"),
            )
            metadata["norm_analysis"]["direct"] = str(direct_after)
            if has_ladder_rows:
                metadata["norm_analysis"].pop("sec", None)
                metadata["norm_analysis"]["rows_sum"] = str(target)
            elif sec_params is not None:
                sec_after = gaudi_analysis.sec_breakdown(
                    [
                        {
                            "kind": r["type"],
                            "amount": r["total"],
                            "quantity": r.get("quantity"),
                        }
                        for r in bd_rows_after
                    ],
                    sec_params,
                )
                sec_after["unit_rate"] = str(target)
                metadata["norm_analysis"]["sec"] = sec_after
        if data.set_unit_rate:
            # Machine-derived rate: stamp a machine ``source`` + honest
            # ``price_basis`` so update_position's operator-price learner
            # does not mint an OPR-* row out of a computed number (the
            # 1,913 decimal 'operator_pricelist' rows came from here), and
            # the position's basis column stops pretending nobody said
            # where the price stands.
            update = PositionUpdate(
                metadata=metadata,
                unit_rate=derived_rate,
                source="precedent_recipe" if precedent is not None else "gaudi_norm",
                price_basis=(
                    "historic" if precedent is not None else "norm"
                ),
            )

    try:
        await service.update_position(position_id, update, actor_id=user_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    return {
        "applied": True,
        "jifwr": data.jifwr,
        "precedent_id": str(data.precedent_id) if data.precedent_id else None,
        # Human label for toasts/audits: the precedent's name on the
        # аналог path (jifwr is null there and "(null)" printed before).
        "label": (
            precedent["name"]
            if precedent is not None
            else data.jifwr
        ),
        "spec_conflicts": metadata["norm_analysis"].get("spec_conflicts") or [],
        "resources_written": len(resources),
        "rates_learned": len(learned),
        "direct": explosion["totals"]["direct"],
        "derived_unit_rate": str(derived_rate) if derived_rate is not None else None,
        "unit_rate_written": bool(data.set_unit_rate and derived_rate is not None),
        "scaled_to_kcc": bool(
            metadata["norm_analysis"].get("scaled_to_kcc")
        ),
        "unpriced": missing,
    }


# ── Recipe picker (assembly modal "Норми анализи" lane) ────────────────
#
# The assembly picker was built to insert reusable recipes - but it only
# listed the 14 hand-made ``oe_assemblies`` rows while the real recipe
# libraries (57k awarded анализи in ``oe_norm_precedent`` + 67k УСН norms
# in ``oe_norm_task``) sat invisible. The lane below browses BOTH
# libraries through the same ``precedent_search``/``norm_search`` the
# position-level norm picker uses, and applies by creating the position
# and invoking ``apply_position_norm_analysis`` inline - one code path
# mints recipe rows and enforces the priced/supply gates, never two.


@router.get(
    "/norm-recipes/search/",
    summary="Browse анализи precedents + УСН norms for the recipe picker",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def search_norm_recipes(
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    q: str = Query(default="", max_length=200),
    unit: str | None = Query(
        default=None,
        description="Optional unit hint - sorts unit-compatible recipes first",
    ),
    limit: int = Query(default=30, ge=1, le=60),
) -> dict[str, Any]:
    """Whole-library norm browse without a position context.

    Typed queries behave exactly like the position-level pickers: digit
    runs are шифър prefixes, words go through the precedent/norm
    candidate machinery. An empty query has no line to score, so it
    falls back to the evidence-weighted shortlist - the анализи most
    often re-printed across awarded bills (``instance_count``) - which
    is a meaningful "show me the norms" answer, unlike an arbitrary
    first page of a 67k book dump.
    """
    from app.modules.norm_expansion import gaudi_analysis
    from sqlalchemy import text as _sql

    if not (q or "").strip():
        cols = (
            "id, jifwr, resolved_jifwr, resolve_score, name, unit, resources, "
            "charges, direct_total, total, source_doc, source_obj, "
            "instance_count, bill_refs"
        )
        rows = (
            await session.execute(
                _sql(
                    f"SELECT {cols} FROM oe_norm_precedent "
                    "ORDER BY (total IS NOT NULL AND total > 0) DESC, "
                    "         instance_count DESC NULLS LAST LIMIT :lim"
                ),
                {"lim": limit},
            )
        ).mappings().all()
        precedents = [gaudi_analysis._precedent_row(dict(r), unit) for r in rows]
        return {"precedents": precedents, "norms": []}
    precedents = await gaudi_analysis.precedent_search(
        session, q, unit, limit=15
    )
    norms = await gaudi_analysis.norm_search(session, q, unit, limit=limit)
    return {"precedents": precedents, "norms": norms}


@router.post(
    "/boqs/{boq_id}/positions/from-norm-recipe",
    summary="Create a position straight from a picked analysis/norm recipe",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def create_position_from_norm_recipe(
    boq_id: uuid.UUID,
    data: NormRecipeApplyRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Pick a recipe in the modal -> position appears fully written.

    The position is created bare (name + unit + quantity, ``manual``
    source), then the single canonical apply runs on it: precedent rows
    mint ``precedent_recipe`` resources (priced subset lands, unpriced
    rows audit to ``metadata.norm_analysis.unpriced``), a УСН norm runs
    the resrec explosion and either prices fully or 422s naming the
    missing component keys. Whatever the apply raises, the created
    position id rides in the 422 detail so the caller can finish the
    recipe on that same position instead of leaving an unexplained bare
    row behind.
    """
    from app.modules.norm_expansion import gaudi_analysis  # noqa: F401 - apply re-imports; kept explicit for the reader
    from sqlalchemy import text as _sql

    await _verify_boq_owner(session, boq_id, user_id, payload)

    if (data.precedent_id is None) == (data.jifwr is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="exactly one of precedent_id or jifwr is required",
        )

    if data.precedent_id is not None:
        row = (
            await session.execute(
                _sql("SELECT name, unit FROM oe_norm_precedent WHERE id = :p"),
                {"p": str(data.precedent_id)},
            )
        ).mappings().first()
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="precedent not found"
            )
        name, unit = row["name"], row["unit"]
        ref_tag = f"АНА-{str(data.precedent_id)[:8]}"
        apply_req = NormAnalysisApplyRequest(
            precedent_id=data.precedent_id,
            rates=data.rates,
            card_codes=data.card_codes,
            set_unit_rate=True,
            supply=data.supply,
            supply_skipped=data.supply_skipped,
        )
    else:
        row = (
            await session.execute(
                _sql("SELECT name, unit FROM oe_norm_task WHERE jifwr = :j LIMIT 1"),
                {"j": data.jifwr},
            )
        ).mappings().first()
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="norm not found"
            )
        name, unit = row["name"], row["unit"]
        ref_tag = f"У-{data.jifwr}"
        apply_req = NormAnalysisApplyRequest(
            jifwr=data.jifwr,
            rates=data.rates,
            card_codes=data.card_codes,
            set_unit_rate=True,
            supply=data.supply,
            supply_skipped=data.supply_skipped,
        )

    # BOQ-unique ordinal: the recipe's own ref is the legible head; a
    # numeric tail disambiguates a second application of the same recipe.
    ordinal = ref_tag
    suffix = 2
    while await service.position_repo.ordinal_exists(boq_id, ordinal):
        ordinal = f"{ref_tag}-{suffix}"
        suffix += 1

    position = await service.add_position(
        PositionCreate(
            boq_id=boq_id,
            ordinal=ordinal,
            description=name,
            unit=unit or "бр.",
            quantity=float(data.quantity),
            unit_rate=Decimal("0"),
            source="manual",
        )
    )

    try:
        applied = await apply_position_norm_analysis(
            position.id, apply_req, user_id, payload, session, service
        )
    except HTTPException as exc:
        detail_out = dict(exc.detail) if isinstance(exc.detail, dict) else {"detail": exc.detail}
        detail_out["created_position_id"] = str(position.id)
        detail_out["created_ordinal"] = ordinal
        raise HTTPException(
            status_code=exc.status_code, detail=detail_out
        ) from exc

    return {
        "position_id": str(position.id),
        "ordinal": ordinal,
        "applied": applied,
    }


def _prefer_machinery(
    passing: list[dict[str, Any]], demand: frozenset[str]
) -> dict[str, Any] | None:
    """The batch's pick among candidates that already passed its gates, in
    their ranked order: when the line's work needs a machine, the first one
    whose recipe carries machinery; otherwise (or when none does) the first.
    A machine-less pick stays possible - the book may simply not list the
    lift - but never ahead of a passing candidate that lists one."""
    if not passing:
        return None
    if demand:
        for c in passing:
            if not c.get("machinery_missing"):
                return c
    return passing[0]


@router.post(
    "/boqs/{boq_id}/norm-analysis/auto-apply",
    summary="Авто-нормирай и приведи КСС - batch norm apply over un-normed lines",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def auto_apply_norm_analysis(
    boq_id: uuid.UUID,
    data: NormAutoApplyRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Attach the best УСН norm or awarded анализ to every un-normed leaf
    line, then - only when ``scale_confirm`` rides - conform each priced
    line's recipe to its committed KCC unit rate.

    The double gate is structural: ``confirm`` authorizes the batch write
    at all; ``scale_confirm`` authorizes the приведени-цени pass. Without
    the second flag recipes land at their own observed/derived rates and
    committed KCC prices are never recomputed. Only positions are written -
    the norm library, oe_norm_precedent and oe_costs_item stay untouched.

    Selection is strict: a complete precedent анализ scoring >= min_score
    wins; else the best unit-compatible УСН norm >= min_score - neither one
    ever with a size conflict against the line, nor naming another work or
    object than the line (``work_conflicts``, 2026-12-03). Compound
    (multi-element) lines, доставка-declaring lines and anything below the
    threshold stay in the operator's review queue - the batch never
    guesses.
    """
    if not data.confirm:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "confirm is required - a batch norm apply must never ride on implicit intent",
                "confirm_required": True,
            },
        )
    await _verify_boq_owner(session, boq_id, user_id, payload)
    # One bulk writer per bill (Batch A W3): a match, a bulk confirm or a second Авто-нормирай on
    # this bill gets 409 instead of racing these writes.
    from app.modules.boq import bulk_lock

    async with bulk_lock.hold(boq_id, "auto_norm"):
        return await _auto_apply_chunk(boq_id, data, user_id, payload, session, service)


def _is_pos_normed(md: dict[str, Any]) -> bool:
    if md.get("norm_jifwr"):
        return True
    na = md.get("norm_analysis") or {}
    if na.get("precedent") or na.get("jifwr"):
        return True
    res = md.get("resources")
    return isinstance(res, list) and any(
        isinstance(r, dict)
        and r.get("source") in ("gaudi_norm", "precedent_recipe", "company_analysis")
        for r in res
    )


def _auto_norm_pos_fingerprint(desc: str | None, unit: str | None, unit_rate: Any) -> str:
    rate_dec = _decimal_param(unit_rate) or Decimal("0")
    raw = f"{(desc or '').strip()}|{(unit or '').strip()}|{rate_dec}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


async def _load_auto_norm_checkpoint(session: Any, boq_id: uuid.UUID) -> dict[str, Any] | None:
    from sqlalchemy import text as _sql

    try:
        raw = (
            await session.execute(
                _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"),
                {"b": str(boq_id)},
            )
        ).scalar()
    except Exception:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return None
    if not isinstance(raw, dict):
        return None
    cp = raw.get("auto_norm_checkpoint")
    return dict(cp) if isinstance(cp, dict) else None


async def _save_auto_norm_checkpoint(
    session: Any, boq_id: uuid.UUID, checkpoint: dict[str, Any] | None
) -> None:
    from sqlalchemy import text as _sql

    try:
        raw = (
            await session.execute(
                _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"),
                {"b": str(boq_id)},
            )
        ).scalar()
    except Exception:
        return
    if isinstance(raw, str):
        try:
            md = json.loads(raw)
        except Exception:
            md = {}
    elif isinstance(raw, dict):
        md = dict(raw)
    else:
        md = {}
    if checkpoint is None:
        md.pop("auto_norm_checkpoint", None)
    else:
        md["auto_norm_checkpoint"] = checkpoint
    try:
        await session.execute(
            _sql("UPDATE oe_boq_boq SET metadata = CAST(:md AS jsonb) WHERE id = :b"),
            {"md": json.dumps(md, ensure_ascii=False), "b": str(boq_id)},
        )
    except Exception:
        # SQLite unit-test fallback where CAST(... AS jsonb) does not exist
        try:
            await session.execute(
                _sql("UPDATE oe_boq_boq SET metadata = :md WHERE id = :b"),
                {"md": json.dumps(md, ensure_ascii=False), "b": str(boq_id)},
            )
        except Exception:
            logger.debug("could not persist auto_norm_checkpoint on boq %s", boq_id, exc_info=True)


async def _restore_positions_metadata(
    session: Any, prior_metadata: dict[str, dict[str, Any]]
) -> int:
    """Restore pre-run metadata JSON on positions touched by a cancelled Авто-нормирай job."""
    from sqlalchemy import text as _sql

    restored = 0
    for pos_id, md in prior_metadata.items():
        payload_json = json.dumps(md or {}, ensure_ascii=False)
        try:
            await session.execute(
                _sql("UPDATE oe_boq_position SET metadata = CAST(:md AS jsonb) WHERE id = :id"),
                {"md": payload_json, "id": str(pos_id)},
            )
        except Exception:
            await session.execute(
                _sql("UPDATE oe_boq_position SET metadata = :md WHERE id = :id"),
                {"md": payload_json, "id": str(pos_id)},
            )
        restored += 1
    return restored


async def _auto_apply_chunk(
    boq_id: uuid.UUID,
    data: NormAutoApplyRequest,
    user_id: Any,
    payload: Any,
    session: Any,
    service: BOQService,
    *,
    cancel_check: Callable[[], bool] | None = None,
    on_line_done: Callable[[str, dict[str, Any], bool, Any], None] | None = None,
    prior_metadata_out: dict[str, dict[str, Any]] | None = None,
    preloaded_positions: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """One chunk of Авто-нормирай (up to ``data.limit`` un-normed lines). The caller has checked
    ``confirm``, the bill owner and holds the bill's bulk lock."""
    from app.modules.norm_expansion import gaudi_analysis
    from sqlalchemy import text as _sql

    if preloaded_positions is not None:
        positions = preloaded_positions
    else:
        positions = (
            await session.execute(
                _sql(
                    "SELECT id, parent_id, ordinal, description, unit, unit_rate, "
                    "quantity, metadata FROM oe_boq_position "
                    "WHERE boq_id = :b ORDER BY sort_order, id"
                ),
                {"b": str(boq_id)},
            )
        ).mappings().all()
    by_id = {str(p["id"]): p for p in positions}
    child_ids = {str(p["parent_id"]) for p in positions if p["parent_id"]}

    # Candidates: leaf lines with a description that carry no norm yet,
    # minus the ids earlier chunks of this run already decided.
    processed_prior = {str(x) for x in data.processed_ids}
    leaf_positions = [
        p
        for p in positions
        if str(p["id"]) not in child_ids
        and str(p["id"]) not in processed_prior
        and (p["unit"] or "").strip().lower() not in SECTION_UNITS
        and (p["description"] or "").strip()
    ]
    queue = [
        p for p in leaf_positions if not _is_pos_normed(dict(p["metadata"] or {}))
    ]
    # Only un-normed lines are ever queued (Batch A W1, 2026-11-24). A fallback used to queue
    # every leaf line once no un-normed line was left outside processed_ids; the UI loop keeps
    # calling until remaining = 0, so every run re-applied ALL previously normed lines - operator
    # choices included - after finishing the un-normed ones. A fully normed bill is now a no-op.
    remaining = len(queue)

    applied = 0
    scaled = 0
    applied_items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    decision_memo: dict[tuple[str, str, str], tuple[dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]]]] = {}

    from app.database import async_session_factory
    from app.modules.norm_expansion import norm_decision_cache as _ndc

    # Positions are independent writes but a single shared session
    # serializes every DB round-trip, so a small pool of lane workers
    # each carries one reused session + service; one line's commit can
    # never swallow a sibling's, and 6 sessions total replace the
    # 150-connection churn of a session-per-position pool.
    _LANES = 6

    async def _process_position(
        pos: Any,
        lane_session: Any,
        lane_service: BOQService,
    ) -> tuple[str, dict[str, Any], bool, dict[str, Any] | None]:
        """One line end-to-end on a lane session.

        Returns ("applied", item, scaled_flag, pending_cache_store) or
        ("skipped", skip_entry, False, None) - result tuples keep gather()
        output ordered like the sequential loop did.
        """
        desc = (pos["description"] or "").strip()
        unit = (pos["unit"] or "").strip() or None
        pos_rate_dec = _decimal_param(pos["unit_rate"]) or Decimal("0")
        if pos_rate_dec <= 0:
            return (
                "skipped",
                {
                    "position_id": str(pos["id"]),
                    "ordinal": pos["ordinal"],
                    "reason": "unpriced",
                },
                False,
                None,
            )
        # Section context: nearest ancestor header - same anchoring the
        # single-line analysis uses.
        section_context: str | None = None
        ancestor_id = pos["parent_id"]
        for _ in range(6):
            if ancestor_id is None:
                break
            ancestor = by_id.get(str(ancestor_id))
            if ancestor is None:
                break
            if (ancestor["unit"] or "").strip().lower() in SECTION_UNITS:
                if section_context is None:
                    section_context = ancestor["description"]
            ancestor_id = ancestor["parent_id"]

        # Multi-clause lines need a per-element allocation - that choice is
        # the operator's, never the batch's.
        if len(gaudi_analysis.split_work_clauses(desc)) > 1:
            return (
                "skipped",
                {
                    "position_id": str(pos["id"]),
                    "ordinal": pos["ordinal"],
                    "reason": "compound",
                },
                False,
                None,
            )

        try:
                    from app.modules.boq.tender_package import (
                        apply_inhouse_company_analysis_to_position,
                        is_modern_non_sek_item,
                    )

                    # Strict Two-Tier СЕК/УСН vs. Фирмен Анализ Gate +
                    # memoization across identical (desc, unit,
                    # section_context); the persistent signature-keyed
                    # decision cache sits between the two so repeat work
                    # - any phrasing, any bill - skips both searches.
                    memo_k = (desc, unit or "", section_context or "")
                    demand = machinery_demand(desc)
                    cached_dec = decision_memo.get(memo_k)
                    sig_key: str | None = None
                    cache_hit: dict[str, Any] | None = None
                    if cached_dec is not None:
                        best_norm, best_prec, cands = cached_dec
                    else:
                        sig_key = _ndc.decision_key(desc, unit, section_context, data.min_score)
                        cache_hit = await _ndc.lookup(
                            lane_session, sig_key, data.min_score
                        )
                    if cache_hit is not None:
                        # Verdict replayed exactly as decided: kind carries
                        # which branch the gates originally chose.
                        if cache_hit["kind"] == "norm":
                            best_norm = {
                                "jifwr": cache_hit["jifwr"],
                                "score": cache_hit["score"],
                                "name": cache_hit.get("name") or "",
                                "unit_compatible": True,
                            }
                            best_prec = None
                        else:
                            best_norm = None
                            best_prec = {
                                "id": cache_hit["precedent_id"],
                                "jifwr": cache_hit["jifwr"],
                                "score": cache_hit["score"],
                                "name": cache_hit.get("name") or "",
                                "recipe_complete": True,
                                "unit_compatible": True,
                            }
                        cands = []
                    elif cached_dec is None:
                        modern_non_sek = is_modern_non_sek_item(desc)
                        cands = (
                            []
                            if modern_non_sek
                            else await gaudi_analysis.norm_candidates(
                                lane_session, desc, unit, context=section_context, limit=5
                            )
                        )
                        # Never a norm that names another work or object (2026-12-03):
                        # 'ПЕРВАЗИ ДЪРВЕНИ' for 'демонтаж первази', 'ГЪРНЕ НА СПИРАТЕЛЕН
                        # КРАН' for a valve - it stays in the drawer for the operator.
                        best_norm = _prefer_machinery(
                            [
                                c
                                for c in cands
                                if c.get("unit_compatible")
                                and not c.get("spec_conflicts")
                                and not c.get("material_conflicts")
                                and not c.get("work_conflicts")
                                and float(c.get("score") or 0) >= max(data.min_score, 0.72)
                            ],
                            demand,
                        )
                        # A machine-less norm for work that needs a machine is not
                        # strong enough to skip the awarded analyses (2026-12-03).
                        if (
                            best_norm is not None
                            and float(best_norm.get("score") or 0) >= 0.78
                            and not (demand and best_norm.get("machinery_missing"))
                        ):
                            precs = []
                        else:
                            precs = await gaudi_analysis.precedent_suggestions(
                                lane_session, desc, unit, context=section_context, limit=5
                            )
                        # A size-, material- or work/object-conflicted analysis is never
                        # auto-applied - the same gates the norm pick above has (2026-12-03);
                        # it stays in the drawer for the operator.
                        best_prec = _prefer_machinery(
                            [
                                p
                                for p in precs
                                if p.get("recipe_complete")
                                and p.get("unit_compatible")
                                and not p.get("spec_conflicts")
                                and not p.get("material_conflicts")
                                and not p.get("work_conflicts")
                                and float(p.get("score") or 0) >= data.min_score
                            ],
                            demand,
                        )
                        decision_memo[memo_k] = (best_norm, best_prec, cands)
                    body: dict[str, Any]
                    # Machinery demand decides between a norm and an analysis
                    # before the score does: the one that carries the machine
                    # the work needs wins over the one that does not.
                    norm_gap = bool(
                        demand and best_norm is not None and best_norm.get("machinery_missing")
                    )
                    prec_gap = bool(
                        demand and best_prec is not None and best_prec.get("machinery_missing")
                    )
                    if best_norm is not None and (
                        best_prec is None
                        or (prec_gap and not norm_gap)
                        or (
                            float(best_prec.get("score") or 0) < 0.92
                            and not (norm_gap and not prec_gap)
                        )
                    ):
                        best_prec = None
                        body = {
                            "jifwr": best_norm["jifwr"],
                            "rates": {},
                            "supply_skipped": True,
                        }
                    elif best_prec is not None:
                        body = {
                            "jifwr": None,
                            "precedent_id": str(best_prec["id"]),
                            "rates": {},
                            "supply_skipped": True,
                        }
                    else:
                        # Last resort before the in-house analysis - still never
                        # a size-conflicted norm (operator, 2026-12-03): 'ф 20'
                        # must not land on 'ТОПЛОИЗОЛАЦИЯ Ø110' - nor one naming
                        # another work or object.
                        best_norm = _prefer_machinery(
                            [
                                c
                                for c in cands
                                if c.get("unit_compatible")
                                and not c.get("spec_conflicts")
                                and not c.get("material_conflicts")
                                and not c.get("work_conflicts")
                                and float(c.get("score") or 0) >= data.min_score
                            ],
                            demand,
                        )
                        if best_norm is None:
                            pos_rate = float(_decimal_param(pos["unit_rate"]) or Decimal("0"))
                            if pos_rate > 0:
                                if cancel_check is not None and cancel_check():
                                    return ("cancelled", {}, False, None)
                                fa_out = await apply_inhouse_company_analysis_to_position(
                                    lane_session,
                                    str(pos["id"]),
                                    str(pos["ordinal"] or ""),
                                    desc,
                                    unit or "бр.",
                                    pos_rate,
                                    section_context,
                                )
                                return (
                                    "applied",
                                    {
                                        "position_id": str(pos["id"]),
                                        "ordinal": str(pos["ordinal"] or ""),
                                        "description": desc[:120],
                                        "jifwr": fa_out["jifwr"],
                                        "norm_name": fa_out["norm_name"][:140],
                                        "score": 1.0,
                                        "scaled_to_kcc": True,
                                    },
                                    True,
                                    None,
                                )
                            return (
                                "skipped",
                                {
                                    "position_id": str(pos["id"]),
                                    "ordinal": pos["ordinal"],
                                    "reason": "no_candidate",
                                },
                                False,
                                None,
                            )
                        body = {
                            "jifwr": best_norm["jifwr"],
                            "rates": {},
                            "supply_skipped": True,
                        }

                    wants_scale = data.scale_confirm and _decimal_param(
                        pos["unit_rate"]
                    ) not in (None, Decimal("0"))
                    body["scale_to_position_rate"] = wants_scale
                    body["scale_confirm"] = wants_scale
                    req = NormAnalysisApplyRequest(**body)
                    if cancel_check is not None and cancel_check():
                        return ("cancelled", {}, False, None)
                    try:
                        # Per-position apply (systematic-debugging verified: service.update_position
                        # commits the transaction, so wrapping it in begin_nested() raised
                        # InvalidRequestError on every position).
                        out = await apply_position_norm_analysis(
                            uuid.UUID(str(pos["id"])),
                            req,
                            user_id,
                            payload,
                            lane_session,
                            lane_service,
                        )
                    except HTTPException as exc:
                        is_scale_incomplete = (
                            wants_scale
                            and exc.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
                            and (
                                (isinstance(exc.detail, dict) and exc.detail.get("scale_incomplete_recipe"))
                                or exc.detail == "recipe total is zero - nothing to scale"
                            )
                        )
                        if is_scale_incomplete:
                            body["scale_to_position_rate"] = False
                            body["scale_confirm"] = False
                            req_unscaled = NormAnalysisApplyRequest(**body)
                            try:
                                out = await apply_position_norm_analysis(
                                    uuid.UUID(str(pos["id"])),
                                    req_unscaled,
                                    user_id,
                                    payload,
                                    lane_session,
                                    lane_service,
                                )
                            except HTTPException as exc2:
                                return (
                                    "skipped",
                                    {
                                        "position_id": str(pos["id"]),
                                        "ordinal": pos["ordinal"],
                                        "reason": (
                                            exc2.detail.get("detail", "apply_failed")
                                            if isinstance(exc2.detail, dict)
                                            else str(exc2.detail)
                                        )[:160],
                                    },
                                    False,
                                    None,
                                )
                        else:
                            return (
                                "skipped",
                                {
                                    "position_id": str(pos["id"]),
                                    "ordinal": pos["ordinal"],
                                    "reason": (
                                        exc.detail.get("detail", "apply_failed")
                                        if isinstance(exc.detail, dict)
                                        else str(exc.detail)
                                    )[:160],
                                },
                                False,
                                None,
                            )
                    pending_store = None
                    if cache_hit is None and sig_key is not None:
                        chosen = best_prec if best_prec is not None else best_norm
                        pending_store = {
                            "key": sig_key,
                            "kind": "precedent" if best_prec is not None else "norm",
                            "jifwr": (
                                (best_prec or {}).get("jifwr")
                                if best_prec is not None
                                else best_norm["jifwr"]
                            ),
                            "precedent_id": (
                                str(best_prec["id"]) if best_prec is not None else None
                            ),
                            "score": float(chosen.get("score") or 0),
                            "name": str(chosen.get("name") or ""),
                        }
                    chosen_code = (
                        str(best_prec.get("jifwr") or "Анализ")
                        if best_prec is not None
                        else str(best_norm["jifwr"])
                    )
                    chosen_name = (
                        str(best_prec.get("name") or "")
                        if best_prec is not None
                        else str(best_norm["name"] or "")
                    )
                    chosen_score = round(
                        float((best_prec if best_prec is not None else best_norm).get("score") or 0),
                        4,
                    )
                    return (
                        "applied",
                        {
                            "position_id": str(pos["id"]),
                            "ordinal": str(pos["ordinal"] or ""),
                            "description": desc[:120],
                            "jifwr": chosen_code,
                            "norm_name": chosen_name[:140],
                            "score": chosen_score,
                            "scaled_to_kcc": bool(out.get("scaled_to_kcc")),
                            # the work needs a machine and the applied recipe lists none
                            "machinery_missing": bool(
                                demand
                                and (best_prec if best_prec is not None else best_norm).get(
                                    "machinery_missing"
                                )
                            ),
                        },
                        bool(out.get("scaled_to_kcc")),
                        pending_store,
                    )
        except Exception as exc:  # one bad line must never kill the batch
            # ...nor the lane: a DB-level error leaves this lane's session in a failed
            # transaction, and every later line on the lane would then be skipped as
            # error:PendingRollbackError (hunt 2026-11-23). The lane worker commits each
            # applied line (F30 fix), so rolling back here only discards this line's state.
            try:
                await lane_session.rollback()
            except Exception:  # noqa: BLE001 - recovery must not raise
                pass
            return (
                "skipped",
                {
                    "position_id": str(pos["id"]),
                    "ordinal": pos["ordinal"],
                    "reason": f"error:{type(exc).__name__}",
                },
                False,
                None,
            )

    # Worker pool: each lane owns one session and drains the shared
    # queue; index-tagged results restore the original line order.
    indexed: dict[int, tuple[str, dict[str, Any], bool, dict[str, Any] | None]] = {}
    work = list(enumerate(queue[: data.limit]))
    cursor = iter(work)

    # Pre-warm the corpus indexes + decision cache on the shared session
    # before lanes fan out: six cold lanes would otherwise race to build
    # the same 380k-row indexes and pay the build cost ~6x over.
    if work:
        try:
            _w = work[0][1]
            _wd = (_w["description"] or "").strip()
            _wu = (_w["unit"] or "").strip() or None
            await gaudi_analysis.norm_candidates(session, _wd, _wu, limit=1)
            await gaudi_analysis.precedent_suggestions(session, _wd, _wu, limit=1)
            _ndc.decision_key(_wd, _wu, None)
            await _ndc.lookup(session, "__prewarm__", 0.0)
        except Exception:
            pass

    async def _worker() -> None:
        # One line = one transaction (BUGHUNT F30 root cause, 2026-11-24). Lane sessions come from
        # async_session_factory(), and neither apply_position_norm_analysis nor update_position
        # commits - only the request session is committed by get_session(). Lane work used to
        # persist only when a later in-house line on the same lane committed, so each lane's tail
        # was rolled back at close: 121-148 "applied" lines lost per run, a different set each run.
        async with async_session_factory() as lane_session:
            lane_service = BOQService(lane_session)
            for i, pos in cursor:
                if cancel_check is not None and cancel_check():
                    break
                # Yield between lines so /cancel and poll requests are serviced immediately.
                await asyncio.sleep(0)
                if cancel_check is not None and cancel_check():
                    break
                prior_md = (
                    copy.deepcopy(dict(pos["metadata"] or {}))
                    if prior_metadata_out is not None
                    else None
                )
                res = await _process_position(pos, lane_session, lane_service)
                if res[0] == "cancelled":
                    try:
                        await lane_session.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    break
                if res[0] == "applied":
                    is_inhouse = str(res[1].get("jifwr") or "").startswith("ФА-")
                    if not is_inhouse and cancel_check is not None and cancel_check():
                        try:
                            await lane_session.rollback()
                        except Exception:  # noqa: BLE001
                            pass
                        break
                    try:
                        await lane_session.commit()
                    except Exception as exc:  # noqa: BLE001 - a failed commit is a skip, never a 500
                        try:
                            await lane_session.rollback()
                        except Exception:  # noqa: BLE001 - recovery must not raise
                            pass
                        res = (
                            "skipped",
                            {
                                "position_id": str(pos["id"]),
                                "ordinal": pos["ordinal"],
                                "reason": f"error:commit_{type(exc).__name__}",
                            },
                            False,
                            None,
                        )
                    else:
                        if prior_metadata_out is not None and prior_md is not None:
                            prior_metadata_out[str(pos["id"])] = prior_md
                else:
                    # A skip may have flushed partial state before it gave up; drop it so the
                    # next line starts on a clean transaction.
                    try:
                        await lane_session.rollback()
                    except Exception:  # noqa: BLE001 - recovery must not raise
                        pass
                indexed[i] = res
                if on_line_done is not None:
                    on_line_done(res[0], res[1], res[2], pos)

    chunk_boq_meta: dict[str, Any] = {}
    if work:
        try:
            chunk_boq_meta = (
                await session.execute(
                    _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"),
                    {"b": str(boq_id)},
                )
            ).scalar() or {}
        except Exception:
            chunk_boq_meta = {}

    _boq_ctx_token = _AUTO_APPLY_BOQ_CTX.set((boq_id, chunk_boq_meta))
    try:
        await asyncio.gather(
            *(_worker() for _ in range(min(_LANES, len(work)))),
            return_exceptions=True,
        )
    finally:
        _AUTO_APPLY_BOQ_CTX.reset(_boq_ctx_token)
    # A lane that dies before draining its share degrades those lines to
    # skips, never a 500 - same honesty rule as one bad line.
    def _or_skip(i: int) -> tuple[str, dict[str, Any], bool, dict[str, Any] | None]:
        hit = indexed.get(i)
        if hit is not None:
            return hit
        pos = work[i][1]
        return (
            "skipped",
            {
                "position_id": str(pos["id"]),
                "ordinal": pos["ordinal"],
                "reason": "error:lane_died",
            },
            False,
            None,
        )

    cancelled_mid = bool(cancel_check is not None and cancel_check())
    if cancelled_mid:
        completed_indices = sorted(indexed.keys())
        results = [indexed[i] for i in completed_indices]
        done_ids = [str(work[i][1]["id"]) for i in completed_indices]
    else:
        results = [_or_skip(i) for i in range(len(work))]
        done_ids = [str(p["id"]) for p in queue[: data.limit]]
    pending_stores: list[dict[str, Any]] = []
    for kind, item_payload, was_scaled, pending in results:
        if kind == "applied":
            applied += 1
            applied_items.append(item_payload)
            if was_scaled:
                scaled += 1
            if pending is not None:
                pending_stores.append(pending)
        else:
            skipped.append(item_payload)
    for ps in pending_stores:
        await _ndc.store(
            session,
            ps["key"],
            kind=ps["kind"],
            jifwr=ps["jifwr"],
            precedent_id=ps["precedent_id"],
            score=ps["score"],
            name=ps["name"],
            flush=False,
        )
    if pending_stores:
        await _ndc.flush_async()
    remaining = len(queue) - applied - len(skipped)

    return {
        "boq_id": str(boq_id),
        "candidates": len(queue),
        "processed": len(done_ids),
        "processed_ids": done_ids,
        "applied": applied,
        "scaled_to_kcc": scaled,
        "applied_items": applied_items,
        "skipped": skipped,
        "remaining": max(0, remaining),
        "norm_db_written": False,
    }


# ── Авто-нормирай as a background job (Batch A W4, 2026-11-24; stop/rollback/resume 2026-12-03) ──
#
# The job loops ``_auto_apply_chunk`` server-side, holds the bill's bulk lock while running,
# updates counters per line, halts immediately on ``cancel`` between lines, keeps pre-apply
# metadata snapshots so the operator can choose Keep vs Discard after stopping, and stores a
# compact ``auto_norm_checkpoint`` in ``oe_boq_boq.metadata`` so restarting resumes exactly
# where the previous stopped run ended.
_AUTO_NORM_JOBS: dict[uuid.UUID, dict[str, Any]] = {}
_ACTIVE_AUTO_NORM: dict[uuid.UUID, uuid.UUID] = {}
_AUTO_NORM_TASKS: set[asyncio.Task[Any]] = set()
_AUTO_NORM_TTL_S = 6 * 3600
_AUTO_NORM_CHUNK = 200


def _auto_norm_view(job: dict[str, Any], items_from: int = 0) -> dict[str, Any]:
    items = job["items"]
    start = max(0, min(int(items_from or 0), len(items)))
    prior_meta = job.get("prior_metadata") or {}
    awaiting = bool(
        job["status"] == "cancelled"
        and job["applied"] > 0
        and job.get("resolution") is None
    )
    return {
        "job_id": str(job["job_id"]),
        "boq_id": str(job["boq_id"]),
        "status": job["status"],
        "started_at": job["started_at"].isoformat(),
        "finished_at": job["finished_at"].isoformat() if job["finished_at"] else None,
        "applied": job["applied"],
        "scaled_to_kcc": job["scaled_to_kcc"],
        "skipped": job["skipped"],
        "processed": job["processed"],
        "remaining": job["remaining"],
        "candidates": job["candidates"],
        "items_total": len(items),
        "items_from": start,
        "items": items[start:],
        "error": job["error"],
        "cancel_requested": job["cancel"],
        "awaiting_decision": awaiting,
        "resolution": job.get("resolution"),
        "rollback_count": len(prior_meta),
        "last_ordinal": job.get("last_ordinal"),
    }


def _auto_norm_prune() -> None:
    now = datetime.now(UTC)
    for jid in [
        j
        for j, job in _AUTO_NORM_JOBS.items()
        if job["status"] != "running" and (now - job["started_at"]).total_seconds() > _AUTO_NORM_TTL_S
    ]:
        dropped = _AUTO_NORM_JOBS.pop(jid, None)
        if dropped is not None and _ACTIVE_AUTO_NORM.get(dropped["boq_id"]) == jid:
            _ACTIVE_AUTO_NORM.pop(dropped["boq_id"], None)


async def _run_auto_norm_job(job: dict[str, Any], data: NormAutoApplyRequest, user_id: Any, payload: Any) -> None:
    from app.database import async_session_factory
    from app.modules.boq import bulk_lock
    from app.modules.norm_expansion import norm_decision_cache as _ndc
    from sqlalchemy import text as _sql

    seen: list[str] = []
    skipped_fps: dict[str, str] = {}
    try:
        # Load the bill's positions ONCE for the whole job instead of re-fetching full
        # JSONB metadata on every 200-line chunk.
        async with async_session_factory() as init_s:
            positions = (
                await init_s.execute(
                    _sql(
                        "SELECT id, parent_id, ordinal, description, unit, unit_rate, "
                        "quantity, metadata FROM oe_boq_position "
                        "WHERE boq_id = :b ORDER BY sort_order, id"
                    ),
                    {"b": str(job["boq_id"])},
                )
            ).mappings().all()
            prior_cp = await _load_auto_norm_checkpoint(init_s, job["boq_id"])
            job["prior_checkpoint"] = copy.deepcopy(prior_cp) if prior_cp else None
            if not data.resume and prior_cp is not None:
                await _save_auto_norm_checkpoint(init_s, job["boq_id"], None)
                await init_s.commit()
                prior_cp = None

        pos_by_id = {str(p["id"]): p for p in positions}
        child_ids = {str(p["parent_id"]) for p in positions if p["parent_id"]}

        # Resume: skip previously-skipped lines whose (description, unit, unit_rate)
        # have not changed since the stopped run, under the same DECISION_LOGIC & min_score.
        if (
            data.resume
            and isinstance(prior_cp, dict)
            and prior_cp.get("decision_logic") == _ndc.DECISION_LOGIC
            and abs(float(prior_cp.get("min_score", -1)) - float(data.min_score)) < 1e-4
        ):
            stored_fps = prior_cp.get("skipped_fingerprints") or {}
            if isinstance(stored_fps, dict):
                for pid, fp in stored_fps.items():
                    p_row = pos_by_id.get(str(pid))
                    if p_row is None:
                        continue
                    cur_fp = _auto_norm_pos_fingerprint(
                        p_row["description"], p_row["unit"], p_row["unit_rate"]
                    )
                    if cur_fp == fp:
                        seen.append(str(pid))
                        skipped_fps[str(pid)] = cur_fp

        seeded_set = set(seen)
        initial_queue = [
            p
            for p in positions
            if str(p["id"]) not in child_ids
            and str(p["id"]) not in seeded_set
            and (p["unit"] or "").strip().lower() not in SECTION_UNITS
            and (p["description"] or "").strip()
            and not _is_pos_normed(dict(p["metadata"] or {}))
        ]
        job["candidates"] = len(initial_queue)
        job["remaining"] = len(initial_queue)

        def _on_line_done(kind: str, item_payload: dict[str, Any], was_scaled: bool, pos: Any) -> None:
            job["processed"] += 1
            job["remaining"] = max(0, (job["remaining"] or 0) - 1)
            if pos.get("ordinal") is not None:
                job["last_ordinal"] = str(pos["ordinal"])
            if kind == "applied":
                job["applied"] += 1
                if was_scaled:
                    job["scaled_to_kcc"] += 1
                job["items"].append(item_payload)
            else:
                job["skipped"] += 1
                skipped_fps[str(pos["id"])] = _auto_norm_pos_fingerprint(
                    pos["description"], pos["unit"], pos["unit_rate"]
                )

        while not job["cancel"]:
            chunk = data.model_copy(update={"processed_ids": list(seen), "limit": _AUTO_NORM_CHUNK})
            async with async_session_factory() as s:
                out = await _auto_apply_chunk(
                    job["boq_id"],
                    chunk,
                    user_id,
                    payload,
                    s,
                    BOQService(s),
                    cancel_check=lambda: bool(job["cancel"]),
                    on_line_done=_on_line_done,
                    prior_metadata_out=job["prior_metadata"],
                    preloaded_positions=positions,
                )
                await s.commit()
            seen += out.get("processed_ids") or [x["position_id"] for x in out["skipped"]]
            job["remaining"] = out["remaining"]
            if out["processed"] == 0 or out["remaining"] <= 0:
                break

        if job["cancel"]:
            job["status"] = "cancelled"
            checkpoint = {
                "decision_logic": _ndc.DECISION_LOGIC,
                "min_score": float(data.min_score),
                "scale_confirm": bool(data.scale_confirm),
                "last_ordinal": job.get("last_ordinal"),
                "applied_count": job["applied"],
                "skipped_count": len(skipped_fps),
                "remaining_count": int(job["remaining"] or 0),
                "skipped_fingerprints": skipped_fps,
                "updated_at": datetime.now(UTC).isoformat(),
            }
            async with async_session_factory() as cp_s:
                await _save_auto_norm_checkpoint(cp_s, job["boq_id"], checkpoint)
                await cp_s.commit()
            if job["applied"] == 0:
                job["resolution"] = "kept"
                job["prior_metadata"].clear()
        else:
            job["status"] = "done"
            job["prior_metadata"].clear()
            async with async_session_factory() as cp_s:
                await _save_auto_norm_checkpoint(cp_s, job["boq_id"], None)
                await cp_s.commit()
    except Exception as exc:  # noqa: BLE001 - the job handle is where it lands
        logger.exception("auto-norm job %s failed: %s", job["job_id"], exc)
        job["status"] = "failed"
        job["error"] = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        if job["status"] == "running":
            job["status"] = "failed"
            job["error"] = "job interrupted"
        job["finished_at"] = datetime.now(UTC)
        keep_active_for_decision = (
            job["status"] == "cancelled"
            and job["applied"] > 0
            and job.get("resolution") is None
        )
        if not keep_active_for_decision and _ACTIVE_AUTO_NORM.get(job["boq_id"]) == job["job_id"]:
            _ACTIVE_AUTO_NORM.pop(job["boq_id"], None)
        bulk_lock.release(job["boq_id"], job["lock_token"])


@router.get(
    "/boqs/{boq_id}/norm-analysis/auto-apply/checkpoint",
    summary="Read any saved resume checkpoint for Авто-нормирай on this bill",
    response_model=None,
)
async def get_auto_norm_checkpoint(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    min_score: float = 0.80,
) -> dict[str, Any]:
    from app.modules.norm_expansion import norm_decision_cache as _ndc
    from sqlalchemy import text as _sql

    await _verify_boq_owner(session, boq_id, user_id, payload)
    positions = (
        await session.execute(
            _sql(
                "SELECT id, parent_id, ordinal, description, unit, unit_rate, metadata "
                "FROM oe_boq_position WHERE boq_id = :b ORDER BY sort_order, id"
            ),
            {"b": str(boq_id)},
        )
    ).mappings().all()
    child_ids = {str(p["parent_id"]) for p in positions if p["parent_id"]}
    unnormed = [
        p
        for p in positions
        if str(p["id"]) not in child_ids
        and (p["unit"] or "").strip().lower() not in SECTION_UNITS
        and (p["description"] or "").strip()
        and not _is_pos_normed(dict(p["metadata"] or {}))
    ]
    cp = await _load_auto_norm_checkpoint(session, boq_id)
    if not cp:
        return {
            "has_checkpoint": False,
            "last_ordinal": None,
            "applied_count": 0,
            "skipped_count": 0,
            "remaining_resume": len(unnormed),
            "remaining_all": len(unnormed),
            "updated_at": None,
            "decision_logic_matches": True,
        }
    logic_ok = (
        cp.get("decision_logic") == _ndc.DECISION_LOGIC
        and abs(float(cp.get("min_score", -1)) - float(min_score)) < 1e-4
    )
    stored_fps = cp.get("skipped_fingerprints") if isinstance(cp.get("skipped_fingerprints"), dict) else {}
    skippable = 0
    if logic_ok:
        for p in unnormed:
            pid = str(p["id"])
            if pid in stored_fps and stored_fps[pid] == _auto_norm_pos_fingerprint(
                p["description"], p["unit"], p["unit_rate"]
            ):
                skippable += 1
    remaining_resume = max(0, len(unnormed) - skippable)
    return {
        "has_checkpoint": bool(logic_ok and (skippable > 0 or cp.get("last_ordinal"))),
        "last_ordinal": cp.get("last_ordinal"),
        "applied_count": int(cp.get("applied_count") or 0),
        "skipped_count": skippable,
        "remaining_resume": remaining_resume,
        "remaining_all": len(unnormed),
        "updated_at": cp.get("updated_at"),
        "decision_logic_matches": logic_ok,
    }


@router.post(
    "/boqs/{boq_id}/norm-analysis/auto-apply/jobs",
    summary="Авто-нормирай КСС as a background job (start, or return the running one)",
    dependencies=[Depends(RequirePermission("boq.update"))],
    status_code=status.HTTP_202_ACCEPTED,
    response_model=None,
)
async def start_auto_norm_job(
    boq_id: uuid.UUID,
    data: NormAutoApplyRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    if not data.confirm:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "confirm is required - a batch norm apply must never ride on implicit intent",
                "confirm_required": True,
            },
        )
    await _verify_boq_owner(session, boq_id, user_id, payload)
    _auto_norm_prune()
    active = _ACTIVE_AUTO_NORM.get(boq_id)
    if active is not None and (existing_job := _AUTO_NORM_JOBS.get(active)) is not None:
        if existing_job["status"] == "running":
            return _auto_norm_view(existing_job)
        # A previous cancelled job awaiting decision is implicitly finalized as kept when
        # the operator explicitly starts a fresh/resumed pass.
        existing_job["resolution"] = existing_job.get("resolution") or "kept"
        existing_job["prior_metadata"].clear()
        _ACTIVE_AUTO_NORM.pop(boq_id, None)
    from app.modules.boq import bulk_lock

    try:
        token = bulk_lock.acquire(boq_id, "auto_norm")
    except bulk_lock.BillBusy as exc:
        raise bulk_lock.busy_http(exc) from None
    job = {
        "job_id": uuid.uuid4(),
        "boq_id": boq_id,
        "status": "running",
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "applied": 0,
        "scaled_to_kcc": 0,
        "skipped": 0,
        "processed": 0,
        "remaining": None,
        "candidates": None,
        "items": [],
        "error": None,
        "cancel": False,
        "lock_token": token,
        "prior_metadata": {},
        "prior_checkpoint": None,
        "resolution": None,
        "last_ordinal": None,
    }
    _AUTO_NORM_JOBS[job["job_id"]] = job
    _ACTIVE_AUTO_NORM[boq_id] = job["job_id"]
    task = asyncio.create_task(_run_auto_norm_job(job, data, user_id, payload))
    _AUTO_NORM_TASKS.add(task)
    task.add_done_callback(_AUTO_NORM_TASKS.discard)
    return _auto_norm_view(job)


@router.get(
    "/boqs/{boq_id}/norm-analysis/auto-apply/jobs/active",
    summary="The running (or stopped awaiting decision) Авто-нормирай job for this bill",
    response_model=None,
)
async def get_active_auto_norm_job(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    items_from: int = 0,
) -> dict[str, Any]:
    await _verify_boq_owner(session, boq_id, user_id, payload)
    jid = _ACTIVE_AUTO_NORM.get(boq_id)
    job = _AUTO_NORM_JOBS.get(jid) if jid is not None else None
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No active Авто-нормирай job")
    return _auto_norm_view(job, items_from)


@router.get(
    "/boqs/{boq_id}/norm-analysis/auto-apply/jobs/{job_id}",
    summary="Poll one Авто-нормирай job (items_from = applied items already received)",
    response_model=None,
)
async def get_auto_norm_job(
    boq_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    items_from: int = 0,
) -> dict[str, Any]:
    await _verify_boq_owner(session, boq_id, user_id, payload)
    job = _AUTO_NORM_JOBS.get(job_id)
    if job is None or job["boq_id"] != boq_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Авто-нормирай job not found (finished long ago or the app restarted)",
        )
    return _auto_norm_view(job, items_from)


@router.post(
    "/boqs/{boq_id}/norm-analysis/auto-apply/jobs/{job_id}/cancel",
    summary="Stop an Авто-нормирай job promptly between lines (then prompt Keep vs Discard)",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def cancel_auto_norm_job(
    boq_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    await _verify_boq_owner(session, boq_id, user_id, payload)
    job = _AUTO_NORM_JOBS.get(job_id)
    if job is None or job["boq_id"] != boq_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Авто-нормирай job not found")
    if job["status"] == "running":
        job["cancel"] = True
    return _auto_norm_view(job)


@router.post(
    "/boqs/{boq_id}/norm-analysis/auto-apply/jobs/{job_id}/resolve",
    summary="Keep applied rows (with resume checkpoint) or discard/rollback after stopping",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def resolve_auto_norm_job(
    boq_id: uuid.UUID,
    job_id: uuid.UUID,
    data: NormAutoJobResolveRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    from app.modules.boq import bulk_lock

    await _verify_boq_owner(session, boq_id, user_id, payload)
    job = _AUTO_NORM_JOBS.get(job_id)
    if job is None or job["boq_id"] != boq_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Авто-нормирай job not found")
    if job["status"] == "running":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Job is still running - wait for cancellation to settle before resolving",
        )
    if job.get("resolution") is not None:
        return _auto_norm_view(job)
    if data.action == "keep":
        job["resolution"] = "kept"
        job["prior_metadata"].clear()
        if _ACTIVE_AUTO_NORM.get(boq_id) == job_id:
            _ACTIVE_AUTO_NORM.pop(boq_id, None)
        return _auto_norm_view(job)

    # action == "discard": restore every position's pre-run metadata atomically and
    # restore any pre-run checkpoint.
    async with bulk_lock.hold(boq_id, "auto_norm"):
        prior_meta = dict(job.get("prior_metadata") or {})
        if prior_meta:
            await _restore_positions_metadata(session, prior_meta)
        await _save_auto_norm_checkpoint(session, boq_id, job.get("prior_checkpoint"))
        await session.commit()
    job["resolution"] = "discarded"
    job["applied"] = 0
    job["scaled_to_kcc"] = 0
    job["items"] = []
    job["prior_metadata"].clear()
    if _ACTIVE_AUTO_NORM.get(boq_id) == job_id:
        _ACTIVE_AUTO_NORM.pop(boq_id, None)
    return _auto_norm_view(job)


@router.post(
    "/hot-reload/",
    summary="Zero-restart dynamic runtime reload of all norm, precedent, corpus, and dictionary caches",
    # Install-wide and expensive: it was reachable without logging in (audit 2026-11-27).
    dependencies=[Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def hot_reload_runtime_caches(
    session: SessionDep,
) -> dict[str, Any]:
    """Invalidate and warm in-memory norm, precedent, corpus, and dictionary caches without restarting uvicorn."""
    from app.modules.norm_expansion.gaudi_analysis import hot_reload_norm_caches

    _NORM_DISCOVERY_CACHE.clear()
    res = hot_reload_norm_caches()
    return {"status": "ok", **res}


@router.get(
    "/eop-tender/{tender_id}/",
    summary="Pull and parse all tender docs & rules (.doc, .docx, .xlsx, .pdf, gabrules.xlsx) for a CAIS EOP Tender ID",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def get_eop_tender_intelligence(
    tender_id: str,
) -> dict[str, Any]:
    """Return extracted win/lose rules, pricing ceilings, schedule limits, and disqualification traps for an EOP Tender ID."""
    from app.modules.boq.tender_package import inspect_eop_tender

    return inspect_eop_tender(tender_id)


@router.post(
    "/boqs/{boq_id}/tender-package/",
    summary="Generate and validate the 5-file ZOP municipal tender package (КСС, Анализи, Линеен график, Работна ръка, Механизация)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def create_boq_tender_package(
    boq_id: uuid.UUID,
    data: dict[str, Any],
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """One-click generator and ZOP Commission Disqualification Validator for the 5-file municipal tender package."""
    from app.modules.boq.tender_package import (
        TenderPackageRequest,
        generate_boq_tender_package,
    )

    await _verify_boq_owner(session, boq_id, user_id, payload)
    from app.modules.boq import bulk_lock

    req = TenderPackageRequest(**(data or {}))
    async with bulk_lock.hold(boq_id, "tender_package"):
        res = await generate_boq_tender_package(session, str(boq_id), req)
    try:
        from pathlib import Path as _Path

        boq_data = await service.get_boq_with_positions(boq_id)
        if boq_data is not None:
            structured_data = await service.get_structured_boq(boq_id)
            custom_columns = await service.get_custom_columns(boq_id)
            from app.modules.projects.repository import ProjectRepository

            proj = await ProjectRepository(session).get_by_id(boq_data.project_id)
            proj_line = _project_line(proj)
            base_ccy = (getattr(proj, "currency", None) or "EUR").upper()
            xlsx_full = await asyncio.to_thread(
                _render_boq_xlsx,
                boq_data,
                structured_data,
                custom_columns=custom_columns,
                project_line=proj_line,
                base_ccy=base_ccy,
                fx_map={},
                linear_xlsx_bytes=None,
            )
            out_p = _Path(res["output_dir"]) / "КСС_пълен_експорт.xlsx"
            out_p.write_bytes(xlsx_full)
            if str(out_p) not in res.get("files", []):
                res.setdefault("files", []).append(str(out_p))
    except Exception:
        pass
    return res


@router.get(
    "/{boq_id}/tender-package/download/",
    summary="Download the generated tender package as a zip (works on remote deployments)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def download_boq_tender_package(
    boq_id: uuid.UUID,
    dir: str,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> StreamingResponse:
    """Stream the generated package dir as one zip.

    Generation writes to ``erp-data/exports/`` on the server - correct on a
    local install, unreachable when the app runs on a remote VM. This lane
    delivers the artifact to the client's browser instead. The ``dir`` query
    param must resolve inside ``<checkout>/erp-data/exports/`` - the
    deliverable zone - so nothing outside generated exports is ever served.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    from pathlib import Path as _Path

    from app.modules.boq.tender_package import _checkout_root

    exports_root = (_checkout_root() / "erp-data" / "exports").resolve()
    try:
        out_dir = _Path(dir).resolve()
        out_dir.relative_to(exports_root)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=400, detail="dir is outside the exports root")
    if not out_dir.is_dir():
        raise HTTPException(status_code=404, detail="no generated package at that dir")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(out_dir.iterdir()):
            if f.is_file():
                zf.write(f, f.name)
    buf.seek(0)
    tag = out_dir.name or str(boq_id)[:8]
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="tender_package_{tag}.zip"'},
    )


@router.get(
    "/all-active-boqs/",
    summary="List all active BOQs across all projects for cross-project comparison",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def list_all_active_boqs_across_projects(
    session: SessionDep,
) -> list[dict[str, Any]]:
    """Return all active BOQs across all projects with project name and position count for BOQCompareDrawer."""
    from sqlalchemy import text as _sql

    rows = (
        await session.execute(
            _sql(
                "SELECT b.id, b.name, b.project_id, COALESCE(p.name, 'Проект') AS project_name, "
                "b.parent_estimate_id, b.created_at, "
                "(SELECT count(*) FROM oe_boq_position pos WHERE pos.boq_id = b.id) AS positions_count "
                "FROM oe_boq_boq b "
                "LEFT JOIN oe_projects_project p ON p.id = b.project_id "
                "ORDER BY b.created_at DESC LIMIT 100"
            )
        )
    ).mappings().all()
    return [
        {
            "id": str(r["id"]),
            "name": str(r["name"] or "КСС"),
            "project_id": str(r["project_id"] or ""),
            "project_name": str(r["project_name"] or "Проект"),
            "parent_estimate_id": str(r["parent_estimate_id"]) if r["parent_estimate_id"] else None,
            "positions_count": int(r["positions_count"] or 0),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


@router.get(
    "/norm-catalog/",
    summary="Browse and search the 60 canonical УСН/ТНС/СЕК norm books and 68,441 norms with recipes",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def browse_norm_catalog_api(
    session: SessionDep,
    book_id: int | None = None,
    query: str | None = None,
    prefix: str | None = None,
    limit: int = 60,
    offset: int = 0,
) -> dict[str, Any]:
    """Return norm books list and matching norm tasks with their labor/machinery/material recipes."""
    from sqlalchemy import text as _sql

    books = [
        dict(r)
        for r in (
            await session.execute(
                _sql(
                    "SELECT b.book_id, b.name, count(t.jifwr) AS norm_count "
                    "FROM oe_norm_book b LEFT JOIN oe_norm_task t ON t.book_id = b.book_id "
                    "GROUP BY b.book_id, b.name ORDER BY b.book_id"
                )
            )
        ).mappings().all()
    ]

    _cyr_u = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯ"
    _cyr_l = "абвгдежзийклмнопрстуфхцчшщъьюя"
    where_parts = ["1=1"]
    params: dict[str, Any] = {"lim": min(max(limit, 1), 200), "off": max(offset, 0)}
    if book_id is not None:
        where_parts.append("t.book_id = :bid")
        params["bid"] = int(book_id)
    if prefix:
        where_parts.append("t.jifwr LIKE :pref")
        params["pref"] = f"{prefix.strip()}%"
    if query and query.strip():
        where_parts.append(f"(translate(lower(t.name), '{_cyr_u}', '{_cyr_l}') LIKE :q OR lower(t.jifwr) LIKE :q)")
        params["q"] = f"%{query.strip().lower()}%"

    where_sql = " AND ".join(where_parts)
    total = int(
        (await session.execute(_sql(f"SELECT count(*) FROM oe_norm_task t WHERE {where_sql}"), params)).scalar() or 0
    )
    rows = (
        await session.execute(
            _sql(
                f"SELECT t.jifwr, t.name, t.unit, t.book_id, b.name AS book_name, t.origin "
                f"FROM oe_norm_task t LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                f"WHERE {where_sql} ORDER BY t.jifwr LIMIT :lim OFFSET :off"
            ),
            params,
        )
    ).mappings().all()

    jifwrs = [str(r["jifwr"]) for r in rows]
    recipes_by_j: dict[str, list[dict[str, Any]]] = {}
    if jifwrs:
        rec_rows = (
            await session.execute(
                _sql(
                    "SELECT rr.jifwr, rr.kod, rr.group_id, rr.qty, rr.koef, r.name AS res_name, r.unit AS res_unit "
                    "FROM oe_norm_resrec rr LEFT JOIN oe_norm_res r ON r.kod = rr.kod "
                    "WHERE rr.jifwr = ANY(:js) ORDER BY rr.jifwr, rr.ordinal"
                ),
                {"js": jifwrs},
            )
        ).mappings().all()
        for rr in rec_rows:
            recipes_by_j.setdefault(str(rr["jifwr"]), []).append({
                "kod": rr["kod"],
                "group_id": int(rr["group_id"] or 0),
                "kind": "labor" if int(rr["group_id"] or 0) == 0 else ("machinery" if int(rr["group_id"] or 0) == 2 else "material"),
                "qty": float(rr["qty"] or 0),
                "koef": float(rr["koef"] or 1),
                "name": rr["res_name"] or rr["kod"],
                "unit": rr["res_unit"] or "",
            })

    items = []
    for r in rows:
        j = str(r["jifwr"])
        recs = recipes_by_j.get(j, [])
        l_hours = round(sum(x["qty"] * x["koef"] for x in recs if x["group_id"] == 0), 4)
        m_shifts = round(sum(x["qty"] * x["koef"] for x in recs if x["group_id"] == 2), 4)
        items.append({
            **dict(r),
            "labor_hours": l_hours,
            "machinery_shifts": m_shifts,
            "resources": recs,
        })

    return {"books": books, "total": total, "items": items}


@router.post(
    "/norm-catalog/tasks/",
    summary="Create or upsert a norm in oe_norm_task and its recipe in oe_norm_resrec",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def create_or_update_norm_catalog_task(
    data: dict[str, Any],
    session: SessionDep,
) -> dict[str, Any]:
    """Add or update a norm in oe_norm_task + oe_norm_resrec and trigger zero-restart hot reload."""
    from sqlalchemy import text as _sql
    from app.modules.norm_expansion.gaudi_analysis import hot_reload_norm_caches

    # Global norm-catalog write: admin-only (norms.admin) and armed under the v68 gate
    # (BUGHUNT F16/F18, 2026-11-23); the route commits below, which ends the arm.
    from app.modules.costs.corpus_gate import arm_corpus_write

    await arm_corpus_write(session)

    jifwr = str((data or {}).get("jifwr") or "").strip()
    name = str((data or {}).get("name") or "").strip()
    unit = str((data or {}).get("unit") or "бр.").strip()
    book_id = int((data or {}).get("book_id") or 1)
    labor_hours = float((data or {}).get("labor_hours") or 0.25)
    machinery_shifts = float((data or {}).get("machinery_shifts") or 0.0)
    if not jifwr or not name:
        raise HTTPException(status_code=400, detail="jifwr and name are required")

    import uuid as _uuid

    existed = bool(
        (await session.execute(_sql("SELECT 1 FROM oe_norm_task WHERE jifwr = :j"), {"j": jifwr})).scalar()
    )
    stored = (
        await session.execute(
            _sql(
                "SELECT rr.group_id, sum(rr.qty * rr.koef) AS s "
                "FROM oe_norm_resrec rr WHERE rr.jifwr = :j GROUP BY rr.group_id"
            ),
            {"j": jifwr},
        )
    ).mappings().all()
    stored_sums = {int(r["group_id"]): float(r["s"] or 0) for r in stored}
    stored_labor = stored_sums.get(0, 0.0)
    stored_mach = stored_sums.get(2, 0.0)

    await session.execute(
        _sql(
            "INSERT INTO oe_norm_task (id, jifwr, book_id, name, unit, origin) "
            "VALUES (:id, :j, :b, :n, :u, 'custom') "
            "ON CONFLICT (jifwr) DO UPDATE SET name = EXCLUDED.name, unit = EXCLUDED.unit, book_id = EXCLUDED.book_id"
        ),
        {"id": str(_uuid.uuid4()), "j": jifwr, "b": book_id, "n": name, "u": unit},
    )
    # Recipe gate: the form round-trips the labor/machinery sums computed
    # from the stored recipe, so an unchanged payload must NOT touch
    # oe_norm_resrec - the old unconditional DELETE+INSERT destroyed a real
    # multi-resource SEK recipe on every metadata edit. Rewrite happens
    # only when the compact recipe inputs actually differ (or the task is
    # new and carries values), i.e. when the caller changed the recipe.
    recipe_changed = (not existed) or (
        abs(labor_hours - stored_labor) > 1e-6
        or abs(machinery_shifts - stored_mach) > 1e-6
    )
    if recipe_changed:
        await session.execute(_sql("DELETE FROM oe_norm_resrec WHERE jifwr = :j"), {"j": jifwr})
    if recipe_changed and labor_hours > 0:
        l_kod = (await session.execute(_sql("SELECT kod FROM oe_norm_res WHERE group_id = 0 LIMIT 1"))).scalar() or "10001"
        await session.execute(
            _sql(
                "INSERT INTO oe_norm_resrec (id, jifwr, ordinal, group_id, kod, qty, koef) "
                "VALUES (:id, :j, 1, 0, :k, :q, 1.0)"
            ),
            {"id": str(_uuid.uuid4()), "j": jifwr, "k": str(l_kod), "q": labor_hours},
        )
    if recipe_changed and machinery_shifts > 0:
        m_kod = (await session.execute(_sql("SELECT kod FROM oe_norm_res WHERE group_id = 2 LIMIT 1"))).scalar() or "30001"
        await session.execute(
            _sql(
                "INSERT INTO oe_norm_resrec (id, jifwr, ordinal, group_id, kod, qty, koef) "
                "VALUES (:id, :j, 2, 2, :k, :q, 1.0)"
            ),
            {"id": str(_uuid.uuid4()), "j": jifwr, "k": str(m_kod), "q": machinery_shifts},
        )
    await session.commit()
    hot_reload_norm_caches()
    return {"saved": True, "jifwr": jifwr, "name": name, "unit": unit, "book_id": book_id}


@router.delete(
    "/norm-catalog/tasks/{jifwr}/",
    summary="Delete a norm from oe_norm_task and oe_norm_resrec",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def delete_norm_catalog_task(
    jifwr: str,
    session: SessionDep,
) -> dict[str, Any]:
    from sqlalchemy import text as _sql
    from app.modules.norm_expansion.gaudi_analysis import hot_reload_norm_caches

    # Global norm-catalog write: admin-only (norms.admin) and armed under the v68 gate
    # (BUGHUNT F16/F18, 2026-11-23); the route commits below, which ends the arm.
    from app.modules.costs.corpus_gate import arm_corpus_write

    await arm_corpus_write(session)

    j = jifwr.strip()
    await session.execute(_sql("DELETE FROM oe_norm_resrec WHERE jifwr = :j"), {"j": j})
    res = await session.execute(_sql("DELETE FROM oe_norm_task WHERE jifwr = :j"), {"j": j})
    await session.commit()
    hot_reload_norm_caches()
    return {"deleted": (res.rowcount or 0) > 0, "jifwr": j}


@router.post(
    "/norm-catalog/books/{book_id}/adjust/",
    summary="Apply global percentage adjustment to Labor (group_id=0) and/or Mechanization (group_id=2) across an entire norm book",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def adjust_norm_book_labor_and_machinery(
    book_id: int,
    data: dict[str, Any],
    session: SessionDep,
) -> dict[str, Any]:
    """Scale labor (group_id=0) and/or machinery (group_id=2) norm quantities across all norms in book_id (or all books if book_id == 0)."""
    from sqlalchemy import text as _sql
    from app.modules.norm_expansion.gaudi_analysis import hot_reload_norm_caches

    # Global norm-catalog write: admin-only (norms.admin) and armed under the v68 gate
    # (BUGHUNT F16/F18, 2026-11-23); the route commits below, which ends the arm.
    from app.modules.costs.corpus_gate import arm_corpus_write

    await arm_corpus_write(session)

    labor_pct = float((data or {}).get("labor_delta_pct") or 0.0)
    mach_pct = float((data or {}).get("machinery_delta_pct") or 0.0)
    book_filter = "AND rr.jifwr IN (SELECT jifwr FROM oe_norm_task WHERE book_id = :bid)" if int(book_id) > 0 else ""
    params: dict[str, Any] = {"bid": int(book_id)}

    labor_updated = 0
    mach_updated = 0
    if abs(labor_pct) > 1e-6:
        mult_l = max(0.05, 1.0 + (labor_pct / 100.0))
        r_l = await session.execute(
            _sql(f"UPDATE oe_norm_resrec rr SET qty = ROUND((qty * :m)::numeric, 5) WHERE rr.group_id = 0 {book_filter}"),
            {**params, "m": mult_l},
        )
        labor_updated = int(r_l.rowcount or 0)
    if abs(mach_pct) > 1e-6:
        mult_m = max(0.05, 1.0 + (mach_pct / 100.0))
        r_m = await session.execute(
            _sql(f"UPDATE oe_norm_resrec rr SET qty = ROUND((qty * :m)::numeric, 5) WHERE rr.group_id = 2 {book_filter}"),
            {**params, "m": mult_m},
        )
        mach_updated = int(r_m.rowcount or 0)
    await session.commit()
    hot_reload_norm_caches()
    return {
        "adjusted": True,
        "book_id": int(book_id),
        "labor_delta_pct": labor_pct,
        "machinery_delta_pct": mach_pct,
        "labor_rows_updated": labor_updated,
        "machinery_rows_updated": mach_updated,
    }


@router.post(
    "/admin-inbox-submit/",
    summary="Submit custom module request or feedback directly to the Admin/Server Inbox",
    response_model=None,
)
async def submit_to_admin_inbox(
    data: dict[str, Any],
    session: SessionDep,
    _caller: CurrentUserId,  # signed-in users only: it wrote rows for anyone on the network
) -> dict[str, Any]:
    """Store custom-module requests and feedback forms directly in the Server/Admin Inbox (xel@tenderops.io)."""
    import uuid as _uuid
    from sqlalchemy import text as _sql

    kind = str((data or {}).get("kind") or "feedback").strip()
    title = str((data or {}).get("title") or "Съобщение до Администратора").strip()[:200]
    message = str((data or {}).get("message") or "").strip()[:4000]
    sender = str((data or {}).get("sender") or "operator").strip()[:120]

    admin_id = (
        await session.execute(
            _sql("SELECT id FROM oe_users_user WHERE email = 'xel@tenderops.io' OR role = 'admin' ORDER BY (email = 'xel@tenderops.io') DESC LIMIT 1")
        )
    ).scalar()
    notif_id = str(_uuid.uuid4())
    if admin_id:
        from app.modules.notifications.models import Notification

        notif = Notification(
            id=_uuid.UUID(notif_id),
            user_id=_uuid.UUID(str(admin_id)),
            notification_type=f"inbox.{kind}",
            title_key=title,
            body_key=f"[{sender}] {message}"[:250] if message else f"[{sender}] {title}"[:250],
            action_url="/inbox",
            is_read=False,
        )
        session.add(notif)
    await session.commit()
    return {"submitted": True, "notification_id": notif_id, "admin_id": str(admin_id or "")}


@router.post(
    "/open-export-folder/",
    summary="Open the generated export folder in Windows Explorer",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def open_boq_export_folder(
    request: Request,
    data: dict[str, Any],
) -> dict[str, Any]:
    """Open the given export directory on the local Windows desktop when the operator clicks 'Отвори папката'."""
    import os as _os
    from pathlib import Path as _Path

    from app.core.loopback import LOOPBACK_HOSTS, is_loopback_request, running_under_pytest
    from app.modules.boq.tender_package import _checkout_root

    # Allow the local Windows desktop stack even when APP_ENV=production
    # (ops/erp.env runs :7200 in production mode), while rejecting remote peers,
    # reverse-proxied/tunnelled requests (Caddy/cloudflared), and non-loopback Hosts.
    if not is_loopback_request(request):
        raise HTTPException(status_code=403, detail="Opening local folders is restricted to local desktop sessions")
    hdrs = request.headers
    if "cf-connecting-ip" in hdrs or "forwarded" in hdrs:
        raise HTTPException(status_code=403, detail="Opening local folders is restricted to local desktop sessions")
    for fwd_hdr in ("x-forwarded-for", "x-real-ip"):
        raw_fwd = hdrs.get(fwd_hdr)
        if raw_fwd:
            hops = [h.strip() for h in raw_fwd.split(",") if h.strip()]
            if not hops or any(h not in LOOPBACK_HOSTS for h in hops):
                raise HTTPException(status_code=403, detail="Opening local folders is restricted to local desktop sessions")
    raw_host = (hdrs.get("host") or "").strip().lower()
    if raw_host.startswith("["):
        host_only = raw_host.split("]", 1)[0] + "]"
    else:
        host_only = raw_host.rsplit(":", 1)[0] if ":" in raw_host else raw_host
    allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]"}
    if running_under_pytest():
        allowed_hosts.add("testserver")
    if host_only not in allowed_hosts:
        raise HTTPException(status_code=403, detail="Opening local folders is restricted to local desktop sessions")
    if not hasattr(_os, "startfile"):
        raise HTTPException(status_code=400, detail="Opening local folders is only supported on Windows desktop")

    folder = str((data or {}).get("folder_path") or "").strip()
    if not folder or "\x00" in folder:
        raise HTTPException(status_code=400, detail="folder_path is required")
    # Reject UNC/network-share, NT-device (\??\), and URI paths BEFORE .resolve()
    # or os.startfile() to avoid outbound SMB/NTLMv2 leaks on Windows.
    if folder.startswith(("\\\\", "//", "\\??\\", "/??/")) or "://" in folder:
        raise HTTPException(status_code=403, detail="folder_path is outside the exports root")
    exports_root = (_checkout_root() / "erp-data" / "exports").resolve()
    try:
        raw_p = _Path(folder)
        if raw_p.drive.startswith(("\\\\", "//")) or not raw_p.is_absolute():
            raise ValueError("must be an absolute local path")
        if raw_p.drive.lower() != exports_root.drive.lower():
            raise ValueError("foreign drive")
        p = raw_p.resolve()
        if p == exports_root:
            raise ValueError("must be a subdirectory of exports root")
        p.relative_to(exports_root)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=403, detail="folder_path is outside the exports root")
    if not p.exists() or not p.is_dir():
        raise HTTPException(status_code=404, detail="Folder not found")
    try:
        _os.startfile(str(p))  # type: ignore[attr-defined]
        return {"opened": True, "folder_path": str(p)}
    except Exception:
        _log.exception("open_boq_export_folder failed")
        return {"opened": False, "folder_path": str(p), "error": "Failed to open export folder"}


@router.post(
    "/positions/{position_id}/norm-draft/",
    summary="Synthesize a draft norm for a line the library can't answer",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def create_position_norm_draft(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Compose a draft norm from the closest real evidence and park it
    on ``metadata.norm_draft`` for operator review.

    The draft is assembled by :func:`synthesis.synthesize_norm`:
    observed precedent recipe first, the nearest norm's recipe as
    adapted structure second, the СЕК норма-време ranges bounding the
    labor rows third. It is a suggestion with provenance - nothing
    enters ``oe_norm_task`` until ``POST .../norm-draft/confirm`` mints
    the (possibly operator-edited) draft as ``origin='synthesized'``.
    """
    from app.modules.norm_expansion import synthesis

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    from app.modules.boq.service import SECTION_UNITS as _SECTION_UNITS

    section_context: str | None = None
    ancestor_id = existing.parent_id
    for _ in range(6):
        if ancestor_id is None:
            break
        ancestor = await service.position_repo.get_by_id(ancestor_id)
        if ancestor is None:
            break
        if (ancestor.unit or "").strip().lower() in _SECTION_UNITS:
            if section_context is None:
                section_context = ancestor.description
        ancestor_id = ancestor.parent_id

    draft = await synthesis.synthesize_norm(
        session, existing.description or "", existing.unit,
        context=section_context,
    )
    md = dict(existing.metadata_ or {})
    draft["status"] = "draft"
    draft["position_description"] = existing.description
    md["norm_draft"] = draft
    await service.position_repo.update_fields(position_id, metadata_=md)
    return draft


@router.patch(
    "/positions/{position_id}/norm-draft/",
    summary="Operator-editable stored norm draft",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def edit_position_norm_draft(
    position_id: uuid.UUID,
    data: NormDraftEditRequest,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Apply the operator's edits onto the stored draft.

    Edited rows keep their provenance stamps (``basis``/``basis_ref``)
    when the client sends them back; rows the client omits from
    ``resources`` are dropped - the request's resource list IS the
    recipe after save. Operator-authored rows get ``basis='operator'``
    so the audit trail never confuses them with observed evidence.
    """
    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    md = dict(existing.metadata_ or {})
    draft = md.get("norm_draft")
    if not isinstance(draft, dict) or draft.get("status") == "confirmed":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no editable norm draft on this position",
        )
    draft = dict(draft)
    if data.name is not None:
        draft["name"] = data.name.strip().upper()
        draft["name_edited"] = True
    if data.unit is not None:
        draft["unit"] = data.unit.strip()
    if data.resources is not None:
        old_by_key = {
            (r.get("name"), r.get("unit"), r.get("group_id")): r
            for r in draft.get("resources") or []
        }
        rows: list[dict[str, Any]] = []
        for rr in data.resources:
            prev = old_by_key.get((rr.name, rr.unit, rr.group_id)) or {}
            rows.append(
                {
                    "name": rr.name,
                    "unit": rr.unit,
                    "qty": rr.qty,
                    "koef": rr.koef,
                    "group_id": rr.group_id,
                    "group_name": {0: "Труд", 1: "Материали",
                                   2: "Механизация"}[rr.group_id],
                    "kod": rr.kod or prev.get("kod"),
                    "basis": prev.get("basis") or "operator",
                    "basis_ref": prev.get("basis_ref"),
                }
            )
        draft["resources"] = rows
        draft["recipe_edited"] = True
    draft["edited_at"] = datetime.now(UTC).isoformat()
    md["norm_draft"] = draft
    await service.position_repo.update_fields(position_id, metadata_=md)
    return draft


@router.post(
    "/positions/{position_id}/norm-draft/confirm",
    summary="Mint the reviewed draft as origin='synthesized' and apply it",
    dependencies=[Depends(RequirePermission("norms.admin")), Depends(RequirePlatformAdmin())],
    response_model=None,
)
async def confirm_position_norm_draft(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Operator confirms the stored draft: it becomes a real norm.

    Mints via ``norm_admin.create_norm`` under ``origin='synthesized'``
    (distinct from 'library' and plain 'operator' rows), stamps the
    minted шифър onto the position as ``metadata.norm_jifwr`` - the
    same field the norm-analysis apply writes - and marks the draft
    ``confirmed`` with the minted ref. The norm-analysis GET can then
    explode it for себестойност like any library norm.
    """
    from app.modules.norm_expansion import norm_admin, synthesis

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    md = dict(existing.metadata_ or {})
    draft = md.get("norm_draft")
    if not isinstance(draft, dict):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no norm draft on this position",
        )
    if draft.get("status") == "confirmed" and draft.get("jifwr"):
        return {
            "confirmed": True,
            "already": True,
            "jifwr": draft["jifwr"],
        }
    if not draft.get("resources"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "detail": "draft has no recipe - nothing to mint",
                "basis": draft.get("basis"),
            },
        )
    book_id = draft.get("book_id")
    if book_id is None:
        book_id = await synthesis.resolve_book(
            session, draft.get("name") or existing.description or "",
            draft.get("unit") or existing.unit,
        )
    if book_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="no honest book home for the draft norm",
        )
    recipe_args = synthesis.draft_to_recipe_args(draft)
    if not recipe_args:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="draft recipe produced no mintable rows",
        )
    detail = await norm_admin.create_norm(
        session,
        book_id=int(book_id),
        name=draft.get("name") or (existing.description or "").upper(),
        unit=(draft.get("unit") or existing.unit or "бр.").strip() or "бр.",
        resources=recipe_args,
        origin="synthesized",
    )
    jifwr = detail["jifwr"]
    draft["status"] = "confirmed"
    draft["jifwr"] = jifwr
    draft["confirmed_at"] = datetime.now(UTC).isoformat()
    md["norm_draft"] = draft
    md["norm_jifwr"] = jifwr
    await service.position_repo.update_fields(position_id, metadata_=md)
    return {
        "confirmed": True,
        "jifwr": jifwr,
        "name": detail.get("name"),
        "unit": detail.get("unit"),
        "book_id": book_id,
        "resources_minted": len(recipe_args),
        "basis": draft.get("basis"),
    }


@router.post(
    "/boqs/{boq_id}/norm-suggestions/",
    summary="Score the top norm candidate per line into metadata.norm_suggestion",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def backfill_norm_suggestions(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Persist the drawer's lead candidate on every line of the bill.

    One synchronous pass: each leaf position gets the same recall+score the
    norm-analysis drawer runs per line, and the top UNIT-COMPATIBLE
    candidate lands in ``metadata.norm_suggestion`` ({jifwr, name, unit,
    score}) - ``{"jifwr": None}`` when nothing compatible scores. A line
    carrying an applied/confirmed ``norm_jifwr`` is left alone: the
    operator's pick is not a suggestion. Reruns only write when the
    suggestion changed, so the endpoint is idempotent. The XLSX export
    renders the stored value - no matching runs at export time.
    """
    from sqlalchemy import text as _sql

    from app.modules.norm_expansion import gaudi_analysis

    await _verify_boq_owner(session, boq_id, user_id, payload)

    positions = (
        await session.execute(
            _sql(
                "SELECT id, parent_id, description, unit, metadata "
                "FROM oe_boq_position WHERE boq_id = :b ORDER BY sort_order"
            ),
            {"b": str(boq_id)},
        )
    ).mappings().all()
    by_id = {str(p["id"]): p for p in positions}
    catalog = await gaudi_analysis.book_catalog(session)

    suggested = 0
    empty = 0
    skipped_applied = 0
    skipped_section = 0
    norm_sug_memo: dict[tuple[str, str, str, frozenset[int], frozenset[int] | None, int], dict[str, Any]] = {}
    for pos in positions:
        if (pos["unit"] or "").strip().lower() in SECTION_UNITS:
            skipped_section += 1
            continue
        md = dict(pos["metadata"] or {})
        if md.get("norm_jifwr"):
            skipped_applied += 1
            continue
        # Same section context + book anchoring as the drawer GET: the
        # nearest ancestor header is the matcher's context, all headers
        # anchor the norm books the family lives in, and an operator's
        # stored book pick outranks the section-derived anchors.
        headers: list[str] = []
        section_context: str | None = None
        ancestor_id = pos["parent_id"]
        for _ in range(6):
            if ancestor_id is None:
                break
            ancestor = by_id.get(str(ancestor_id))
            if ancestor is None:
                break
            if (ancestor["unit"] or "").strip().lower() in SECTION_UNITS:
                if section_context is None:
                    section_context = ancestor["description"]
                if ancestor["description"]:
                    headers.append(ancestor["description"])
            ancestor_id = ancestor["parent_id"]

        stored_books = md.get("norm_books")
        override_ids = (
            frozenset(int(b) for b in stored_books if str(b).isdigit())
            if stored_books
            else None
        ) or None
        if override_ids is not None:
            anchored_ids = override_ids
            books_only = override_ids
            limit = 40
        else:
            anchored_ids = frozenset(
                b["book_id"]
                for b in gaudi_analysis.anchor_books(headers, catalog)
                if b["book_id"] is not None
            )
            books_only = None
            limit = 12

        memo_key = (
            (pos["description"] or "").strip(),
            (pos["unit"] or "").strip(),
            (section_context or "").strip(),
            anchored_ids,
            books_only,
            limit,
        )
        suggestion = norm_sug_memo.get(memo_key)
        if suggestion is None:
            candidates = await gaudi_analysis.norm_candidates(
                session, pos["description"] or "", pos["unit"],
                context=section_context, books=anchored_ids,
                books_only=books_only, limit=limit,
            )
            top = next((c for c in candidates if c["unit_compatible"]), None)
            suggestion = (
                {
                    "jifwr": top["jifwr"],
                    "name": top["name"],
                    "unit": top["unit"],
                    "score": str(top["score"]),
                }
                if top is not None
                else {"jifwr": None}
            )
            norm_sug_memo[memo_key] = suggestion
        if suggestion.get("jifwr") is not None:
            suggested += 1
        else:
            empty += 1
        if md.get("norm_suggestion") != suggestion:
            md["norm_suggestion"] = suggestion
            await service.position_repo.update_fields(
                pos["id"], metadata_=md
            )

    return {
        "boq_id": str(boq_id),
        "positions_scored": suggested + empty,
        "suggested": suggested,
        "no_candidate": empty,
        "skipped_applied": skipped_applied,
        "skipped_section": skipped_section,
    }


_PRICE_VERIFY = (os.environ.get("ERP_PRICE_VERIFY", "1").strip().lower() not in ("0", "false", "off", "no"))


async def _price_suggestions_pass(session: Any, boq_id: uuid.UUID, service: "BOQService") -> dict[str, Any]:
    """The shared price-suggestion pass, serialized per BOQ across processes.

    See ``_price_suggestions_pass_unlocked`` for the contract. Bulk position
    writers running in different row orders deadlock on row locks
    (DeadlockDetectedError observed against a concurrent match run), so
    every bulk write lane takes the per-BOQ advisory lock first.
    """
    from app.core.db_locks import BoqWriteLock
    from app.modules.boq import bulk_lock

    async with bulk_lock.hold(boq_id, "price_suggestions"):
        lock = BoqWriteLock(session, boq_id)
        await lock.acquire()
        try:
            return await _price_suggestions_pass_unlocked(session, boq_id, service)
        finally:
            await lock.release()


async def _price_suggestions_pass_unlocked(session: Any, boq_id: uuid.UUID, service: "BOQService") -> dict[str, Any]:
    """The shared price-suggestion pass - see ``backfill_price_suggestions``."""
    from sqlalchemy import text as _sql

    from app.modules.costs.matcher import match_cwicr_items
    from app.modules.norm_expansion import gaudi_analysis

    positions = (
        await session.execute(
            _sql(
                "SELECT id, parent_id, description, unit, unit_rate, quantity, metadata "
                "FROM oe_boq_position WHERE boq_id = :b ORDER BY sort_order"
            ),
            {"b": str(boq_id)},
        )
    ).mappings().all()
    by_id = {str(p["id"]): p for p in positions}
    # The bill's currency is the median's currency - canonized BGN evidence
    # converts through the fixed 1.95583 peg, everything else stays out.
    boq_currency = (
        await session.execute(
            _sql(
                "SELECT p.currency FROM oe_boq_boq b "
                "JOIN oe_projects_project p ON p.id = b.project_id WHERE b.id = :b"
            ),
            {"b": str(boq_id)},
        )
    ).scalar() or "EUR"

    def _num(v: Any) -> float:
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    suggested = 0
    no_evidence = 0
    skipped_priced = 0
    skipped_section = 0
    verdicts: dict[str, int] = {}
    suspects: list[str] = []
    suggestion_cache: dict[tuple[str, str], dict[str, Any]] = {}
    for pos in positions:
        unit = (pos["unit"] or "").strip()
        if unit.lower() in SECTION_UNITS:
            skipped_section += 1
            continue
        if _num(pos["unit_rate"]) > 0:
            skipped_priced += 1
            continue
        md = dict(pos["metadata"] or {})
        # Section context matches the norm-suggestion pass: nearest ancestor
        # header is the matcher's context.
        section_context: str | None = None
        ancestor_id = pos["parent_id"]
        for _ in range(6):
            if ancestor_id is None:
                break
            ancestor = by_id.get(str(ancestor_id))
            if ancestor is None:
                break
            if (ancestor["unit"] or "").strip().lower() in SECTION_UNITS:
                if section_context is None:
                    section_context = ancestor["description"]
            ancestor_id = ancestor["parent_id"]

        description = pos["description"] or ""
        cache_key = (description.strip(), unit.lower())
        if cache_key in suggestion_cache:
            suggestion = dict(suggestion_cache[cache_key])
        else:
            corpus = await match_cwicr_items(
                session, description, unit=unit or None, top_k=10,
            )
            precedents = await gaudi_analysis.precedent_suggestions(
                session, description, unit or None,
                context=section_context, limit=10,
            )
            from app.modules.costs.matcher import canonized_median, verify_pool

            # Unit-compat gate (same as run_boq_match stage-2): a candidate
            # whose rate cannot convert into the line's unit is not a
            # candidate - storing it would render a EUR/м3 price next to an
            # м line as if it were applyable.
            corpus_kept = [
                m for m in corpus
                if not unit or m.rate_line_unit is not None
            ]
            suggestion = {
                "corpus": [
                    {
                        "cost_item_id": m.cost_item_id,
                        "code": m.code,
                        "description": (m.description or "")[:200],
                        "unit": m.unit,
                        "rate": str(m.unit_rate),
                        "currency": m.currency,
                        "score": str(m.score),
                        "spec_verdict": m.spec_verdict or "",
                        "canonized": m.canonized,
                        # Set-identity twin flag - the doctrine votes twins
                        # first; persisting it is what lets the batch readers
                        # (get_price_suggestions / propose_pricing_for_lines)
                        # tell a lone-twin pool from a lone canonized voter
                        # without re-running the matcher.
                        "id_twin": bool(getattr(m, "id_twin", False)),
                        "rate_line_unit": m.rate_line_unit,
                        "price_as_of": m.price_as_of,
                    }
                    for m in corpus_kept
                ],
                # Pricing doctrine §3a: the line's price is the median of
                # CANONIZED candidates only (fresh window preferred). Individual
                # candidate rates are evidence, never the applied number.
                "median": canonized_median(corpus, currency=str(boq_currency or "EUR")),
                # Deterministic pool audit — a suspect pool can never be
                # presented as clean (ERP_PRICE_VERIFY=0 disables the stamp).
                "verification": verify_pool(description, corpus_kept) if _PRICE_VERIFY else None,
                # Same gate as the corpus arm: an analysis whose total was
                # never extracted (thousands carry total=None) or whose unit
                # cannot convert into the line's unit is not price evidence -
                # storing it renders a 0.00/foreign-unit card a click away
                # from writing that number onto the line. rate_line_unit is
                # observed_rate x unit_factor, mirroring the corpus contract.
                "precedents": [
                    {
                        "id": p["id"],
                        "name": (p["name"] or "")[:200],
                        "unit": p["unit"],
                        "observed_rate": p["observed_rate"],
                        "rate_line_unit": round(
                            _safe_float(p["observed_rate"])
                            * _safe_float(p.get("unit_factor") or 1),
                            4,
                        ),
                        "unit_factor": p.get("unit_factor"),
                        "unit_compatible": p["unit_compatible"],
                        "score": str(p["score"]),
                        "source_doc": p["source_doc"],
                        "source_label": extract_tender_id(
                            p.get("tender_id"), p["source_doc"], p.get("source_obj")
                        ),
                        "date": p.get("date"),
                    }
                    for p in precedents
                    if _safe_float(p.get("observed_rate")) > 0
                    and p["unit_compatible"]
                ],
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            suggestion_cache[cache_key] = suggestion
        if suggestion["corpus"] or suggestion["precedents"]:
            suggested += 1
        else:
            no_evidence += 1
        # Rerun-stable: compare without the timestamp so an identical
        # evidence set does not rewrite the row.
        prev = dict(md.get("price_suggestion") or {})
        prev.pop("at", None)
        cur = dict(suggestion)
        cur.pop("at", None)
        if prev != cur:
            md["price_suggestion"] = suggestion
            await service.position_repo.update_fields(
                pos["id"], metadata_=md
            )
        ver = suggestion.get("verification")
        if ver:
            verdicts[ver["verdict"]] = verdicts.get(ver["verdict"], 0) + 1
            if ver["verdict"] == "suspect":
                suspects.append(pos.get("ordinal") or "")

    return {
        "boq_id": str(boq_id),
        "positions_scored": suggested + no_evidence,
        "suggested": suggested,
        "no_evidence": no_evidence,
        "skipped_priced": skipped_priced,
        "skipped_section": skipped_section,
        "verification_verdicts": verdicts,
        "suspect_positions": suspects,
    }


@router.post(
    "/boqs/{boq_id}/price-suggestions/",
    summary="Score the 10 closest corpus+precedent price candidates per unpriced line",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def backfill_price_suggestions(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Persist advisory price candidates on every unpriced line of the bill.

    The price twin of ``norm-suggestions``: each unpriced leaf position gets
    the two evidence arms the operator would otherwise pull by hand - the
    active Bulgarian corpus (``match_cwicr_items``) and the won-tender
    анализи (``precedent_suggestions``) - and the top candidates land in
    ``metadata.price_suggestion`` as ``{"corpus": [...], "precedents": [...],
    "at": ...}``. Advisory only: nothing writes a rate - the operator
    applies through the normal position update path. A priced line is left
    alone (its rate is a decision, not a gap), and reruns only write when
    the suggestion changed.
    """
    await _verify_boq_owner(session, boq_id, user_id, payload)
    return await _price_suggestions_pass(session, boq_id, service)


# ── Показатели: the bill-level СЕК project parameters ─────────────────
#
# The five numbers every awarded анализ declares (flat часова ставка,
# ТСР%, ДРТ%, ДРМ%, печалба%) live on ``oe_boq_boq.metadata.sec_params``.
# They reach every position's norm-analysis GET (flat labor rate +
# derived СЕК sheet) without a schema migration - the JSON column was
# made for bill-level settings like this.


@router.get(
    "/boqs/{boq_id}/norm-params/",
    summary="Read the bill's Показатели (СЕК project parameters)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def get_norm_params(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    """The bill's Показатели, or an empty map when never set."""
    from app.modules.norm_expansion import gaudi_analysis
    from sqlalchemy import text as _sql

    await _verify_boq_owner(session, boq_id, user_id, payload)
    meta = (
        await session.execute(
            _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"), {"b": str(boq_id)}
        )
    ).scalar() or {}
    declared = gaudi_analysis.read_sec_params(meta) or {}
    return {
        "params": declared,
        "set": bool(declared),
        "effective": {**gaudi_analysis.SEC_PARAM_DEFAULTS, **declared},
        "defaults": dict(gaudi_analysis.SEC_PARAM_DEFAULTS),
    }


@router.put(
    "/boqs/{boq_id}/norm-params/",
    summary="Write the bill's Показатели (СЕК project parameters)",
    dependencies=[Depends(RequirePermission("boq.update"))],
    response_model=None,
)
async def put_norm_params(
    boq_id: uuid.UUID,
    data: NormParamsUpdate,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict[str, Any]:
    """Store the bill's Показатели in ``metadata.sec_params``.

    Only keys the request carries are stored - an empty body clears the
    block entirely rather than zeroing it, so "no Показатели" and
    "Показатели at 0%" never mean the same thing. Stored values are
    strings; Decimal parsing happens at sheet time where the audit can
    name the bad value.
    """
    from app.modules.norm_expansion import gaudi_analysis
    from sqlalchemy import text as _sql

    await _verify_boq_owner(session, boq_id, user_id, payload)
    meta = dict(
        (
            await session.execute(
                _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"), {"b": str(boq_id)}
            )
        ).scalar()
        or {}
    )
    params = {
        k: str(getattr(data, k)).strip()
        for k in gaudi_analysis.SEC_PARAM_KEYS
        if getattr(data, k) not in (None, "")
    }
    if params:
        meta["sec_params"] = params
    else:
        meta.pop("sec_params", None)
    await service.boq_repo.update_fields(boq_id, metadata_=meta)
    return {"params": params, "set": bool(params)}


@router.get(
    "/boqs/{boq_id}/norm-analysis/export.xlsx",
    summary="Export applied УСН analyses as a СЕК анализ workbook",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def export_norm_analyses(
    boq_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> StreamingResponse:
    """One анализ block per applied position, in the awarded-bid layout.

    Rows: the resource lines grouped I.ТРУД / II.МАТЕРИАЛИ /
    III.МЕХАНИЗАЦИЯ, then ТСР / ДРТ / ДРМ / СЕБЕСТОЙНОСТ / ПЕЧАЛБА /
    ЕДИНИЧНА ЦЕНА per the bill's Показатели (unset reads as 0% - the
    workbook states what the project declared). ``Основание`` per block
    cites the allocated шифър (or the authority's own code when the КСС
    carried one). Positions with no applied analysis are skipped - an
    анализ for un-derived lines would be fabrication, not a blank row.
    """
    from app.modules.norm_expansion import gaudi_analysis
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from sqlalchemy import text as _sql

    await _verify_boq_owner(session, boq_id, user_id, payload)
    meta = (
        await session.execute(
            _sql("SELECT metadata FROM oe_boq_boq WHERE id = :b"), {"b": str(boq_id)}
        )
    ).scalar() or {}
    sec_params = gaudi_analysis.read_sec_params(meta)

    rows = (
        await session.execute(
            _sql(
                """
                SELECT ordinal, description, unit, quantity, metadata
                FROM oe_boq_position
                WHERE boq_id = :b AND metadata->'norm_analysis' IS NOT NULL
                ORDER BY sort_order
                """
            ),
            {"b": str(boq_id)},
        )
    ).mappings().all()

    wb = Workbook()
    ws = wb.active
    ws.title = "Анализи"
    bold = Font(bold=True)
    head = Font(bold=True, size=12)
    r = 1

    def _put(row: int, values: list[Any], font: Font | None = None) -> int:
        for i, v in enumerate(values, start=1):
            c = ws.cell(row=row, column=i, value=v)
            if font is not None:
                c.font = font
        return row + 1

    written = 0
    for pos in rows:
        md = pos["metadata"] or {}
        na = md.get("norm_analysis") or {}
        resources = md.get("resources") or []
        if not resources:
            continue
        written += 1
        jifwrs = na.get("jifwrs") or [na.get("jifwr")]
        osnovanie = ", ".join(
            "УСН " + j for j in dict.fromkeys(x for x in jifwrs if x)
        ) or "-"
        if na.get("authority_jifwr"):
            osnovanie += f" (КСС шифър {na['authority_jifwr']})"
        r = _put(
            r,
            [f"АНАЛИЗ № {written}", f"КСС ред {pos['ordinal']}",
             pos["description"] or "", "", "Основание:", osnovanie],
            head,
        )
        r = _put(r, ["№", "Ресурс", "Мярка", "Колич.", "Ед. цена", "Сума"], bold)

        groups = (
            ("labor", "I. ТРУД"), ("material", "II. МАТЕРИАЛИ"),
            ("machinery", "III. МЕХАНИЗАЦИЯ"), ("other", "IV. ДРУГИ"),
        )
        n = 0
        for kind, label in groups:
            lines = [x for x in resources if x["type"] == kind]
            if not lines:
                continue
            r = _put(r, ["", label, "", "", "", ""], bold)
            for x in lines:
                n += 1
                r = _put(
                    r,
                    [n, x["name"], x["unit"],
                     Decimal(str(x["quantity"])),
                     Decimal(str(x["unit_rate"])),
                     Decimal(str(x["total"]))],
                )

        # The Показатели block - recomputed from the stored resources so
        # the export reflects the CURRENT params, not a snapshot. The
        # source model keeps PD*/PP per row (overriding the object's
        # defaults) - the position's own sec_params win key-by-key; a bill
        # that never declared inherits the won-tender median defaults.
        sec_pos, _sec_declared = gaudi_analysis.sec_params_for_sheet(meta, md)
        sec = gaudi_analysis.sec_breakdown(
            [{"kind": x["type"], "amount": x["total"],
              "quantity": x.get("quantity")} for x in resources],
            sec_pos,
        )
        if sec_pos is not None:
            for lbl, pct, amt in (
                ("Транспортно-складови разходи", sec["tsr_pct"], sec["tsr_amount"]),
                ("Допълнителни разходи за труд", sec["drt_pct"], sec["drt_amount"]),
                ("Допълнителни разходи за механизация", sec["drm_pct"], sec["drm_amount"]),
                ("Допълнителни разходи за услуги", sec["pdu_pct"], sec["pdu_amount"]),
                ("Допълнителни разходи за комплекти", sec["pdc_pct"], sec["pdc_amount"]),
            ):
                if pct != "0":
                    r = _put(r, ["", lbl + f" ({pct}%)", "", "", "", Decimal(amt)])
            r = _put(r, ["", "ДОПЪЛНИТЕЛНИ РАЗХОДИ (Σ)", "", "", "",
                         Decimal(sec["cdop_amount"])])
        r = _put(r, ["", "СЕБЕСТОЙНОСТ", "", "", "", Decimal(sec["self_cost"])], bold)
        if sec_pos is not None:
            r = _put(
                r,
                ["", f"ПЕЧАЛБА ({sec['profit_pct']}%)", "", "", "",
                 Decimal(sec["profit_amount"])],
            )
        r = _put(
            r, ["", "ЕДИНИЧНА ЦЕНА (без ДДС)", "", pos["unit"] or "", "",
                Decimal(sec["unit_rate"])], head,
        )
        r = _put(r, [])

    if written == 0:
        r = _put(r, ["Няма приложени УСН анализи по тази КСС."])

    ws.column_dimensions["A"].width = 12
    ws.column_dimensions["B"].width = 70
    for col in "CDEF":
        ws.column_dimensions[col].width = 14

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": attachment_disposition(
                f"analizi_{boq_id}.xlsx"
            )
        },
    )


def _measurement_stream(sheet: Any, fmt: str, preset: str, item_ref: str) -> StreamingResponse | None:
    """Return a Markdown or CSV download of a measurement sheet, or None for JSON."""
    from app.modules.measurement import render_csv, render_markdown

    safe = str(item_ref or "measurement").replace("/", "-").replace(" ", "_")
    if fmt == "markdown":
        body = render_markdown(sheet, preset=preset)
        return StreamingResponse(
            io.BytesIO(body.encode("utf-8")),
            media_type="text/markdown",
            headers={"Content-Disposition": attachment_disposition(f"measurement_{safe}.md")},
        )
    if fmt == "csv":
        body = render_csv(sheet, preset=preset)
        return StreamingResponse(
            io.BytesIO(body.encode("utf-8")),
            media_type="text/csv",
            headers={"Content-Disposition": attachment_disposition(f"measurement_{safe}.csv")},
        )
    return None


@router.post(
    "/positions/{position_id}/measurement/compute/",
    summary="Compute a measurement sheet for a position (does not save)",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def compute_position_measurement(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    data: dict = Body(...),
    fmt: str = Query(default="json", alias="format"),
    preset: str | None = Query(
        default=None,
        description=(
            "Measurement preset, one of: "
            f"{', '.join(sorted(MEASUREMENT_PRESETS))}. "
            "Omit it to resolve the preset from the project's own country."
        ),
    ),
    service: BOQService = Depends(_get_service),
) -> StreamingResponse | dict[str, Any]:
    """Compute a quantity from formula-based take-off lines without saving.

    Body: ``{"lines": [{"description", "formula", "variables", "factor",
    "sign"}], "unit"?, "strict"?}``. Each line's formula (for example
    ``3.50 * 2.40`` or ``L * B * H``) is evaluated safely and the signed
    partial quantities are totalled, so the number is auditable. The UI can then
    persist the accepted quantity and the lines with a normal position update
    (PATCH the position with ``quantity`` and ``metadata.measurement``).

    ``format=markdown`` or ``format=csv`` streams a readable sheet; otherwise
    JSON. ``preset`` labels the output and fixes the rounding convention the
    quantities are written out with.

    Omitting ``preset`` means "decide from the project" rather than "use the
    international one". A measurement sheet is a document an auditor checks
    against their own market's rules: REB 23.003 (DA11/DA12) in Germany and
    OENORM A 2063 in Austria. Both presets have shipped since the module was
    written and nothing selected either one, so a German quantity surveyor got
    the international sheet unless they knew the preset's own slug. A market
    with no preset of its own still gets the international one, which is what
    every caller used to get.
    """
    from app.modules.measurement import build_sheet, preset_for_country, reconcile
    from app.modules.measurement.formula import MeasurementError

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    try:
        sheet = build_sheet(
            item_ref=str(existing.ordinal or ""),
            description=str(existing.description or ""),
            unit=str(data.get("unit") or existing.unit or ""),
            lines=list(data.get("lines") or []),
            strict=bool(data.get("strict", False)),
        )
    except MeasurementError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"measurement error: {exc}",
        ) from exc

    if preset is None:
        project = await service.project_for_boq(existing.boq_id)
        preset = preset_for_country(getattr(project, "country_code", None))

    streamed = _measurement_stream(sheet, fmt, preset, existing.ordinal or "")
    if streamed is not None:
        return streamed
    result = sheet.to_dict()
    # Show whether the measured total matches the position's current quantity.
    result["reconciliation"] = reconcile(sheet, existing.quantity)
    return result


@router.get(
    "/positions/{position_id}/measurement/",
    summary="Read the saved measurement sheet of a position",
    dependencies=[Depends(RequirePermission("boq.read"))],
    response_model=None,
)
async def get_position_measurement(
    position_id: uuid.UUID,
    user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    fmt: str = Query(default="json", alias="format"),
    preset: str | None = Query(
        default=None,
        description=(
            "Measurement preset, one of: "
            f"{', '.join(sorted(MEASUREMENT_PRESETS))}. "
            "Omit it to resolve the preset from the project's own country."
        ),
    ),
    service: BOQService = Depends(_get_service),
) -> StreamingResponse | dict[str, Any]:
    """Return the measurement sheet stored on a position (``metadata.measurement``).

    Bad stored formulas are kept as per-line errors (quantity 0) rather than
    failing the whole read, so a saved sheet always renders.

    Omitting ``preset`` resolves it from the project's country, exactly as the
    compute endpoint does. The pair has to answer the same way: a sheet
    computed as a REB DA11 take-off and read back as an international one is a
    worse state than either of them applied consistently.
    """
    from app.modules.measurement import build_sheet, preset_for_country, reconcile

    existing = await service.position_repo.get_by_id(position_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=translate("errors.position_not_found", locale=get_locale()),
        )
    await _verify_boq_owner(session, existing.boq_id, user_id, payload)

    meta = existing.metadata_ or {}
    stored = meta.get("measurement") or {}
    lines = list(stored.get("lines") or [])
    if not lines:
        return {
            "item_ref": existing.ordinal or "",
            "description": existing.description or "",
            "unit": existing.unit or "",
            "lines": [],
            "total_quantity": "0.000",
            "line_count": 0,
            "has_errors": False,
            "stored": False,
        }
    sheet = build_sheet(
        item_ref=str(existing.ordinal or ""),
        description=str(existing.description or ""),
        unit=str(stored.get("unit") or existing.unit or ""),
        lines=lines,
        strict=False,
    )
    if preset is None:
        project = await service.project_for_boq(existing.boq_id)
        preset = preset_for_country(getattr(project, "country_code", None))

    streamed = _measurement_stream(sheet, fmt, preset, existing.ordinal or "")
    if streamed is not None:
        return streamed
    result = sheet.to_dict()
    result["stored"] = True
    result["reconciliation"] = reconcile(sheet, existing.quantity)
    return result


# ── Statistics ──────────────────────────────────────────────────────────────


@router.get(
    "/boqs/{boq_id}/statistics/",
    response_model=BOQStatisticsResponse,
    summary="Get BOQ statistics",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_boq_statistics(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> BOQStatisticsResponse:
    """Get aggregated statistics for a BOQ.

    Returns position count, section count, direct cost, grand total, average
    unit rate, completion percentage, unit/source breakdowns, and
    classification coverage.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    # Return the model directly so FastAPI serialises money fields
    # (direct_cost / grand_total / avg_unit_rate) as Decimal-as-strings via
    # the schema's ``when_used="json"`` field serializers (v3 §10). The
    # previous ``result.model_dump()`` emitted a plain dict of Decimals,
    # which the JSON encoder rendered as floats - silently dropping
    # precision on large totals and breaking the money-string contract every
    # other BOQ endpoint honours. Declaring ``response_model`` also restores
    # the rich schema in the OpenAPI document (it was an empty object before).
    return await service.get_statistics(boq_id)


# ── Cost-risk simulation helpers (shared by sensitivity + Monte Carlo) ───────


def _risk_seed(boq_id: uuid.UUID) -> int:
    """Deterministic per-BOQ seed so the risk analysis is reproducible across
    renders - the same BOQ always yields the same simulation."""
    return (boq_id.int % 2_000_000_000) or 1


def _positions_for_risk(items: list[PositionResponse]) -> list[cre.PositionInput]:
    """Map BOQ positions to the engine's plain-float position inputs.

    The line total is the most-likely value; the engine derives optimistic /
    pessimistic bounds from the global band (a position may later carry an
    explicit three-point estimate).
    """
    return [cre.PositionInput(ordinal=p.ordinal, description=p.description or "", base=float(p.total)) for p in items]


# ── Sensitivity Analysis (Tornado Chart) ─────────────────────────────────────


@router.get(
    "/boqs/{boq_id}/sensitivity/",
    response_model=SensitivityResponse,
    summary="Get sensitivity analysis",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_sensitivity(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    variation_pct: float = Query(default=10.0, gt=0.0, le=100.0, description="Cost variation percentage"),
    top_n: int = Query(default=15, ge=1, le=50, description="Number of top positions to return"),
    service: BOQService = Depends(_get_service),
) -> SensitivityResponse:
    """Compute sensitivity analysis (tornado chart data) for a BOQ.

    For each non-section position, calculates the share of the total cost and
    the impact of a ``variation_pct`` increase or decrease.  Returns the top N
    positions sorted by descending impact.

    Args:
        boq_id: Target BOQ identifier.
        variation_pct: Percentage to vary each position's cost (default 10%).
        top_n: Maximum number of positions to return (default 15).

    Returns:
        SensitivityResponse with base_total, variation_pct, and ranked items.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_with_positions(boq_id)

    # Filter to non-section positions (positions that have a unit)
    items = [p for p in boq_data.positions if p.unit and p.unit.strip() != ""]

    # BUG-B-011: PositionResponse.total is now an exact Decimal. This
    # sensitivity model multiplies by a float factor, so work in float
    # locally (the exact value is preserved in storage / JSON response -
    # a ±10% sensitivity band does not need sub-cent exactness).
    base_total_dec = sum((p.total for p in items), Decimal("0"))
    base_total = float(base_total_dec)

    if base_total == 0 or len(items) == 0:
        return SensitivityResponse(
            base_total=Decimal("0"),
            variation_pct=variation_pct,
            method="monte_carlo",
            iterations=0,
            correlation=0.0,
            items=[],
        )

    # Probabilistic tornado: run the shared Monte Carlo engine so the ranking
    # reflects each line's real share of total cost variance (under systemic
    # correlation), and the bars can show its true P10..P90 swing - not a flat
    # poke. The deterministic +/- variation_pct band is retained for the table.
    # ``cre.simulate`` is pure CPU (numpy Monte Carlo) - on a multi-thousand
    # line bill it is tens of seconds of synchronous work that must not run on
    # the request event loop, where it stalled every concurrent request.
    result = await asyncio.to_thread(
        cre.simulate,
        _positions_for_risk(items),
        iterations=2000,
        optimistic_pct=variation_pct,
        pessimistic_pct=variation_pct,
        correlation=cre.DEFAULT_CORRELATION,
        seed=_risk_seed(boq_id),
        max_drivers=len(items),
    )
    driver_by_ord = {d.ordinal: d for d in result.drivers}

    factor = variation_pct / 100.0
    sensitivity_items: list[SensitivityItem] = []
    for pos in items:
        pos_total = float(pos.total)
        share_pct = round(pos_total / base_total * 100, 2)
        impact = round(pos_total * factor, 2)
        d = driver_by_ord.get(pos.ordinal)
        sensitivity_items.append(
            SensitivityItem(
                ordinal=pos.ordinal,
                description=pos.description,
                total=round(pos_total, 2),
                share_pct=share_pct,
                impact_low=round(-impact, 2),
                impact_high=round(impact, 2),
                variance_contribution_pct=round(d.contribution_pct, 2) if d else None,
                rank_correlation=round(d.rank_correlation, 3) if d else None,
                swing_low=round(d.swing_low, 2) if d else None,
                swing_high=round(d.swing_high, 2) if d else None,
            )
        )

    # Rank by variance contribution (probabilistic) when available, else by the
    # deterministic absolute impact. Take the top N.
    sensitivity_items.sort(
        key=lambda x: x.variance_contribution_pct if x.variance_contribution_pct is not None else abs(x.impact_high),
        reverse=True,
    )
    sensitivity_items = sensitivity_items[:top_n]

    return SensitivityResponse(
        base_total=base_total_dec,
        variation_pct=variation_pct,
        method="monte_carlo",
        iterations=result.iterations,
        correlation=result.correlation,
        items=sensitivity_items,
    )


# ── AACE Estimate Classification ─────────────────────────────────────────────


_CLASSIFICATION_TTL_CACHE: dict[str, tuple[float, Any]] = {}


@router.get(
    "/boqs/{boq_id}/classification/",
    response_model=EstimateClassificationResponse,
    summary="Get estimate classification",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_estimate_classification(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> EstimateClassificationResponse:
    """Get the estimate classification for a BOQ."""
    import time as _time
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    bk = str(boq_id)
    now_m = _time.monotonic()
    hit = _CLASSIFICATION_TTL_CACHE.get(bk)
    if hit and (now_m - hit[0]) < 8.0:
        return hit[1]
    res = await service.get_estimate_classification(boq_id)
    _CLASSIFICATION_TTL_CACHE[bk] = (now_m, res)
    return res


# ── Monte Carlo Cost Risk Analysis ───────────────────────────────────────────


@router.get(
    "/boqs/{boq_id}/cost-risk/",
    response_model=CostRiskResponse,
    summary="Monte Carlo cost risk simulation",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_cost_risk(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    iterations: int = Query(
        default=cre.DEFAULT_ITERATIONS,
        ge=100,
        le=cre.MAX_ITERATIONS,
        description="Number of Monte Carlo iterations",
    ),
    optimistic_pct: float = Query(default=15.0, ge=0.0, le=50.0, description="Optimistic cost reduction %"),
    pessimistic_pct: float = Query(default=25.0, ge=0.0, le=100.0, description="Pessimistic cost increase %"),
    correlation: float = Query(
        default=cre.DEFAULT_CORRELATION,
        ge=0.0,
        le=0.95,
        description="Systemic correlation between positions (0 = independent lines)",
    ),
    target_confidence: int = Query(
        default=80,
        ge=50,
        le=95,
        description="Confidence percentile used for the recommended budget",
    ),
    service: BOQService = Depends(_get_service),
) -> CostRiskResponse:
    """Run a correlated Monte Carlo cost risk simulation for a BOQ.

    Every non-section position is sampled from a Beta-PERT distribution; unless a
    position carries an explicit three-point estimate, its band is derived from
    the base total (optimistic = base*(1 - optimistic_pct/100), most-likely =
    base, pessimistic = base*(1 + pessimistic_pct/100)). A one-factor Gaussian
    copula links the positions with strength ``correlation`` so systemic risk
    does not unrealistically cancel between lines.

    The result carries the full distribution: P5..P95 percentiles, mean,
    standard deviation, coefficient of variation, a histogram, a cumulative
    S-curve, the contingency needed to reach ``target_confidence``, the
    probability the deterministic base is even achievable, a reproducible seed,
    a convergence verdict, and the variance drivers (each line's share of total
    variance, rank correlation to the total and P10/P90 swing).

    Args:
        boq_id: Target BOQ identifier.
        iterations: Number of simulation iterations.
        optimistic_pct: Default downside band as a percent of base (default 15).
        pessimistic_pct: Default upside band as a percent of base (default 25).
        correlation: Systemic correlation between positions (0 = independent).
        target_confidence: Percentile used for the recommended budget (default 80).

    Returns:
        CostRiskResponse with the full distribution, contingency and drivers.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq_data = await service.get_boq_with_positions(boq_id)

    # Filter to non-section positions (positions that have a unit)
    items = [p for p in boq_data.positions if p.unit and p.unit.strip() != ""]
    # BUG-B-011: PositionResponse.total is now an exact Decimal; this
    # Monte-Carlo model runs in float (the exact value is preserved in
    # storage / JSON response - a stochastic risk band does not need
    # sub-cent exactness).
    base_total_dec = sum((p.total for p in items), Decimal("0"))
    base_total = float(base_total_dec)

    if base_total == 0 or len(items) == 0:
        zero_pct = CostRiskPercentiles(p5=0.0, p10=0.0, p25=0.0, p50=0.0, p75=0.0, p80=0.0, p90=0.0, p95=0.0)
        return CostRiskResponse(
            iterations=iterations,
            base_total=Decimal("0"),
            mean=Decimal("0"),
            std_dev=Decimal("0"),
            cv_pct=0.0,
            percentiles=zero_pct,
            contingency_p80=0.0,
            contingency_pct=0.0,
            recommended_budget=Decimal("0"),
            target_confidence=target_confidence,
            prob_within_base=100.0,
            correlation=correlation,
            seed=0,
            convergence_status="insufficient",
            convergence_margin_pct=0.0,
            histogram=[],
            cdf=[],
            risk_drivers=[],
        )

    # ``cre.simulate`` is pure CPU (numpy Monte Carlo) - on a multi-thousand
    # line bill it is tens of seconds of synchronous work that must not run on
    # the request event loop, where it stalled every concurrent request.
    result = await asyncio.to_thread(
        cre.simulate,
        _positions_for_risk(items),
        iterations=iterations,
        optimistic_pct=optimistic_pct,
        pessimistic_pct=pessimistic_pct,
        correlation=correlation,
        seed=_risk_seed(boq_id),
        target_confidence=target_confidence,
    )

    def _money(x: float) -> Decimal:
        return Decimal(str(round(x, 2)))

    p = result.percentiles
    percentiles = CostRiskPercentiles(
        p5=round(p["p5"], 2),
        p10=round(p["p10"], 2),
        p25=round(p["p25"], 2),
        p50=round(p["p50"], 2),
        p75=round(p["p75"], 2),
        p80=round(p["p80"], 2),
        p90=round(p["p90"], 2),
        p95=round(p["p95"], 2),
    )
    histogram = [
        CostRiskHistogramBin(bin_start=round(b.bin_start, 2), bin_end=round(b.bin_end, 2), count=b.count)
        for b in result.histogram
    ]
    cdf = [CostRiskCdfPoint(cost=round(c.cost, 2), cumulative_prob=round(c.cumulative_prob, 4)) for c in result.cdf]
    risk_drivers = [
        CostRiskDriver(
            ordinal=d.ordinal,
            description=d.description,
            contribution_pct=round(d.contribution_pct, 1),
            rank_correlation=round(d.rank_correlation, 3),
            swing_low=round(d.swing_low, 2),
            swing_high=round(d.swing_high, 2),
        )
        for d in result.drivers
    ]

    return CostRiskResponse(
        iterations=result.iterations,
        base_total=_money(result.base_total),
        mean=_money(result.mean),
        std_dev=_money(result.std_dev),
        cv_pct=round(result.cv_pct, 1),
        percentiles=percentiles,
        contingency_p80=round(result.contingency, 2),
        contingency_pct=round(result.contingency_pct, 1),
        recommended_budget=_money(result.recommended_budget),
        target_confidence=result.target_confidence,
        prob_within_base=round(result.prob_within_base, 1),
        correlation=round(result.correlation, 2),
        seed=result.seed,
        convergence_status=result.convergence_status,
        convergence_margin_pct=round(result.convergence_margin_pct, 2),
        histogram=histogram,
        cdf=cdf,
        risk_drivers=risk_drivers,
    )


# ── Custom Column Definitions ────────────────────────────────────────────────


@router.get(
    "/boqs/{boq_id}/columns/",
    summary="List custom columns",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_custom_columns(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> list[dict]:
    """List custom column definitions for a BOQ."""
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq = await service.get_boq(boq_id)
    meta = boq.metadata_ if isinstance(boq.metadata_, dict) else {}
    return meta.get("custom_columns", [])


class CustomColumnCreate(BaseModel):
    """Request body for ``POST /boqs/{boq_id}/columns/``.

    Typed so a typo'd field (e.g. ``column_typ`` instead of ``column_type``)
    is rejected with a clear 422 instead of being silently dropped - the
    previous ``data: dict = Body(...)`` shape happily accepted unknown
    keys, which was a UX trap when the frontend evolved its schema. Using
    ``model_config = ConfigDict(extra='forbid')`` makes any unexpected
    field a validation error the user can act on.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    display_name: str | None = None
    column_type: Literal["text", "number", "date", "select", "calculated"] = "text"
    options: list[str] = Field(default_factory=list)
    sort_order: int | None = None  # Server assigns; accepted but overwritten.
    formula: str | None = None
    decimals: int | None = None
    # v2.9.x - semantic hints for region-specific number columns. Backend
    # stores them verbatim; the frontend's value getter does the maths
    # against ``position.metadata.resources[]`` at render time. Storing
    # the hint (rather than a precomputed value) keeps section subtotals
    # and live-editing of resources working without an invalidation step.
    derived: Literal["resource_sum", "percentage_of_unit_rate"] | None = None
    # `resource_role` filters which `metadata.resources[]` entries a derived
    # column aggregates. Accept either a single role or a list - the GAEB
    # "Sonstiges-EP" preset sweeps everything that isn't labor / material /
    # equipment, so it stores ``["other", "operator", "subcontractor"]`` to
    # keep Lohn + Material + Geräte + Sonstiges = unit_rate.
    resource_role: (
        Literal["material", "labor", "equipment", "operator", "subcontractor", "other"]
        | list[Literal["material", "labor", "equipment", "operator", "subcontractor", "other"]]
        | None
    ) = None


@router.post(
    "/boqs/{boq_id}/columns/",
    summary="Add custom column",
    status_code=201,
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def add_custom_column(
    boq_id: uuid.UUID,
    payload: CustomColumnCreate,
    _user_id: CurrentUserId,
    user_payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> dict:
    """Add a custom column definition to a BOQ.

    Body: {"name": "supplier", "display_name": "Supplier", "column_type": "text", "options": []}
    A locked bill is refused with 409.
    """
    await _verify_boq_owner(session, boq_id, _user_id, user_payload)
    await service._ensure_boq_writable(boq_id)
    name = payload.name.strip().lower().replace(" ", "_")
    if not name or not name.isidentifier():
        raise HTTPException(400, "Invalid column name - use alphanumeric + underscore")

    reserved = {
        "ordinal",
        "description",
        "unit",
        "quantity",
        "unit_rate",
        "total",
        "id",
        "parent_id",
    }
    if name in reserved:
        raise HTTPException(400, f"Column name '{name}' is reserved")

    display_name = payload.display_name or name.replace("_", " ").title()
    column_type = payload.column_type

    options = list(payload.options or [])
    # v2.7.0/E - calculated columns carry a user-authored formula evaluated
    # client-side by the BOQ formula engine. Backend is purely a passthrough:
    # we store the formula string + display decimals and trust the frontend
    # to evaluate (the engine is CSP-safe and lives in the browser anyway).
    formula = (payload.formula or "") if column_type == "calculated" else ""
    decimals: int | None
    if column_type == "calculated":
        try:
            decimals = int(payload.decimals) if payload.decimals is not None else 2
        except (TypeError, ValueError):
            decimals = 2
        decimals = max(0, min(6, decimals))
    else:
        decimals = None

    from sqlalchemy.orm.attributes import flag_modified

    boq = await service.get_boq(boq_id)
    # Build a fresh metadata dict with a fresh list - both via deep copy so
    # SQLAlchemy doesn't see "same identity = no change". We then explicitly
    # flag_modified to defeat the JSON column's value-based dirty detection
    # which otherwise misses nested mutations.
    existing_meta = boq.metadata_ if isinstance(boq.metadata_, dict) else {}
    existing_columns = list(existing_meta.get("custom_columns", []))

    # Check uniqueness
    if any(c.get("name") == name for c in existing_columns):
        raise HTTPException(400, f"Column '{name}' already exists")

    col_def: dict = {
        "name": name,
        "display_name": display_name,
        "column_type": column_type,
        "options": list(options),
        "sort_order": len(existing_columns),
    }
    if column_type == "calculated":
        col_def["formula"] = str(formula)
        col_def["decimals"] = decimals
    # Forward semantic-derivation hints when supplied (GAEB Lohn/Material/
    # Geräte EP columns, ÖNORM Lohn-Anteil %). Frontend reads them on
    # render to compute the value from the position's resources.
    if payload.derived is not None:
        col_def["derived"] = payload.derived
    if payload.resource_role is not None:
        col_def["resource_role"] = payload.resource_role
    new_columns = [*existing_columns, col_def]
    new_meta = {**existing_meta, "custom_columns": new_columns}

    boq.metadata_ = new_meta
    flag_modified(boq, "metadata_")
    await service.session.flush()
    await service.session.commit()

    return col_def


@router.delete(
    "/boqs/{boq_id}/columns/{column_name}",
    summary="Delete custom column",
    status_code=204,
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def delete_custom_column(
    boq_id: uuid.UUID,
    column_name: str,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> None:
    """Remove a custom column definition (data in positions preserved).

    A locked bill is refused with 409.
    """
    from sqlalchemy.orm.attributes import flag_modified

    await _verify_boq_owner(session, boq_id, _user_id, payload)
    await service._ensure_boq_writable(boq_id)
    boq = await service.get_boq(boq_id)
    existing_meta = boq.metadata_ if isinstance(boq.metadata_, dict) else {}
    existing_columns = list(existing_meta.get("custom_columns", []))
    new_columns = [c for c in existing_columns if c.get("name") != column_name]
    new_meta = {**existing_meta, "custom_columns": new_columns}

    boq.metadata_ = new_meta
    flag_modified(boq, "metadata_")
    await service.session.flush()
    await service.session.commit()


# ── Per-BOQ named variables ($GFA, $LABOR_RATE, …) ───────────────────────────
#
# Variables are scoped to a single BOQ document and live on
# ``boq.metadata_["variables"]`` as a JSON array. Two BOQs in the same
# project can have independent ``$GFA`` values. Used by the formula
# engine - ``=$GFA * 0.15`` resolves to a literal number at evaluation
# time. See plan ``inherited-knitting-dahl.md`` Phase B for design notes.

# Match the spec from the plan: uppercase, alnum + underscore, max 32 chars.
_VARIABLE_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
_MAX_VARIABLES_PER_BOQ = 50
_VARIABLE_TYPES = ("number", "text", "date")


class BOQVariable(BaseModel):
    """One named variable scoped to a BOQ document."""

    name: str = Field(
        ...,
        description="Uppercase identifier without the leading '$', e.g. 'GFA'.",
    )
    type: Literal["number", "text", "date"]
    value: str | float | int | None = None
    description: str | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, raw: str) -> str:
        # Strip a stray leading "$" - easier than rejecting it.
        cleaned = raw[1:] if raw.startswith("$") else raw
        cleaned = cleaned.strip()
        if not _VARIABLE_NAME_RE.match(cleaned):
            raise ValueError(
                "Variable name must be UPPER_SNAKE_CASE, 1–32 chars, starting with a letter. Got: " + raw,
            )
        return cleaned


def _coerce_variable_value(var: BOQVariable) -> str | float | int | None:
    """Sanitise a value to match the declared type. Stored values are
    used directly by the formula engine, so it's important that
    ``type=number`` actually means a number - not the string ``"42"``."""
    if var.value is None or var.value == "":
        return None
    if var.type == "number":
        try:
            return float(var.value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                400,
                f"Variable '${var.name}' is type=number but value is not numeric",
            ) from exc
    if var.type == "date":
        # Don't parse - accept any non-empty string. The formula engine
        # treats date variables opaquely (mostly for display in tooltips).
        return str(var.value)
    return str(var.value)


@router.get(
    "/boqs/{boq_id}/variables/",
    summary="List per-BOQ named variables",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def list_boq_variables(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    service: BOQService = Depends(_get_service),
) -> list[dict]:
    """Return the variables registered on this BOQ."""
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    boq = await service.get_boq(boq_id)
    meta = boq.metadata_ if isinstance(boq.metadata_, dict) else {}
    raw = meta.get("variables", [])
    if not isinstance(raw, list):
        return []
    return raw


@router.put(
    "/boqs/{boq_id}/variables/",
    summary="Replace per-BOQ named variables",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def replace_boq_variables(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    variables: list[BOQVariable] = Body(...),
    service: BOQService = Depends(_get_service),
) -> list[dict]:
    """Replace the entire variable list for a BOQ.

    The plan calls for whole-list replacement (vs per-row CRUD) - the
    list is small (≤50) and the editor UI sends the whole table back
    on save, so a single round-trip keeps state simple. A locked bill is
    refused with 409: its formulas resolve through these values.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    await service._ensure_boq_writable(boq_id)
    if len(variables) > _MAX_VARIABLES_PER_BOQ:
        raise HTTPException(
            400,
            f"Too many variables ({len(variables)} > {_MAX_VARIABLES_PER_BOQ})",
        )

    seen: set[str] = set()
    sanitised: list[dict] = []
    for var in variables:
        if var.name in seen:
            raise HTTPException(400, f"Duplicate variable name: ${var.name}")
        seen.add(var.name)
        sanitised.append(
            {
                "name": var.name,
                "type": var.type,
                "value": _coerce_variable_value(var),
                "description": (var.description or None),
            },
        )

    from sqlalchemy.orm.attributes import flag_modified

    boq = await service.get_boq(boq_id)
    existing_meta = dict(boq.metadata_) if isinstance(boq.metadata_, dict) else {}
    existing_meta["variables"] = sanitised
    boq.metadata_ = existing_meta
    flag_modified(boq, "metadata_")
    await service.session.flush()
    await service.session.commit()

    return sanitised


# ── Renumber positions (gap-of-10 ordinal scheme) ───────────────────────────


class RenumberRequest(BaseModel):
    """Options for the renumber endpoint.

    All fields are optional - omitting the body keeps the legacy behaviour
    (gap-of-10 scheme, padded ordinals) so existing clients keep working.
    """

    scheme: Literal["gap10", "gap100", "sequential", "dotted", "custom"] = "gap10"
    pad: bool = True
    # ``custom`` scheme only: the first leaf number and the increment between
    # positions, so the user can define any numbering they want (e.g. start=100,
    # step=5 -> 01.100, 01.105, 01.110). Ignored by the fixed schemes above.
    start: int = 10
    step: int = 10


@router.post(
    "/boqs/{boq_id}/renumber/",
    summary="Renumber positions",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def renumber_positions(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
    options: RenumberRequest | None = None,
    service: BOQService = Depends(_get_service),
) -> dict:
    """Renumber every position in a BoQ using one of several professional schemes.

    Supported schemes:

    * ``gap10`` (default) - ``01, 01.10, 01.20, 01.30, 02, 02.10`` - leaves
      room to insert ``01.15`` between two positions later without
      renumbering everything else. Standard German tender output convention.
    * ``gap100`` - ``01, 01.100, 01.200`` - same idea, even more headroom
      for very large BOQs that may grow significantly post-tender.
    * ``sequential`` - ``01, 01.01, 01.02, 01.03`` - compact and traditional;
      good for fixed-scope BOQs that won't get extra positions later.
    * ``dotted`` - ``1, 1.1, 1.2, 1.3`` - short-form decimal numbering
      common in NRM-style measurement.
    * ``custom`` - user-defined ``start`` and ``step`` (e.g. start=100, step=5
      -> ``01.100, 01.105, 01.110``) so any numbering can be dialled in.

    The ``pad`` option controls whether top-level section numbers are
    zero-padded to two digits (``01`` vs ``1``).

    Positions are processed in their current ``sort_order`` so the user's
    drag-and-drop order is preserved. Only the ``ordinal`` field is rewritten.

    A locked bill is refused with 409: its numbers are what the issued
    document and every reference to it quote.
    """
    await _verify_boq_owner(session, boq_id, _user_id, payload)
    await service._ensure_boq_writable(boq_id)
    opts = options or RenumberRequest()

    # Step (gap) per scheme. Sequential and dotted have step=1; gap10/gap100
    # leave room to insert.
    is_custom = opts.scheme == "custom"
    step_per_scheme: dict[str, int] = {
        "gap10": 10,
        "gap100": 100,
        "sequential": 1,
        "dotted": 1,
        "custom": max(1, opts.step),
    }
    step = step_per_scheme[opts.scheme]
    custom_start = max(0, opts.start)
    use_dotted = opts.scheme == "dotted"

    def _leaf_value(idx: int) -> int:
        """Numeric value for the idx-th (1-based) leaf within its parent group."""
        if is_custom:
            return custom_start + (idx - 1) * step
        return idx * step

    def _fmt_section(idx: int) -> str:
        if not opts.pad:
            return str(idx)
        return f"{idx:02d}"

    def _fmt_leaf_value(parent_ord: str, value: int) -> str:
        # dotted and custom keep the raw integer; the fixed gap schemes zero-pad.
        if use_dotted or is_custom:
            return f"{parent_ord}.{value}"
        # Width: 2 digits for gap10/sequential, 3 digits for gap100
        width = 3 if opts.scheme == "gap100" else 2
        return f"{parent_ord}.{value:0{width}d}"

    def _fmt_top_leaf(value: int) -> str:
        # Top-level leaves without a parent section.
        if use_dotted or is_custom:
            return str(value)
        width = 4 if opts.scheme in ("gap10", "gap100") else 2
        return f"{value:0{width}d}"

    boq_data = await service.get_boq_with_positions(boq_id)
    positions = list(boq_data.positions)

    def _is_section(pos: object) -> bool:
        """Classify by unit alone, unlike the service predicate of the same name.

        Renumbering runs over response objects, so it takes the spellings from
        ``SECTION_UNITS`` rather than repeating them, but it deliberately drops
        the zero quantity and zero rate the service predicate also requires: a
        header someone typed a quantity into still has to be renumbered as one.
        """
        u = (getattr(pos, "unit", "") or "").strip().lower()
        return u in SECTION_UNITS

    # Build hierarchy by parent_id. Top-level positions have parent_id=None.
    by_parent: dict[str | None, list] = {}
    for p in positions:
        key = str(p.parent_id) if p.parent_id else None
        by_parent.setdefault(key, []).append(p)

    # Sort each group by sort_order so renumber matches the on-screen order.
    for key in by_parent:
        by_parent[key].sort(key=lambda x: (x.sort_order or 0, x.ordinal or ""))

    updates: list[tuple[uuid.UUID, str]] = []  # (id, new_ordinal)
    section_idx = 0

    def _walk(parent_key: str | None, parent_ordinal: str | None) -> None:
        """Walk one branch of the hierarchy and assign ordinals."""
        nonlocal section_idx
        children = by_parent.get(parent_key, [])
        leaf_idx = 0
        for child in children:
            is_section = _is_section(child)
            if is_section:
                if parent_key is None:
                    section_idx += 1
                    new_ord = _fmt_section(section_idx)
                else:
                    leaf_idx += 1
                    new_ord = _fmt_leaf_value(parent_ordinal or "", _leaf_value(leaf_idx))
            else:
                leaf_idx += 1
                if parent_ordinal:
                    new_ord = _fmt_leaf_value(parent_ordinal, _leaf_value(leaf_idx))
                else:
                    new_ord = _fmt_top_leaf(_leaf_value(leaf_idx))
            updates.append((child.id, new_ord))
            _walk(str(child.id), new_ord)

    _walk(None, None)

    # Apply via repository
    n_updated = 0
    for pos_id, new_ordinal in updates:
        await service.position_repo.update_fields(pos_id, ordinal=new_ordinal)
        n_updated += 1

    await service.session.commit()

    return {
        "renumbered": n_updated,
        "scheme": opts.scheme,
    }


# ── Vector / semantic memory endpoints ───────────────────────────────────
#
# These three routes plug the BOQ module into the cross-module semantic
# memory layer (see ``app/core/vector_index.py``).  They are intentionally
# uniform across every module that participates - only the adapter and
# the row loader differ.


@router.get(
    "/vector/status/",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def boq_vector_status() -> dict[str, Any]:
    """Return health + row count for the ``oe_boq_positions`` collection.

    Used by the admin panel and the global search status widget so the
    user can tell at a glance whether semantic search over BOQ positions
    is ready, partially indexed or empty.
    """
    from app.core.vector_index import COLLECTION_BOQ, collection_status

    return collection_status(COLLECTION_BOQ)


@router.post(
    "/vector/reindex/",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def boq_vector_reindex(
    session: SessionDep,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    project_id: uuid.UUID | None = Query(default=None),
    boq_id: uuid.UUID | None = Query(default=None),
    purge_first: bool = Query(default=False),
) -> dict[str, Any]:
    """Backfill the BOQ vector collection.

    Optional filters narrow the scope so users can reindex one project or
    even one BOQ at a time without re-embedding the entire tenant.  Set
    ``purge_first=true`` to wipe the matching subset before re-encoding -
    useful when the embedding model has changed.

    Positions are walked in bounded pages and released as they are indexed,
    so the pass holds one page rather than the table.  A scope larger than
    the ceiling is indexed up to it and the response says so: ``scanned``
    next to ``cap`` and ``truncated``.  Narrowing with ``boq_id`` or
    ``project_id`` is how a scope that large gets covered in full.
    """
    # Cross-tenant guard. Reindexing - and especially ``purge_first=true``,
    # which wipes the matching subset before re-encoding - must be scoped to
    # data the caller owns, otherwise any holder of the "boq.update" permission
    # could re-embed or purge another tenant's vectors by guessing ids:
    #   - boq_id     -> must own that BOQ (or be a project member / admin)
    #   - project_id -> must have access to that project
    #   - neither    -> a full-tenant reindex; administrators only
    if boq_id is not None:
        await _verify_boq_owner(session, boq_id, _user_id, payload)
    elif project_id is not None:
        await _verify_project_owner_for_boq(session, project_id, _user_id, payload)
    else:
        from app.modules.accounts.scope import is_platform_admin_request

        is_admin = bool(payload and payload.get("role") == "admin")
        has_pa_claim = bool(payload and "is_platform_admin" in payload)
        is_platform_admin = (payload["is_platform_admin"] is True) if has_pa_claim else is_platform_admin_request()
        if not (is_admin and is_platform_admin):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A full vector reindex requires a platform administrator.",
            )

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.vector_routes import reindex_statement_in_pages
    from app.modules.boq.models import BOQ as BOQModel  # noqa: N811  -- domain class, not constant
    from app.modules.boq.models import Position
    from app.modules.boq.vector_adapter import boq_position_adapter

    # The adapter only reads ``position.boq.project_id`` (a scalar). Load the
    # parent BOQ but suppress its ``positions``/``markups`` selectin loads -
    # otherwise reindexing a whole project would chain-load every BOQ's full
    # position and markup set just to read one id per row.
    stmt = select(Position).options(
        selectinload(Position.boq).noload(BOQModel.positions),
        selectinload(Position.boq).noload(BOQModel.markups),
    )
    if boq_id is not None:
        stmt = stmt.where(Position.boq_id == boq_id)
    elif project_id is not None:
        stmt = stmt.join(BOQModel, Position.boq_id == BOQModel.id).where(BOQModel.project_id == project_id)

    # The statement, not its rows. This endpoint cannot use
    # ``create_vector_routes`` - the gate above has no equivalent there and the
    # factory knows nothing of ``boq_id`` - but positions are the highest-count
    # rows in the product, so it is the last place that should own a private
    # copy of the read. ``reindex_statement_in_pages`` orders the walk, pages
    # it, flushes each page before releasing it, stops at a ceiling and reports
    # whether it hit one.
    return await reindex_statement_in_pages(session, boq_position_adapter, stmt, purge_first=purge_first)


@router.get(
    "/positions/{position_id}/similar/",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def boq_position_similar(
    position_id: uuid.UUID,
    session: SessionDep,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    limit: int = Query(default=10, ge=1, le=100),
    cross_project: bool = Query(default=True),
) -> dict[str, Any]:
    """Return BOQ positions semantically similar to the given one.

    By default the search is **cross-project** - that's the highest-value
    use case: estimators want to find how a similar position was priced
    in past projects so they can reuse the unit rate.  Pass
    ``cross_project=false`` to limit the search to the same project.

    Returns a list of :class:`VectorHit` dicts plus the original row id
    so the frontend can highlight the source.
    """
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.vector_index import find_similar
    from app.dependencies import allowed_project_ids_for_similar
    from app.modules.boq.models import BOQ as BOQModel  # noqa: N811  -- domain class, not constant
    from app.modules.boq.models import Position
    from app.modules.boq.vector_adapter import boq_position_adapter

    # Only ``row.boq.project_id`` is read below; load the parent BOQ but skip
    # its positions/markups selectin loads (a full tree load to read one id).
    stmt = (
        select(Position)
        .options(
            selectinload(Position.boq).noload(BOQModel.positions),
            selectinload(Position.boq).noload(BOQModel.markups),
        )
        .where(Position.id == position_id)
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=translate("errors.position_not_found", locale=get_locale()))

    # Cross-tenant guard: you may only seed a similarity search from a
    # position whose BOQ you own (or are a project member of). Without this
    # any caller could probe arbitrary position ids and trigger a search.
    await _verify_boq_owner(session, row.boq_id, _user_id, payload)

    project_id = str(row.boq.project_id) if row.boq is not None and row.boq.project_id is not None else None
    # Restrict cross-project hits to projects the caller may access so a
    # cross-project search never leaks positions from inaccessible projects
    # (None == admin/unrestricted, mirroring verify_project_access).
    allowed = await allowed_project_ids_for_similar(session, str(_user_id), project_id, cross_project)
    hits = await find_similar(
        boq_position_adapter,
        row,
        project_id=project_id,
        cross_project=cross_project,
        limit=limit,
        allowed_project_ids=allowed,
    )
    return {
        "source_id": str(position_id),
        "limit": limit,
        "cross_project": cross_project,
        "hits": [h.to_dict() for h in hits],
    }


# ── Project Intelligence (RFC 25) ───────────────────────────────────────────


@router.get(
    "/line-items/",
    response_model=list[LineItemResponse],
    summary="Top cost drivers by BOQ line (RFC 25)",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_line_items(
    session: SessionDep,
    user_id: CurrentUserId,
    project_id: uuid.UUID = Query(..., description="Project scope"),
    group: str = Query(default="cost", description="Grouping strategy - reserved; defaults to 'cost'"),
    top_n: int = Query(default=20, ge=1, le=200),
    service: BOQService = Depends(_get_service),
) -> list[LineItemResponse]:
    """Return the top-N cost drivers across every BOQ in the project."""
    await verify_project_access(project_id, user_id, session)
    rows = await service.get_line_items(project_id, group=group, top_n=top_n)
    return [LineItemResponse(**r) for r in rows]


@router.get(
    "/cost-rollup/",
    response_model=list[CostRollupItem],
    summary="Cost rollup by classification (RFC 25)",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_cost_rollup(
    session: SessionDep,
    user_id: CurrentUserId,
    project_id: uuid.UUID = Query(..., description="Project scope"),
    group_by: str = Query(
        default="din276",
        description="Classification key: din276 | nrm | masterformat | cost_code",
    ),
    service: BOQService = Depends(_get_service),
) -> list[CostRollupItem]:
    """Roll up BOQ totals by classification code (DIN 276 by default)."""
    await verify_project_access(project_id, user_id, session)
    rows = await service.get_cost_rollup(project_id, group_by=group_by)
    return [CostRollupItem(**r) for r in rows]


@router.get(
    "/anomalies/",
    response_model=list[AnomalyResponse],
    summary="BOQ anomaly flags (RFC 25, statistical)",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def get_anomalies(
    session: SessionDep,
    user_id: CurrentUserId,
    project_id: uuid.UUID = Query(..., description="Project scope"),
    service: BOQService = Depends(_get_service),
) -> list[AnomalyResponse]:
    """Statistical anomaly detection (z-score + IQR + format checks)."""
    await verify_project_access(project_id, user_id, session)
    rows = await service.get_anomalies(project_id)
    return [AnomalyResponse(**r) for r in rows]


# ── Position text lint (post-import normalization review) ────────────────


@router.get(
    "/boqs/{boq_id}/text-lint/",
    summary="Scan BOQ positions for fixable text issues (script pollution, units, typos)",
    dependencies=[Depends(RequirePermission("boq.read"))],
)
async def boq_text_lint(
    boq_id: uuid.UUID,
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    """Report text issues on imported positions, grouped by class.

    Fixable classes (mixed_script, duplicate_word, dangling_punct,
    unit_variant) come with per-line before -> after proposals; flag-only
    classes (unclosed_quote, unclosed_bracket, unknown_unit) are reported
    for human review - their fix position is ambiguous and never guessed.
    """
    from sqlalchemy import text as _sql

    from app.modules.boq.text_lint import lint_positions

    await _verify_boq_owner(session, boq_id, _user_id, payload)
    rows = (
        await session.execute(
            _sql(
                "SELECT id, ordinal, description, unit FROM oe_boq_position "
                "WHERE boq_id = :b ORDER BY ordinal"
            ),
            {"b": str(boq_id)},
        )
    ).mappings().all()
    report = lint_positions([dict(r) for r in rows])
    report["boq_id"] = str(boq_id)
    return report


@router.post(
    "/boqs/{boq_id}/text-lint/apply/",
    summary="Apply confirmed text-lint classes to BOQ positions (originals kept in metadata)",
    dependencies=[Depends(RequirePermission("boq.update"))],
)
async def boq_text_lint_apply(
    boq_id: uuid.UUID,
    data: dict[str, Any],
    _user_id: CurrentUserId,
    payload: CurrentUserPayload,
    session: SessionDep,
) -> dict[str, Any]:
    """Apply the caller-selected fixable classes to every affected position.

    The first application stores the untouched description/unit under
    ``metadata.text_normalization.original``; later applications keep that
    original so an audit always sees the imported text. Flag-only classes
    in the request are ignored, not rejected - they carry no fix.
    """
    import json as _json
    from datetime import datetime, timezone

    from sqlalchemy import text as _sql

    from app.modules.boq.text_lint import FIXABLE_CLASSES, fix_description, fix_unit

    await _verify_boq_owner(session, boq_id, _user_id, payload)
    classes = set(data.get("classes") or []) & set(FIXABLE_CLASSES)
    if not classes:
        return {"applied": {}, "changed_positions": 0}

    rows = (
        await session.execute(
            _sql(
                "SELECT id, description, unit, metadata FROM oe_boq_position "
                "WHERE boq_id = :b"
            ),
            {"b": str(boq_id)},
        )
    ).mappings().all()

    applied: dict[str, int] = {k: 0 for k in classes}
    changed = 0
    stamp = datetime.now(timezone.utc).isoformat()
    for r in rows:
        old_desc = str(r["description"] or "")
        old_unit = str(r["unit"] or "")
        new_desc = fix_description(old_desc, classes)
        new_unit = fix_unit(old_unit, classes)
        if new_desc == old_desc and new_unit == old_unit:
            continue
        # Count the class that actually produced each delta, in pipeline
        # order — a unit change and a text change can hit the same row.
        step = old_desc
        for k in ("mixed_script", "duplicate_word", "dangling_punct"):
            if k in classes:
                nxt = fix_description(step, {k})
                if nxt != step:
                    applied[k] += 1
                step = nxt
        if "unit_variant" in classes and new_unit != old_unit:
            applied["unit_variant"] += 1
        meta = r["metadata"]
        if isinstance(meta, str):
            try:
                meta = _json.loads(meta)
            except (ValueError, TypeError):
                meta = {}
        meta = dict(meta or {})
        prior = meta.get("text_normalization")
        record = {
            "applied_at": stamp,
            "classes": sorted(classes),
            "original": (prior or {}).get("original")
            or {"description": old_desc, "unit": old_unit},
        }
        meta["text_normalization"] = record
        await session.execute(
            _sql(
                "UPDATE oe_boq_position SET description = :d, unit = :u, "
                "metadata = CAST(:m AS jsonb), updated_at = now() WHERE id = :id"
            ),
            {
                "d": new_desc,
                "u": new_unit,
                "m": _json.dumps(meta, ensure_ascii=False),
                "id": str(r["id"]),
            },
        )
        changed += 1
    await session.commit()
    return {"applied": applied, "changed_positions": changed}
