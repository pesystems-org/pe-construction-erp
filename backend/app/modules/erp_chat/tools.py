# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""ERP Chat tool definitions and handlers.

Each tool maps to a real ERP service call. Handlers return a dict with:
    renderer  - frontend component hint (e.g. "projects_grid", "boq_table")
    data      - structured payload for the renderer
    summary   - one-line human-readable summary for the AI

SECURITY: all project-scoped tools MUST call ``_require_project_access``
before touching data, otherwise any user could pass an arbitrary project_id
to enumerate data they don't own. Tool arguments are also validated via
``_parse_uuid`` and ``_parse_str`` helpers so malformed AI output produces
a clean error response instead of crashing the stream.
"""

import contextvars
import logging
import uuid
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# The id grouping this turn's proposal cards, ambient while the dispatcher
# runs a handler (set in service._execute_tool_call). A batch proposal tool
# tags every card it creates with the TURN's batch_id - not a fresh one - so
# the stream's ``attach_message`` links the cards to the assistant message
# and "apply all" finds them under the same id as the turn's other proposals.
TURN_BATCH_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "erp_chat_turn_batch_id", default=None
)

# The turn's chat session id, set beside TURN_BATCH_ID by the dispatcher.
# Batch tools write N cards per turn through propose_action; without this
# they left session_id NULL on every card, and session-scoped reads (the
# changes tray) showed "No data to display" over a full pending batch
# (measured: 49 cards pending, zero visible).
TURN_SESSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "erp_chat_turn_session_id", default=None
)


# ── Shared authorization + validation helpers ───────────────────────────────


class ToolAuthError(Exception):
    """Raised when a tool handler fails authorization or input validation."""


class ToolPermissionDenied(Exception):
    """Raised when the caller passes IDOR but lacks the role for a write tool.

    Distinct from :class:`ToolAuthError` (404-style, "you don't see this
    project") so the dispatcher can return a 403-shaped error card with a
    machine-readable ``i18n_key`` for the frontend to localize.
    """

    def __init__(self, i18n_key: str = "chat.error.manager_required") -> None:
        super().__init__(i18n_key)
        self.i18n_key = i18n_key


def _parse_uuid(raw: Any, field_name: str = "id") -> uuid.UUID:
    """Parse a UUID from tool arguments, raising ToolAuthError on failure."""
    if raw is None or raw == "":
        raise ToolAuthError(f"Missing required field '{field_name}'")
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError, AttributeError):
        raise ToolAuthError(f"Invalid UUID for '{field_name}': {raw!r}")


def _parse_str(
    raw: Any,
    field_name: str = "field",
    *,
    required: bool = False,
    max_length: int = 500,
) -> str | None:
    """Parse + sanitize a string arg. Truncates to max_length, rejects types."""
    if raw is None or raw == "":
        if required:
            raise ToolAuthError(f"Missing required field '{field_name}'")
        return None
    if not isinstance(raw, (str, int, float)):
        raise ToolAuthError(f"Invalid type for '{field_name}': expected string")
    s = str(raw).strip()
    if len(s) > max_length:
        s = s[:max_length]
    return s


async def _require_project_access(
    session: AsyncSession,
    project_id: uuid.UUID,
    user_id: str,
) -> None:
    """Verify the user owns, administers, or is a team-member of the project.

    Raises ToolAuthError if the project doesn't exist or the user has no
    access. Central choke-point for tool authorization - every project-scoped
    tool must call this before querying data. Mirrors the platform-wide
    :func:`app.dependencies.verify_project_access` rule (owner OR admin OR
    team-member) so the chat tools honour team membership exactly like every
    other module, while keeping the 404-style ToolAuthError posture instead of
    raising an HTTPException.
    """
    try:
        from app.modules.projects.repository import ProjectRepository
        from app.modules.teams.access import is_project_member
        from app.modules.users.repository import UserRepository

        proj_repo = ProjectRepository(session)
        project = await proj_repo.get_by_id(project_id)
        if project is None:
            raise ToolAuthError(f"Project {project_id} not found")

        # Admin bypass
        try:
            user_repo = UserRepository(session)
            user = await user_repo.get_by_id(user_id)
            if user and getattr(user, "role", "") == "admin":
                return
        except Exception:
            pass

        # Owner has full access.
        if str(project.owner_id) == str(user_id):
            return

        # Team-member check - any TeamMembership row for this project grants
        # access, identical to verify_project_access in app.dependencies.
        try:
            if await is_project_member(session, project_id, uuid.UUID(str(user_id))):
                return
        except (ValueError, TypeError):
            pass  # malformed user_id - fall through to access-denied

        raise ToolAuthError(f"Access denied to project {project_id}")
    except ToolAuthError:
        raise
    except Exception as exc:
        logger.warning("Project access check failed for %s: %s", project_id, exc)
        raise ToolAuthError(f"Authorization check failed: {exc}")


def _auth_error(msg: str) -> dict[str, Any]:
    """Build a standard error result for tool handlers."""
    return {
        "renderer": "error",
        "data": {"error": msg},
        "summary": f"Error: {msg}",
    }


# ── Write-tool RBAC: gate destructive tools behind manager+ ────────────────
#
# Reads (any authenticated user) vs. writes (manager+) follow the same
# convention as the rest of the platform - the global ``User.role`` enum
# (admin > manager > editor > viewer) determines what each user can do, and
# elevated project-team roles (``owner``, ``project_manager``) count as
# manager+ for *that specific project*. Anything else, the tool returns a
# friendly i18n-keyed error card so the floating chat panel can localize it.
#
# Project-existence check ALWAYS runs first so the role-denied response
# never leaks the existence of a project the user can't see (IDOR posture:
# 404 over 403 for cross-tenant access).

ToolPermission = Literal["read", "write"]


async def _user_is_manager_or_above(
    session: AsyncSession,
    user_id: str,
    project_id: uuid.UUID | None,
) -> bool:
    """True iff the user can perform write operations on ``project_id``.

    Resolution order:

    1. Global ``User.role`` ∈ {admin, manager} → always allowed (covers
       cross-project ops and the unscoped tools).
    2. Project owner → allowed for the specific project.
    3. Member of a team in this project with elevated role
       (``owner`` / ``project_manager``) → allowed.

    Returns False on lookup error (closed-fail; the dispatcher then emits a
    ``manager_permission_required`` error rather than calling the handler).
    """
    from app.core.permissions import Role, _resolve_role
    from app.modules.users.repository import UserRepository

    try:
        uid = uuid.UUID(str(user_id))
    except (TypeError, ValueError):
        return False

    # 1. Global role check - admin / manager bypass project scope.
    try:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_id(uid)
        if user is not None:
            resolved = _resolve_role(getattr(user, "role", "") or "")
            if resolved in (Role.ADMIN, Role.MANAGER):
                return True
    except Exception:  # noqa: BLE001
        logger.exception("Role lookup failed in manager-check")

    if project_id is None:
        # No project context to fall back on; deny.
        return False

    # 2. Project owner.
    try:
        from app.modules.projects.repository import ProjectRepository

        proj_repo = ProjectRepository(session)
        project = await proj_repo.get_by_id(project_id)
        if project is not None and str(getattr(project, "owner_id", "")) == str(uid):
            return True
    except Exception:  # noqa: BLE001
        logger.exception("Project lookup failed in manager-check")

    # 3. Elevated team role in this project.
    try:
        from sqlalchemy import select as _select

        from app.modules.teams.models import Team, TeamMembership
        from app.modules.teams.schemas import ELEVATED_TEAM_ROLES

        stmt = (
            _select(TeamMembership.role)
            .join(Team, Team.id == TeamMembership.team_id)
            .where(Team.project_id == project_id, TeamMembership.user_id == uid)
        )
        for (role,) in (await session.execute(stmt)).all():
            if role in ELEVATED_TEAM_ROLES:
                return True
    except Exception:  # noqa: BLE001
        logger.exception("Team-role lookup failed in manager-check")

    return False


def _extract_project_id(tool_name: str, args: dict[str, Any]) -> uuid.UUID | None:
    """Best-effort: find the project this tool call targets, or None.

    ``compare_projects`` passes a list - we take the first parsable one so
    the manager check gates on at least one referenced project (matches the
    handler's "any accessible project" semantics).
    """
    raw = args.get("project_id")
    if raw is None and tool_name == "compare_projects":
        ids = args.get("project_ids") or []
        if isinstance(ids, list) and ids:
            raw = ids[0]
    if raw is None or raw == "":
        return None
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        return None


async def check_tool_permission(
    session: AsyncSession,
    tool_name: str,
    args: dict[str, Any],
    user_id: str,
) -> None:
    """Enforce ``TOOL_PERMISSIONS`` before a handler runs.

    Raises:
        ToolPermissionDenied: write tool invoked by a user without
            manager+ rights on the referenced project. The dispatcher
            converts this into a friendly chat-message error card and an
            HTTP 403 on the SSE wire.

    Reads pass through unchanged - every read tool still gates IDOR via its
    handler's own ``_require_project_access`` call, which is what enforces
    the 404-over-403 IDOR posture for cross-tenant access. This function
    intentionally does NOT pre-check project existence: that's the
    handler's job, and double-checking would just slow the hot path.
    """
    permission = TOOL_PERMISSIONS.get(tool_name, "read")
    if permission != "write":
        return

    project_id = _extract_project_id(tool_name, args)
    is_manager = await _user_is_manager_or_above(session, user_id, project_id)
    if not is_manager:
        raise ToolPermissionDenied("chat.error.manager_required")


def manager_permission_error_result() -> dict[str, Any]:
    """Build the standard 'write tool denied - manager+ required' card.

    Carries a machine-readable ``i18n_key`` so the frontend can swap the
    English fallback for the user's locale.
    """
    return {
        "renderer": "error",
        "data": {
            "error": "manager_permission_required",
            "i18n_key": "chat.error.manager_required",
            "message": ("This action requires manager-or-higher permission on the referenced project."),
        },
        "summary": "Manager permission required",
    }


# ── Tool definitions (Anthropic function-calling format) ─────────────────────

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "get_all_projects",
        "description": "List all projects with their names, codes, status, and basic info.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "get_project_summary",
        "description": "Get detailed summary for a single project including budget, schedule dates, status, and contract value.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "get_boq_items",
        "description": (
            "Get Bill of Quantities items/positions for a project. Returns position "
            "descriptions, quantities, unit rates, totals. For big BOQs ALWAYS pass "
            "unpriced_only=true to enumerate the unpriced lines, or limit+offset to "
            "page — a bare call on a large bill truncates. When a project has "
            "several BOQs the most recently updated is used unless boq_id selects "
            "another."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
                "boq_id": {
                    "type": "string",
                    "description": "Optional UUID of a specific BOQ. Use when the project has multiple BOQs and the caller means one in particular.",
                },
                "unpriced_only": {
                    "type": "boolean",
                    "description": "Return only positions with no unit_rate (unpriced lines)",
                },
                "priced_only": {
                    "type": "boolean",
                    "description": "Return only positions that carry a unit_rate",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max positions to return (default 200, max 1000). Use with offset to page.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Skip this many positions (pagination)",
                },
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "get_schedule",
        "description": "Get schedule/Gantt data for a project including activities, durations, dependencies, and progress.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
                "boq_id": {
                    "type": "string",
                    "description": "UUID of a BOQ - resolves the owning project when project_id is not known.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_validation_results",
        "description": "Get validation reports for a project - compliance scores, passed/warning/error rule results.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
                "boq_id": {
                    "type": "string",
                    "description": "UUID of a BOQ - resolves the owning project when project_id is not known.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_risk_register",
        "description": "Get risk register for a project - risk items with probability, impact, score, mitigation, and summary stats.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
                "boq_id": {
                    "type": "string",
                    "description": "UUID of a BOQ - resolves the owning project when project_id is not known.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "search_cwicr_database",
        "description": (
            "Search the construction cost corpus by keyword - operator prices, "
            "confirmed rulings, won-tender harvests and the CWICR import, all in "
            "one table. Descriptions are Bulgarian: query in Bulgarian for best "
            "recall (e.g. 'изкоп', 'монтаж на дограма'); common English terms "
            "(concrete, formwork, rebar, excavation) also work via synonyms. "
            "Returns matching cost items with codes, descriptions, units, and rates."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query, preferably Bulgarian (e.g. 'изкоп', 'бетон', 'армировка')",
                },
                "region": {
                    "type": "string",
                    "description": "Optional region filter (e.g. 'DE_BERLIN', 'UK_LONDON')",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "suggest_norm",
        "description": (
            "Suggest production norms (шифър) from the УСН norm library for a "
            "described construction work. Deterministic scoring over the norm "
            "book - never LLM guessing - so candidates come ranked with scores "
            "and unit compatibility for a person to review. Query in Bulgarian "
            "for best recall (e.g. 'Изкоп за окопи и дренажи', 'монтаж на врата')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Work description, preferably Bulgarian (e.g. 'Изкоп за окопи', 'зидария от тухли')",
                },
                "unit": {
                    "type": "string",
                    "description": "Optional unit hint to rank compatible norms first (e.g. 'м3', 'м2', 'бр')",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "match_prices",
        "description": (
            "Run the deterministic price matcher on a work line - the same "
            "engine the BOQ cost-match uses - and return the closest corpus "
            "candidates ranked by score (the '10 closest possible', not one "
            "supposedly perfect pick). Query in Bulgarian for best recall."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Work description, preferably Bulgarian",
                },
                "unit": {
                    "type": "string",
                    "description": "Optional unit hint (e.g. 'м3', 'м2', 'бр')",
                },
                "top_k": {
                    "type": "integer",
                    "description": "How many candidates to return (default 10, max 20)",
                },
                "verify": {
                    "type": "boolean",
                    "description": "Run the deterministic pool audit (material/spec leak check) on the result - default true. Always report its verdict.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "norm_analysis",
        "description": (
            "Explode a production norm (шифър/jifwr, e.g. from suggest_norm) "
            "into its recipe - labor, materials, mechanization - with each "
            "component priced from the corpus where a mapping exists and "
            "flagged where it does not. This is the себестойност build-up the "
            "norm drawer applies; nothing is written."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "jifwr": {
                    "type": "string",
                    "description": "The norm code (шифър), e.g. '8101510208' or 'G00002485'",
                },
                "unit": {
                    "type": "string",
                    "description": "Optional target unit to rescale the recipe onto (e.g. 'м2')",
                },
            },
            "required": ["jifwr"],
        },
    },
    {
        "name": "find_precedents",
        "description": (
            "Find the closest firm-analysis (анализ) documents for a work "
            "line - observed recipes from won/filed tenders, independent of "
            "the norm book. Query in Bulgarian for best recall."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Work description, preferably Bulgarian",
                },
                "unit": {
                    "type": "string",
                    "description": "Optional unit hint (e.g. 'м3', 'м2', 'бр')",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "synthesize_norm",
        "description": (
            "Compose a DRAFT norm for a work line the УСН library cannot "
            "answer (use when suggest_norm finds nothing compatible). The "
            "draft is assembled from real evidence only - an observed "
            "won-tender анализ recipe when one matches, else the nearest "
            "norm's recipe as adapted structure - plus the СЕК норма-време "
            "range bounding the labor rows. Read-only: the draft is a "
            "reviewable suggestion with provenance tags; an operator "
            "confirms/edits it in the position's norm draft before it ever "
            "becomes a real norm. Query in Bulgarian for best recall."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Work description, preferably Bulgarian",
                },
                "unit": {
                    "type": "string",
                    "description": "Optional unit hint (e.g. 'м3', 'м2', 'бр')",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "describe_corpus",
        "description": (
            "Describe the cost knowledge available to this assistant: corpus "
            "row counts by source family, norm-library book/task counts, and "
            "the matching methods it can call. Use when the user asks what "
            "data or machinery exists."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_cost_model",
        "description": "Get cost model/summary for a project - direct cost, markups, grand total from a BOQ. When a project has several BOQs the most recently updated is used unless boq_id selects another.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
                "boq_id": {
                    "type": "string",
                    "description": "Optional UUID of a specific BOQ.",
                },
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "compare_projects",
        "description": "Compare key metrics (budget, contract value, status, risk exposure) across multiple projects.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of project UUIDs to compare",
                },
            },
            "required": ["project_ids"],
        },
    },
    {
        "name": "run_validation",
        "description": (
            "Run the validation engine on a project's BOQ RIGHT NOW and return the "
            "fresh report including every flagged (non-passing) rule result - "
            "flagged positions are readable from the response findings. This "
            "actually executes the run; no UI visit needed."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
                "boq_id": {
                    "type": "string",
                    "description": "Optional BOQ UUID - defaults to the project's most recent BOQ",
                },
                "rule_sets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Rule set names, e.g. ['boq_quality'] (default)",
                },
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "suggest_prices",
        "description": (
            "Score the 10 closest advisory price candidates for EVERY unpriced "
            "work line of a project's BOQ in one batch - corpus matches plus "
            "won-tender анализи, persisted to metadata.price_suggestion. This "
            "is advisory evidence only: no rate is written; the operator "
            "applies each pick through the normal position update path."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "UUID of the project",
                },
                "boq_id": {
                    "type": "string",
                    "description": "Optional BOQ UUID - defaults to the project's most recent BOQ",
                },
            },
            "required": [],
        },
    },
    {
        "name": "list_unpriced_positions",
        "description": (
            "Enumerate the UNPRICED leaf lines of a BOQ server-side - id, "
            "ordinal, description, unit, quantity and whether a stored "
            "price_suggestion exists. Reports 'X of Y' counts and pages via "
            "offset/next_offset, so a 3,000-line bill never floods context. "
            "USE THIS before pricing a bill: it answers 'which lines still "
            "need a price' without dumping the whole КСС."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID - defaults to the project's most recent BOQ"},
                "line_filter": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional ordinals or position_ids to restrict the set",
                },
                "limit": {"type": "integer", "description": "Max rows (default 150, max 500)"},
                "offset": {"type": "integer", "description": "Skip this many unpriced lines (pagination)"},
            },
            "required": [],
        },
    },
    {
        "name": "get_price_suggestions",
        "description": (
            "Batch read of the stored metadata.price_suggestion on a bill's "
            "lines: voter count, canonized median, voter-rate spread %, pool "
            "verification verdict (clean|suspect|empty) and identity-twin "
            "presence. Filters (min_voters, verdict, max_spread_pct) apply "
            "server-side; results page via offset. This is a READ of what "
            "suggest_prices stored - run that first on an unsuggested bill."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID"},
                "line_filter": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional ordinals or position_ids to restrict the set",
                },
                "min_voters": {"type": "integer", "description": "Keep lines with at least this many median voters (default 0)"},
                "verdict": {"type": "string", "description": "Keep lines with this pool verdict (clean|suspect|empty)"},
                "max_spread_pct": {"type": "number", "description": "Keep lines whose voter rate spread <= this % (e.g. 25)"},
                "limit": {"type": "integer", "description": "Max rows (default 100, max 300)"},
                "offset": {"type": "integer", "description": "Skip this many matching lines (pagination)"},
            },
            "required": [],
        },
    },
    {
        "name": "propose_pricing_for_lines",
        "description": (
            "Create ONE proposal card per eligible unpriced line, all sharing "
            "one batch_id - the auto-apply lane. Eligibility is the clean "
            "subset only: stored suggestion verdict=='clean', >=3 median "
            "voters OR a single identity-twin (carded at its own rate), "
            "voter spread <=1.25x, every voter in the line's own unit, and "
            "the line's work signs to a known object family. Lines worth "
            ">5% of the bill total are still carded, flagged "
            "requires_attention. NOTHING is priced by this tool - each card "
            "applies through the normal position-update gates when a person "
            "confirms it. Run suggest_prices first so suggestions exist."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID"},
                "line_filter": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional ordinals or position_ids to restrict the set",
                },
            },
            "required": [],
        },
    },
    {
        "name": "pricing_cards_for_lines",
        "description": (
            "Informational per-line pricing cards (renderer pricing_card): "
            "ordinal, description, unit, quantity, canonized median, voter "
            "count, offer provenance (which corpus codes voted + newest/"
            "oldest observation date) and a veto summary. EVIDENCE ONLY - no "
            "commit path. Use for 'покажи цените/доказателствата' when the "
            "operator wants to review before any apply."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID"},
                "line_filter": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional ordinals or position_ids to restrict the set",
                },
                "limit": {"type": "integer", "description": "Max cards (default 100, max 300)"},
                "offset": {"type": "integer", "description": "Skip this many cards (pagination)"},
            },
            "required": [],
        },
    },
    {
        "name": "explain_price_match",
        "description": (
            "Deterministic decision trace of the price matcher for ONE line: "
            "every recalled corpus row with its per-gate pass/veto stages "
            "and literal evidence strings, the pool stats, the observed-"
            "median rule (odd_middle|die_pick|trimmed) and the query's "
            "signature/expansions. Pass position_id for a bill line, or "
            "query+unit for an ad-hoc text. USE THIS for 'защо не намери "
            "цена', 'investigate candidates', 'why was this row vetoed'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "position_id": {"type": "string", "description": "UUID of the bill line to trace"},
                "boq_id": {"type": "string", "description": "Bill UUID - traces 'ordinal' if given, else the first unpriced line"},
                "ordinal": {"type": "string", "description": "Line ordinal inside 'boq_id' (e.g. '403')"},
                "query": {"type": "string", "description": "Ad-hoc work description to trace (Bulgarian)"},
                "unit": {"type": "string", "description": "Unit hint for the ad-hoc query (e.g. 'м3', 'бр')"},
            },
            "required": [],
        },
    },
    # Changes are not tools of this list. The ``propose_*`` tools come from
    # ``app.modules.erp_chat.actions.registry`` and store a proposal the person
    # applies; the chat service offers them next to these read tools.
    # propose_pricing_for_lines above lives in this list on purpose: it is a
    # batch wrapper around the same proposal cards - it writes pending
    # ChatAction rows and nothing else, like every other proposal tool.
    # ── Semantic memory tools (vector-backed) ─────────────────────────────
    #
    # These tools let the AI query the cross-module vector store via the
    # unified semantic search layer (``app.modules.search.service``).  Each
    # tool returns a structured list of hits the AI can quote / reason
    # about, and the chat panel renders them as compact result cards.
    {
        "name": "search_boq_positions",
        "description": (
            "Semantic search across BOQ positions - finds positions by meaning, "
            "not exact match.  Use for queries like 'concrete walls 240mm', "
            "'reinforcement Ø12 in slabs', 'waterproofing membrane'.  Optionally "
            "scope to a single project."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_documents",
        "description": (
            "Semantic search across project documents (drawings, specs, RFIs, "
            "submittals).  Use for queries like 'foundation rebar layout', "
            "'fire rating spec for partition walls', 'RFI about delivery delay'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_tasks",
        "description": (
            "Semantic search across project tasks / issues / defects.  Use for "
            "queries like 'water leak in basement', 'incomplete fire stopping', "
            "'open punch list items about doors'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_risks",
        "description": (
            "Semantic search across the risk register - including mitigation "
            "strategies and contingency plans.  KEY USE CASE: lessons-learned "
            "reuse across projects.  Query examples: 'soil instability south "
            "retaining wall', 'supplier bankruptcy concrete delivery'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {
                    "type": "string",
                    "description": (
                        "Optional project UUID filter.  Omit to search ACROSS all "
                        "projects - usually what you want for lessons learned."
                    ),
                },
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_bim_elements",
        "description": (
            "Semantic search across BIM elements (Walls, Columns, Doors, MEP "
            "fixtures, …) by name, type, category, discipline, storey and "
            "material.  Use for 'load-bearing concrete walls on level 02', "
            "'exterior glazing units', 'fire-rated doors in stair core'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_rfis",
        "description": (
            "Semantic search across RFIs (Requests for Information) - finds "
            "RFIs by meaning across subject, question and official response.  "
            "Use for 'structural rebar clash on level 2', 'delivery delay for "
            "curtain wall', 'fire rating query for partition'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_submittals",
        "description": (
            "Semantic search across submittals (shop drawings, product data, "
            "samples, certificates) by title, spec section and type.  Use for "
            "'concrete mix design', 'fire-rated door shop drawings', "
            "'waterproofing membrane product data'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_correspondence",
        "description": (
            "Semantic search across project correspondence (letters, emails, "
            "notices) by subject, direction, type and notes.  Use for 'notice "
            "of delay', 'claim for extension of time', 'instruction to proceed'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "limit": {"type": "integer", "description": "Max hits (1..20)", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_anything",
        "description": (
            "Cross-collection semantic search - fans out to BOQ, documents, "
            "tasks, risks, BIM elements, RFIs, submittals and correspondence "
            "at once and merges the results.  Use this when the user asks an "
            "open-ended question and you don't know which module the answer "
            "lives in (e.g. 'tell me everything about the basement "
            "waterproofing scope')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text search query"},
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional whitelist of module short names: 'boq', "
                        "'documents', 'tasks', 'risks', 'bim'.  Omit to search "
                        "all collections."
                    ),
                },
                "limit": {"type": "integer", "description": "Max final hits (1..50)", "default": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "analyze_boq_coverage",
        "description": (
            "ДЕТЕРМИНИСТИЧЕН анализ на пълнотата на КСС - the FULL bill, never a "
            "page. Classifies every leaf position into the 12 canonical Bulgarian "
            "СМР phases (подготвителни, демонтажни, земни, конструкции, зидария, "
            "покрив/ХИ, фасада/дограма, ВиК, електро/СС, ОВК, довършителни, "
            "вертикална планировка), reports per-phase line counts / EUR / priced "
            "share, and lists the packages that are MISSING or under-represented "
            "for the bill's evident project type. USE THIS for 'проверка на "
            "пълнотата', 'gap analysis', 'липсващи специалности/пакети', 'какво "
            "липсва в КСС' - it answers in one shot what get_boq_items cannot."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID when the project has several bills"},
            },
            "required": [],
        },
    },
    {
        "name": "audit_boq_units",
        "description": (
            "Audit every leaf KCC line's unit appropriateness - deterministic, "
            "whole bill. Flags: leaf rows with no unit, zero/negative quantity, "
            "бр-priced measurable work (excavation/concrete/masonry/plaster in "
            "pieces instead of м3/м2/м), and unit-family mismatches against the "
            "line's classified СМР phase (e.g. тръби not in м, настилки not in "
            "м2, изкоп not in м3). USE THIS for 'check all units', 'правилни ли "
            "са мерните единици'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID"},
                "limit": {"type": "integer", "description": "Max flagged rows to return (default 200)"},
            },
            "required": [],
        },
    },
    {
        "name": "audit_boq_prices",
        "description": (
            "Confirm committed KCC prices against the corpus canon - for every "
            "priced leaf line, computes the canonized median of identical-"
            "description corpus candidates (trimmed: drop min/max when >=5) and "
            "flags lines whose committed unit_rate diverges beyond the "
            "threshold. Per the pricing doctrine the median of canonized "
            "candidates is the reference - this tool VERIFIES, it never writes; "
            "fixes go through propose_boq_update_position cards the operator "
            "confirms. USE THIS for 'потвърди медианните цени', 'провери "
            "цените', 'price sanity check'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID"},
                "max_divergence_pct": {
                    "type": "number",
                    "description": "Flag lines diverging more than this % from the canonized median (default 25)",
                },
                "limit": {"type": "integer", "description": "Max flagged rows (default 200)"},
            },
            "required": [],
        },
    },
    {
        "name": "audit_boq_descriptions",
        "description": (
            "Audit KCC line descriptions - deterministic, whole bill. Flags: "
            "empty or stub descriptions (<10 chars), placeholder text, leaf rows "
            "that look like structural headers (ALL-CAPS trade titles with a "
            "price), and identical descriptions carrying DIFFERENT prices "
            "(canon preserves them but the operator should review). USE THIS "
            "for 'провери описанията', 'description quality'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID"},
                "limit": {"type": "integer", "description": "Max flagged rows (default 200)"},
            },
            "required": [],
        },
    },
    {
        "name": "resolve_project",
        "description": (
            "Resolve a project by NAME, code or UUID-fragment to its real id. "
            "CALL THIS FIRST whenever the user names a project instead of "
            "pasting a UUID - ids from older sessions may be stale. Returns "
            "the accessible candidates; never guess an id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Project name, code or UUID fragment"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_position",
        "description": (
            "Read ONE BOQ line exactly - by position_id, or by ordinal inside a "
            "project (optionally boq_id). Use to verify a single position "
            "instead of paging get_boq_items."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "position_id": {"type": "string", "description": "Position UUID"},
                "ordinal": {"type": "string", "description": "Position number as printed in the bill ('3', '12.4', 'A.LL.3'). Leaves are numbered globally or inside sections - a not-found answer returns the bill's actual scheme; a section ordinal returns its leaf range."},
                "project_id": {"type": "string", "description": "Project UUID (required with ordinal)"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID"},
            },
            "required": [],
        },
    },
    {
        "name": "list_pending_actions",
        "description": (
            "List proposal cards awaiting a person (status proposed/failed), "
            "optionally filtered to a project. The apply-feed: check whether "
            "the operator applied, rejected or left pending your earlier cards."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Optional project UUID filter"},
                "status": {"type": "string", "description": "Optional status filter (proposed|failed|applied|rejected|reverted)"},
                "limit": {"type": "integer", "description": "Max rows (default 25)"},
            },
            "required": [],
        },
    },
    {
        "name": "get_action_status",
        "description": (
            "Did the operator apply, reject or revert a specific proposal "
            "card? Returns status, decided_at, applied entity and any error."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action_id": {"type": "string", "description": "ChatAction UUID"},
            },
            "required": ["action_id"],
        },
    },
    {
        "name": "index_health",
        "description": (
            "Semantic-search index coverage: per-collection vector counts vs "
            "table rows. Call BEFORE trusting a zero-hit semantic search - an "
            "unindexed collection returns nothing and looks like 'no matches'."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "recent_boq_changes",
        "description": (
            "What changed in a project's bills recently - the changelog. "
            "Answers 'what changed since yesterday' from oe_boq_activity_log: "
            "edits, applies, imports, rate changes with before/after."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "Optional BOQ UUID filter"},
                "hours": {"type": "number", "description": "Lookback window in hours (default 72)"},
                "limit": {"type": "integer", "description": "Max rows (default 50)"},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "project_health",
        "description": (
            "One-call project composite: BOQ priced coverage, open risks, "
            "schedule staleness, pending proposals, latest validation score, "
            "and computed health flags. Use for 'how is the project', tender "
            "readiness checks, or before deep-diving into one module."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "UUID of a BOQ - resolves the owning project when project_id is not known."},
            },
            "required": [],
        },
    },
    {
        "name": "web_search",
        "description": (
            "Search the live web (Bulgarian-aware backends). Advisory: returns "
            "titles/URLs/snippets for the model to reason over - NOT corpus "
            "evidence, never auto-priced. Use for market checks, supplier "
            "prices, regulations, and ANY topic outside the ERP."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query (Bulgarian works best for BG topics)"},
                "limit": {"type": "integer", "description": "Max results (default 6)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch_url",
        "description": (
            "Read one web page's visible text (hard-capped). Use after "
            "web_search to open a promising result, or when the user pastes a "
            "URL to discuss."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "http(s) URL to read"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "linear_schedule",
        "description": (
            "The Bulgarian Линеен график СМР for a project: the 12 canonical "
            "СМР phases, statutory milestone events (Акт обр. 2 → 14 → 12 → 15), "
            "crew/duration per activity, and time-phased analytics (peak "
            "workers, ч.ч., calendar/working days). Use for schedule review, "
            "phase-order questions and tender-program discussions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project"},
                "boq_id": {"type": "string", "description": "UUID of a BOQ - resolves the owning project when project_id is not known."},
            },
            "required": [],
        },
    },
    {
        "name": "memory",
        "description": (
            "Durable memory across sessions. action=retain: store an "
            "observation (content + optional project_id + kind: "
            "preference|correction|fact|note). action=recall: search your "
            "memories (query + optional project_id). action=forget: delete by "
            "memory_id. Retain durable things - operator preferences, project "
            "quirks, corrections. NEVER secrets, API keys, or raw prices "
            "(evidence lives in the corpus, not here)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "retain | recall | forget (default recall)"},
                "content": {"type": "string", "description": "The observation to store (retain only)"},
                "kind": {"type": "string", "description": "preference | correction | fact | note"},
                "query": {"type": "string", "description": "Search text (recall only)"},
                "project_id": {"type": "string", "description": "Scope to a project"},
                "memory_id": {"type": "integer", "description": "Id to delete (forget only)"},
                "limit": {"type": "integer", "description": "Max memories returned (default 10)"},
            },
            "required": [],
        },
    },
    {
        "name": "inspect_eop_tender",
        "description": (
            "Pull and read all tender requirement documents (.doc, .docx, .xlsx, .pdf, "
            "gabrules.xlsx) for a CAIS EOP Tender ID (e.g. '610421' or 'T610421') and "
            "extract every win/lose rule: budget cap (прогнозна стойност без ДДС), "
            "contingency % (непредвидени разходи), pricing ceilings (ДРТ %, ДРМ %, ДСР %, "
            "Печалба %, часова ставка), schedule limits (макс. календарни дни, % за "
            "неблагоприятни атмосферни условия, Акт 2/2а -> Акт 15, задължителен ИТР състав: "
            "Технически ръководител, Експерт по контрол на качеството, ДЛБЗ), ПУСО waste "
            "targets, МЕТОДИКА ЗА КОМПЛЕКСНА ОЦЕНКА bonus sections (+30 т.), and automatic "
            "disqualification traps."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {
                    "type": "string",
                    "description": "CAIS EOP Tender ID or code (e.g. '610421', 'T610421')",
                },
                "search_roots": {
                    "type": "string",
                    "description": "Optional pathsep-joined dirs searched for the tender's document tree (defaults to this checkout's tenderops/data; EOP_SEARCH_ROOTS env overrides)",
                },
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "read_eop_tender_document",
        "description": (
            "Read and search the full text of any PDF/DOC document inside a CAIS EOP tender dossier "
            "(e.g. 'Указания.pdf', 'Техническа спецификация.pdf', 'Проект на договор.pdf') for a given "
            "tender_id (e.g. '578099' or '610421'). Returns verbatim excerpts matching a section or keyword."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID (e.g. '578099', '610421')"},
                "doc_query": {"type": "string", "description": "Optional filename or docId filter (e.g. 'указания', 'специфик', 'договор')"},
                "section_or_keyword": {"type": "string", "description": "Optional section heading, article ('Чл. 4'), or keyword to search for verbatim"},
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "browse_norm_library",
        "description": (
            "Browse the 60 canonical УСН / ТНС / СЕК norm books, printed group headings "
            "(oe_norm_kom shif tree), and all dimensional/soil-category variants of a norm "
            "family (e.g. '0202010100'). Use to verify whether a construction work exists "
            "in the СЕК/УСН books (canonical_sek_norm) or is outside the СЕК books and "
            "must be priced via an In-House Company Analysis (Фирмен анализ)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "book_id": {"type": "integer", "description": "Optional book_id (1..60) to list headings/norms inside that book"},
                "prefix": {"type": "string", "description": "Optional jifwr/shif prefix (e.g. '02020101') to inspect all variants in that family"},
                "query": {"type": "string", "description": "Optional Bulgarian search keyword across books and headings"},
            },
            "required": [],
        },
    },
    {
        "name": "generate_eop_tender_package",
        "description": (
            "Adapt a BOQ to an EOP tender's extracted rules, generate the 5 separate "
            "municipal submission files (КСС.xlsx, анализни_цени.xlsx, Линеен календарен график.xlsx, "
            "Диаграма на работната ръка.xlsx, диаграма на механизацията.xlsx), and run the "
            "10-point ZOP Government Commission Disqualification Gate."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "boq_id": {"type": "string", "description": "UUID of the BOQ"},
                "tender_id": {"type": "string", "description": "Optional EOP Tender ID (e.g. '610421' or 'T610421')"},
                "top_up_amount": {"type": "number", "description": "Optional EUR amount to distribute across Top-N highest-valued positions"},
                "duration_days": {"type": "integer", "description": "Offered term in calendar days. Omit to use the term stated in the tender documents, or - when they state none - the term computed from the quantities, norms and crews."},
                "output_dir": {"type": "string", "description": "Optional output directory path"},
                "search_roots": {"type": "string", "description": "Optional pathsep-joined dirs to search for the tender's document tree (defaults to this checkout's tenderops/data)"},
            },
            "required": ["boq_id"],
        },
    },
    {
        "name": "pull_eop_dossier",
        "description": (
            "Download the FULL tender dossier from CAIS EOP into the persistent dossier store: "
            "every document (any extension — .pdf/.doc/.docx/.xlsx/.xls/.7z/.zip), unpacked archives, "
            "extracted text per file, and a manifest recording every success and failure. "
            "Call this FIRST for any tender id — after it, read_eop_tender_document can read "
            "every document including .doc Указания/Техническа спецификация/Договор and the "
            "contents of the approved-project .7z archive."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID (e.g. '610421', 'T610421')"},
                "force": {"type": "boolean", "description": "Re-download everything even if a dossier exists"},
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "pull_eop_offers",
        "description": (
            "FIRST tool for 'оцени офертите', 'сравни кандидатите/офертите', 'анализ на "
            "подадените оферти', evaluate/compare/analyze the SUBMITTED bids of THIS tender. "
            "Downloads the PUBLIC submitted offers (подадените оферти) for an EOP tender from CAIS: "
            "each bidder's price-offer ZIP is fetched via its signed URL, extracted, and its text "
            "indexed into the dossier store as offer_*.txt — read_eop_tender_document can then read "
            "every bidder's ценово предложение/КСС. Returns a manifest with bidder names, prices, "
            "and per-offer file status. Call this when the task is to evaluate or compare the actual "
            "submitted bids — search_tender_history only covers already-harvested tenders."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID (e.g. '610421', 'T610421')"},
                "force": {"type": "boolean", "description": "Re-download offers even if already pulled"},
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "evaluate_bid_offers",
        "description": (
            "Deterministic bid-quality evaluation for THIS tender's submitted offers — call AFTER "
            "pull_eop_offers. Reads every bidder's extracted offer texts and returns per-bidder "
            "doc-type coverage (ценово предложение/анализи/КСС/линеен/ръка/механизация/техническо), "
            "whether the stated price appears inside the bid's own documents, % of the budget cap, "
            "price ranking and red flags. This is the evidence base for 'оцени офертите/сравни "
            "кандидатите' — narrate it, then use read_eop_tender_document for deep dives."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID (e.g. '610421', 'T610421')"},
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "evaluate_tender_offers",
        "description": (
            "Deep quantitative bid evaluation — the 'Оценка на офертите' workbook as data. "
            "For every submitted offer: selects the PRICED КСС workbook (rate-carrying rows, "
            "never filename), aligns each bidder row onto the tender's reference bill by folded "
            "name+unit+section, then computes per-position median/min/max/spread, per-offer KSS "
            "sums and ranking, QTY CHANGED / ARITH / MISSING ROW flags, near-identical-rate "
            "correlation between bidder pairs, doc-type coverage and analysis coverage. "
            "It also returns, ready to narrate: `low_price_test` (art.72 - each offer against the mean "
            "of the OTHER offers), `declared_rule` (declared price as a multiple of the КСС sum, read "
            "from the offers), `compliance` (per offer: price offer, КСС n/N, analyses, schedule, labour "
            "and machinery diagrams, signed files - from every file in the offer), `analyses`, "
            "`findings` (statement, evidence, legal basis, status ФЛАГ / ПОТВЪРДЕНО / НЕПРОВЕРЕНО), "
            "`scoring` (per offer; '?' = cannot be verified from the files, NOT 'missing') and "
            "`requirements`. With out_xlsx it writes the nine-sheet workbook РЕЗЮМЕ, КЛАСИРАНЕ, "
            "СЪОТВЕТСТВИЕ, ЦЕНОВА МАТРИЦА, АНОМАЛИИ, АНАЛИЗИ, НАХОДКИ, ОЦЕНКА, ИЗИСКВАНИЯ. "
            "When the dossier has no separate copy of the buyer's bill the reference is built from "
            "the offers' own priced bills (`reference.source` = 'consensus'). "
            "Deterministic substrate — narrate it, never add a finding it does not contain. "
            "Call AFTER pull_eop_offers (tender_id) or against a local directory with one "
            "subdir per offer (offers_dir)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID — offers read from the pulled dossier (offers.json)"},
                "offers_dir": {"type": "string", "description": "Alternative: local directory containing one subdir per offer (reference КСС auto-detected in _tender_docs)"},
                "ref_kss": {"type": "string", "description": "Optional explicit path to the reference КСС xlsx (auto-detected otherwise)"},
                "out_xlsx": {"type": "boolean", "description": "Also write the evaluation workbook to <root>/_analysis/"},
                "collusion_min_hits": {"type": "integer", "description": "Min near-identical-rate coincidences before a bidder pair flags (default 3)"},
            },
            "required": [],
        },
    },
    {
        "name": "search_tender_history",
        "description": (
            "Search the harvested history of real submitted offers (eop_dump corpus, ~2.7 GB): "
            "past tenders, bidder names, and the actual files bidders submitted (ценови предложения, "
            "анализи, КСС оферти). Use it to compare approaches, find what winners submitted on "
            "similar tenders, or locate precedent analyses for фирмен анализ."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional Bulgarian keyword(s) matched against bidder names, tender/doc ids and file names (e.g. 'анализи', 'ценово', bidder name)"},
            },
            "required": [],
        },
    },
    {
        "name": "tender_requirements_checklist",
        "description": (
            "Deterministic 'what must X contain' audit sheet per tender document type: "
            "kss (Образец 2.1), analizi (анализи на единичните цени), lineen (линеен график), "
            "rabotna_raka (диаграма на работната ръка), mehanizacia (диаграма на механизацията), "
            "tehnichesko (техническо предложение / концепция). Returns the mandatory contents "
            "and the disqualification trap for each — audit any document against it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "doc_type": {"type": "string", "description": "Doc type key or Bulgarian name (e.g. 'kss', 'анализи', 'линеен', 'техническо'); empty returns all"},
            },
            "required": [],
        },
    },
    {
        "name": "tender_note",
        "description": (
            "Persistent consultant notebook per tender — survives sessions, lives next to the "
            "pulled dossier. op=read returns the notebook, op=append adds a timestamped entry "
            "(findings, extracted rules, operator decisions, weak points), op=list shows which "
            "tenders have notebooks. Use it so knowledge about a tender never dies with the chat."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID"},
                "op": {"type": "string", "description": "read | append | list (default read)"},
                "text": {"type": "string", "description": "Entry text for op=append (Bulgarian)"},
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "market_intel",
        "description": (
            "Public procurement market intelligence (obshtestveniporachki.bg dataset, no auth): "
            "who wins Bulgarian public contracts, from whom, for how much. actions: "
            "top_buyers | top_suppliers (per year, total_value BGN) | contracts (BigContract — "
            "filter by contracting_authority, supplier, supplier_eik, buyer_eik, year, region, "
            "sector, procedure, municipality, eop_id, ted_reference) | ted_notices (TED award "
            "notices with winners + CPV codes) | facts (year×procedure×sector aggregates) | "
            "entity_history (every contract a supplier won + total). Use it for competitor "
            "analysis, realistic price checks, and buyer history before bidding."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "top_buyers | top_suppliers | contracts | ted_notices | facts | entity_history",
                },
                "filters": {"type": "object", "description": "Field filters as query params, e.g. {\"contracting_authority\": \"ОБЩИНА ГАБРОВО\", \"year\": \"2025\"}"},
                "year": {"type": "string", "description": "Shortcut for filters.year"},
                "limit": {"type": "integer", "description": "Max rows (default 25, up to 500)"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "evaluate_tender_package",
        "description": (
            "Audit OUR OWN generated tender package on disk "
            "(КСС.xlsx, анализни_цени.xlsx, Линеен календарен график.xlsx, "
            "Диаграма на работната ръка.xlsx, диаграма на механизацията.xlsx) through the "
            "9-point Commission Disqualification Gate — WITHOUT regenerating it. ONLY for a "
            "package produced by generate_eop_tender_package — NOT for submitted competitor "
            "bids/offers (use pull_eop_offers for those). Use this "
            "to examine and consult on a package: every check is reported with what passed, "
            "what failed, and why it is dangerous in front of the commission. When tender_id "
            "is given, the tender's own extracted rules (ceilings, max days, budget cap) are "
            "applied. Also reports advisory signals: СЕК-vs-Фирмен-анализ split and thin "
            "generic-fallback analyses that deserve stronger recipes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "output_dir": {"type": "string", "description": "Explicit path to the package directory (contains the 5 .xlsx). Wins over boq_id reconstruction."},
                "boq_id": {"type": "string", "description": "UUID of the BOQ — resolves the standard exports dir <tender>_<boq8>"},
                "tender_id": {"type": "string", "description": "Optional EOP Tender ID — the package is evaluated against THIS tender's rules"},
                "duration_days": {"type": "integer", "description": "Expected contract duration; defaults to the tender's recommended days or the width found in the file"},
                "search_roots": {"type": "string", "description": "Optional pathsep-joined dirs to search for the tender's document tree (defaults to this checkout's tenderops/data)"},
            },
            "required": [],
        },
    },
    {
        "name": "eop_dossier_status",
        "description": (
            "State of an already-pulled EOP tender dossier: per-document file status/bytes, "
            "extracted-text counts, and gaps (failed files, meta fields never established, "
            "manifest vs disk mismatches). READ-ONLY on the dossier store — never re-pulls "
            "(use pull_eop_dossier first). Use it to check completeness before reading docs "
            "or building the project card."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID (e.g. '610421', 'T610421')"},
                "include_tender_rules": {"type": "boolean", "description": "Also run the deterministic rule scan (ceilings, days, cap) from the pulled docs"},
                "search_roots": {"type": "string", "description": "Optional pathsep-joined dirs to search for the tender's document tree (defaults to this checkout's tenderops/data)"},
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "eop_project_card",
        "description": (
            "Build the structured project card for an already-pulled tender dossier: identity "
            "(buyer, EIK, procedure number, CAIS link), finances (estimated value, guarantees), "
            "deadlines, pricing ceilings (ДРТ/ДРМ/ДСР/Печалба), evaluation (КО formula), ИТР, ПУСО, "
            "КСС files, dossier manifest and disqualification traps. Facts come only from the "
            "documents — unknowns are 'не е установено'. Persists project_card.md next to the "
            "dossier and a project_card memory. When no project matches, also creates a pending "
            "propose_create_project card — the project is NOT created until a person applies it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_id": {"type": "string", "description": "CAIS EOP Tender ID (e.g. '610421')"},
                "project_id": {"type": "string", "description": "Optional project UUID for memory/proposal context"},
                "search_roots": {"type": "string", "description": "Optional pathsep-joined dirs to search for the tender's document tree"},
            },
            "required": ["tender_id"],
        },
    },
    {
        "name": "audit_boq_language",
        "description": (
            "Deterministic Bulgarian spelling/punctuation audit of every BOQ leaf description: "
            "double spaces, edge whitespace, mixed-script tokens (Latin letters inside Cyrillic "
            "words), repeated words, unmatched brackets/quotes, dangling terminators (,;:), "
            "measurement abbreviations spelled two ways across the bill (м2 vs м² vs m2), and "
            "term-variant collisions (same word two spellings). Every flag carries the literal "
            "span it fired on; nothing is rewritten."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project (omit when boq_id is given)"},
                "boq_id": {"type": "string", "description": "BOQ UUID — resolves the project itself"},
                "limit": {"type": "integer", "description": "Max flagged rows (default 300)"},
            },
            "required": [],
        },
    },
    {
        "name": "audit_boq_math",
        "description": (
            "Arithmetic audit of a BOQ: quantity × unit rate vs line total (drift over tolerance), "
            "rate/total inconsistencies, zero-quantity priced lines, negative values, duplicate "
            "ordinals, section totals vs sum of their children, and the computed grand total. "
            "Every flag carries the literal numbers."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project (omit when boq_id is given)"},
                "boq_id": {"type": "string", "description": "BOQ UUID"},
                "tolerance": {"type": "number", "description": "Allowed absolute drift in the line/section totals (default 0.01)"},
                "limit": {"type": "integer", "description": "Max flagged rows (default 300)"},
            },
            "required": [],
        },
    },
    {
        "name": "audit_boq_norms",
        "description": (
            "Per-line norm provenance for a BOQ: genuine СЕК/УСН norm reference (jifwr resolved in "
            "oe_norm_task with library origin), in-house firm norm (ФА-/FA- codes, operator or "
            "synthesized origin), unverified (declared but missing from the library — "
            "'не е установено'), draft, or none. Flags priced-without-norm lines and the "
            "reverse-combo: an in-house norm justifying work the СЕК library actually covers."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project (omit when boq_id is given)"},
                "boq_id": {"type": "string", "description": "BOQ UUID"},
                "reverse_combo_limit": {"type": "integer", "description": "Max in-house lines checked against the СЕК library (default 60)"},
                "reverse_combo_threshold": {"type": "number", "description": "Min norm_candidates score to flag a library match (default 0.72)"},
            },
            "required": [],
        },
    },
    {
        "name": "tender_readiness",
        "description": (
            "One-call tender readiness verdict: runs ALL local audits (coverage, units, "
            "descriptions, prices, math, norms, language) plus the tender's extracted rules "
            "(budget cap, ceilings, max days, disqualification traps) and reports per-requirement "
            "satisfied/missing/unknown with literal evidence. Pass tender_id for the full "
            "checklist; without it only the local bill checks run."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "UUID of the project (omit when boq_id is given)"},
                "boq_id": {"type": "string", "description": "BOQ UUID"},
                "tender_id": {"type": "string", "description": "Optional EOP Tender ID — the bill is scored against THIS tender's rules"},
                "search_roots": {"type": "string", "description": "Optional pathsep-joined dirs to search for the tender's document tree"},
            },
            "required": [],
        },
    },
    {
        "name": "export_tender_zip",
        "description": (
            "Assemble the municipal submission ZIP: the 5 generated files (КСС, анализни цени, "
            "Линеен календарен график, работна ръка, механизация) + a ZOP-gate audit sheet + "
            "manifest + the tender's project card when the dossier has one. Reuses an existing "
            "package dir or generates it first (generate_eop_tender_package). Returns the ZIP "
            "path and manifest — the operator downloads it explicitly."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "boq_id": {"type": "string", "description": "UUID of the BOQ"},
                "project_id": {"type": "string", "description": "UUID of the project (omit when boq_id is given)"},
                "tender_id": {"type": "string", "description": "EOP Tender ID the package is built for (e.g. '610421')"},
                "output_dir": {"type": "string", "description": "Optional package directory (defaults to erp-data/exports/<tender>_<boq8>)"},
                "duration_days": {"type": "integer", "description": "Contract duration in calendar days"},
                "regenerate": {"type": "boolean", "description": "Rebuild the package even when the files exist"},
                "search_roots": {"type": "string", "description": "Optional pathsep-joined dirs for tender rule extraction"},
            },
            "required": ["boq_id"],
        },
    },
    {
        "name": "tender_compliance_scan",
        "description": (
            "Deterministic compliance/trap scan over an INDEXED tender in the tender_kb "
            "knowledge base (index a dossier zip/dir via POST /tender-kb/index first). "
            "Returns document-specific requirement signals — deadlines, participation/"
            "performance/warranty guarantees, price-trap wording, bid validity, penalties, "
            "VAT, advance payment, technical requirements, award criteria — each carrying "
            "claim_label='tender_specific_requirement', evidence_grade='deterministic_signal' "
            "and full source provenance (member/page/sheet/rows + excerpt). These are regex "
            "signals over the tender's own documents, NOT verified requirements and NOT legal "
            "advice — confirm against the source document before relying on them. "
            "tender_ref is the KB ref shown by tender_kb status/index (e.g. "
            "'00040-2026-0042_Цена_(OF2807960)'), which may differ from the CAIS tender id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tender_ref": {"type": "string", "description": "KB tender_ref of the indexed tender"},
                "digest": {"type": "boolean", "description": "Also run the LLM digest over the tender (default false — deterministic signals only)"},
            },
            "required": ["tender_ref"],
        },
    },
    {
        "name": "legal_article",
        "description": (
            "Deterministic exact-article lookup in the legal_kb statute store "
            "(ingest via POST /legal-kb/ingest first — currently 'zop-bg' = "
            "consolidated ЗОП from lex.bg). Returns the FULL article text plus "
            "provenance: source URL, consolidation label, retrieval time, "
            "content hash, parser version, chapter/section. This is the "
            "authoritative_requirement citation path — use it whenever a "
            "ЗОП/legal claim needs a verifiable article. Read-only; mints "
            "nothing. If the article is absent it returns "
            "claim_label='unknown_or_conflict', never a guess."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "law_key": {"type": "string", "description": "e.g. 'zop-bg'"},
                "article_no": {"type": "string", "description": "Article number, e.g. '56' or '196'"},
            },
            "required": ["law_key", "article_no"],
        },
    },
    {
        "name": "legal_lookup",
        "description": (
            "Cited legal Q&A over the legal_kb statute store (ЗОП and later "
            "laws). Returns retrieved article passages with claim_label="
            "'authoritative_requirement' and full doc provenance; with "
            "digest=true also returns an LLM synthesis explicitly labelled "
            "'professional_inference' over those citations. Use for questions "
            "like 'which ЗОП article governs X' — NEVER answer statute "
            "questions from memory when this tool exists; if it returns no "
            "sources, say unknown_or_conflict. Not legal advice."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Legal question, Bulgarian or English"},
                "law_key": {"type": "string", "description": "Optional law filter, e.g. 'zop-bg'"},
                "digest": {"type": "boolean", "description": "Include LLM synthesis over the retrieved articles (default false — sources only)"},
                "limit": {"type": "integer", "description": "Max source passages (default 8)"},
            },
            "required": ["question"],
        },
    },
]


# ── Tool handlers ────────────────────────────────────────────────────────────


async def handle_get_all_projects(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """List all projects visible to the current user.

    SECURITY: scope the listing to the *caller*. Previously this passed
    ``is_admin=True`` unconditionally, which made ``list_for_user`` drop the
    owner/member WHERE clause and leak every tenant project to any chat user.
    We now resolve the caller's real global role (same lookup as
    ``_require_project_access``) and pass their own id as ``owner_id`` so a
    non-admin only sees projects they own or are a team member of.
    """
    try:
        from app.config import get_settings
        from app.modules.projects.service import ProjectService
        from app.modules.users.repository import UserRepository

        # Resolve the caller's real admin status; never trust a hardcoded flag.
        is_admin = False
        owner_uuid: uuid.UUID | None = None
        try:
            owner_uuid = uuid.UUID(str(user_id))
        except (TypeError, ValueError):
            owner_uuid = None
        try:
            user = await UserRepository(session).get_by_id(owner_uuid) if owner_uuid else None
            is_admin = bool(user and getattr(user, "role", "") == "admin")
        except Exception:  # noqa: BLE001
            logger.exception("Role lookup failed in handle_get_all_projects")
            is_admin = False

        svc = ProjectService(session, get_settings())
        projects, total = await svc.list_projects(
            owner_id=owner_uuid,  # type: ignore[arg-type]
            is_admin=is_admin,
            limit=50,
        )
        return {
            "renderer": "projects_grid",
            "data": {
                "projects": [
                    {
                        "id": str(p.id),
                        "name": p.name,
                        "code": getattr(p, "project_code", ""),
                        "status": p.status,
                        "region": getattr(p, "region", ""),
                        "currency": getattr(p, "currency", "") or "",
                        "contract_value": float(getattr(p, "contract_value", 0) or 0),
                    }
                    for p in projects
                ],
                "total": total,
            },
            "summary": f"{total} projects found",
        }
    except Exception as exc:
        logger.exception("handle_get_all_projects failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_project_summary(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Get detailed summary for a single project."""
    try:
        pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
        await _require_project_access(session, pid, user_id)
    except ToolAuthError as exc:
        return _auth_error(str(exc))
    try:
        from app.config import get_settings
        from app.modules.projects.service import ProjectService

        svc = ProjectService(session, get_settings())
        p = await svc.get_project(pid)
        return {
            "renderer": "project_summary",
            "data": {
                "id": str(p.id),
                "name": p.name,
                "code": getattr(p, "project_code", ""),
                "status": p.status,
                "region": getattr(p, "region", ""),
                "currency": getattr(p, "currency", "") or "",
                "contract_value": float(getattr(p, "contract_value", 0) or 0),
                "budget_estimate": float(getattr(p, "budget_estimate", 0) or 0),
                "phase": getattr(p, "phase", ""),
                "project_type": getattr(p, "project_type", ""),
                "planned_start_date": str(getattr(p, "planned_start_date", "") or ""),
                "planned_end_date": str(getattr(p, "planned_end_date", "") or ""),
                "actual_start_date": str(getattr(p, "actual_start_date", "") or ""),
                "actual_end_date": str(getattr(p, "actual_end_date", "") or ""),
                "description": getattr(p, "description", "") or "",
            },
            "summary": f"Project '{p.name}' ({p.status})",
        }
    except Exception as exc:
        logger.exception("handle_get_project_summary failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


def _select_boq(boqs: list[Any], boq_id: Any) -> Any | None:
    """Pick the BOQ a tool should read.

    ``boq_id`` wins when supplied and present in the project's register;
    otherwise the most recently touched bill - the one the estimator is
    working on - is returned. Returns ``None`` when the register is empty
    or the requested id is not part of it.
    """
    if not boqs:
        return None
    if boq_id:
        wanted = str(boq_id)
        for boq in boqs:
            if str(boq.id) == wanted:
                return boq
        return None
    return max(boqs, key=lambda b: b.updated_at or b.created_at or b.id.bytes)


async def handle_get_boq_items(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Get BOQ positions for a project's BOQ."""
    try:
        from app.modules.boq.service import BOQService

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))
        svc = BOQService(session)
        boqs, total_boqs = await svc.list_boqs_for_project(pid, limit=20)
        if not boqs:
            return {
                "renderer": "boq_table",
                "data": {"positions": [], "boq_name": None},
                "summary": "No BOQs found for this project",
            }

        boq = _select_boq(boqs, args.get("boq_id"))
        if boq is None:
            return {
                "renderer": "error",
                "data": {
                    "error": "BOQ not found in this project",
                    "boqs": [{"boq_id": str(b.id), "boq_name": b.name} for b in boqs],
                },
                "summary": (
                    "Requested boq_id is not part of this project. "
                    "Available: " + ", ".join(f"'{b.name}' ({b.id})" for b in boqs)
                ),
            }
        boq_data = await svc.get_boq_with_positions(boq.id)
        all_positions = []
        for pos in boq_data.positions:
            all_positions.append(
                {
                    "id": str(pos.id),
                    "ordinal": pos.ordinal,
                    "description": pos.description or "",
                    "unit": pos.unit or "",
                    "quantity": float(pos.quantity or 0),
                    "unit_rate": float(pos.unit_rate or 0),
                    "total": float(pos.total or 0),
                    "source": getattr(pos, "source", ""),
                }
            )

        # Section/header rows are structural - never priced, never counted
        # as "unpriced work" (invariant: structural rows stay unpriced).
        work_positions = [p for p in all_positions if p["unit"] != "section"]
        total_positions = len(work_positions)
        unpriced_count = sum(1 for p in work_positions if not p["unit_rate"])
        positions = work_positions if (args.get("unpriced_only") or args.get("priced_only")) else all_positions
        if args.get("unpriced_only"):
            positions = [p for p in positions if not p["unit_rate"]]
        elif args.get("priced_only"):
            positions = [p for p in positions if p["unit_rate"]]
        offset = max(int(args.get("offset") or 0), 0)
        limit = min(max(int(args.get("limit") or 200), 1), 1000)
        positions = positions[offset : offset + limit]

        grand_total = float(boq_data.grand_total or 0)
        priced = total_positions - unpriced_count
        state = (
            "all positions unpriced (quantity-only bill)"
            if work_positions and grand_total == 0
            else (
                f"{priced} of {total_positions} work positions priced "
                f"({unpriced_count} unpriced, {len(all_positions) - total_positions} sections)"
            )
        )
        return {
            "renderer": "boq_table",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "positions": positions,
                "position_count": len(positions),
                "total_positions": total_positions,
                "unpriced_count": unpriced_count,
                "offset": offset,
                "grand_total": grand_total,
                "other_boqs": [
                    {"boq_id": str(b.id), "boq_name": b.name} for b in boqs if b.id != boq.id
                ],
            },
            "summary": (
                f"BOQ '{boq.name}': {state}, showing {len(positions)} positions"
                + (f" from offset {offset}" if offset else "")
                + f", grand total {boq_data.grand_total}"
            ),
        }
    except Exception as exc:
        logger.exception("handle_get_boq_items failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_schedule(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Get schedule/Gantt data for a project."""
    try:
        from app.modules.schedule.service import ScheduleService

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))
        svc = ScheduleService(session)
        schedules, total = await svc.list_schedules_for_project(pid, limit=5)
        if not schedules:
            return {
                "renderer": "schedule_gantt",
                "data": {"activities": []},
                "summary": "No schedules found for this project",
            }

        schedule = schedules[0]
        gantt = await svc.get_gantt_data(schedule.id)

        activities = []
        for act in gantt.activities:
            activities.append(
                {
                    "id": str(act.id),
                    "name": act.name,
                    "wbs_code": act.wbs_code,
                    "start_date": str(act.start_date) if act.start_date else "",
                    "end_date": str(act.end_date) if act.end_date else "",
                    "duration_days": act.duration_days,
                    "progress": act.progress_pct,
                    "status": act.status,
                    # Always False: GanttActivity carries no critical-path flag,
                    # because get_gantt_data never projects Activity.is_critical
                    # into the schema. The card cannot mark a critical activity
                    # until the schema carries the flag.
                    "is_critical": getattr(act, "is_critical", False),
                }
            )

        summary_data = gantt.summary
        return {
            "renderer": "schedule_gantt",
            "data": {
                "schedule_id": str(schedule.id),
                "schedule_name": schedule.name,
                "activities": activities,
                "summary": {
                    "total_activities": getattr(summary_data, "total_activities", len(activities)),
                    "completed": getattr(summary_data, "completed", 0),
                    "in_progress": getattr(summary_data, "in_progress", 0),
                    "overall_progress": getattr(summary_data, "overall_progress", 0),
                },
            },
            "summary": (f"Schedule '{schedule.name}': {len(activities)} activities"),
        }
    except Exception as exc:
        logger.exception("handle_get_schedule failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_validation_results(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Get validation reports for a project."""
    try:
        from app.modules.validation.repository import ValidationReportRepository

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))
        repo = ValidationReportRepository(session)
        reports = await repo.list_for_project(pid, limit=10)
        total = len(reports)
        if not reports:
            return {
                "renderer": "validation_dashboard",
                "data": {"reports": []},
                "summary": "No validation reports found for this project",
            }

        report_list = []
        for r in reports:
            report_list.append(
                {
                    "id": str(r.id),
                    "target_type": r.target_type,
                    "target_id": r.target_id,
                    "rule_set": r.rule_set,
                    "status": r.status,
                    "score": str(r.score) if r.score else None,
                    "total_rules": getattr(r, "total_rules", 0),
                    "passed_count": getattr(r, "passed_count", 0),
                    "warning_count": getattr(r, "warning_count", 0),
                    "error_count": getattr(r, "error_count", 0),
                    "created_at": str(r.created_at),
                }
            )

        return {
            "renderer": "validation_dashboard",
            "data": {"reports": report_list, "total": total},
            "summary": f"{total} validation report(s) found",
        }
    except Exception as exc:
        logger.exception("handle_get_validation_results failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_risk_register(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Get risk register with summary for a project."""
    try:
        from app.modules.risk.service import RiskService

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))
        svc = RiskService(session)
        risks, total = await svc.list_risks(pid, limit=50)
        summary_data = await svc.get_summary(pid)

        risk_list = []
        for r in risks:
            risk_list.append(
                {
                    "id": str(r.id),
                    "code": r.code,
                    "title": r.title,
                    "category": r.category,
                    "probability": float(r.probability) if r.probability else 0,
                    "impact_severity": r.impact_severity,
                    "risk_score": float(r.risk_score) if r.risk_score else 0,
                    "risk_tier": getattr(r, "risk_tier", ""),
                    "status": r.status,
                    "mitigation_strategy": r.mitigation_strategy or "",
                    "owner_name": getattr(r, "owner_name", ""),
                }
            )

        return {
            "renderer": "risk_register",
            "data": {
                "risks": risk_list,
                "total": total,
                "summary": summary_data,
            },
            "summary": f"{total} risks found",
        }
    except Exception as exc:
        logger.exception("handle_get_risk_register failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_search_cwicr_database(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Search the CWICR cost database."""
    try:
        from app.modules.costs.repository import CostItemRepository

        query = args.get("query") or args.get("search_query") or ""
        region = args.get("region")
        repo = CostItemRepository(session)

        # Region codes in the corpus are level-2 (e.g. 'BG_SOFIA'); a caller
        # asking for a bare country code like 'BG' means every region under
        # it. Resolve the prefix to the regions that exist rather than
        # silently returning zero rows.
        if region:
            from sqlalchemy import func, or_, select

            from app.modules.costs.models import CostItem

            region_rows = (
                await session.execute(
                    select(func.distinct(CostItem.region)).where(
                        or_(
                            CostItem.region == region,
                            CostItem.region.like(region + r"\_%", escape="\\"),
                        )
                    )
                )
            ).scalars().all()
            regions = region_rows or [region]
        else:
            regions = [None]

        items: list = []
        seen_ids: set = set()
        total = 0
        for rgn in regions:
            page, rtotal, _has_more = await repo.search(q=query, region=rgn, limit=20)
            total += rtotal or 0
            for item in page:
                if item.id not in seen_ids:
                    seen_ids.add(item.id)
                    items.append(item)
            if len(items) >= 20:
                break
        items = items[:20]

        results = []
        for item in items:
            results.append(
                {
                    "id": str(item.id),
                    "code": item.code,
                    "description": item.description or "",
                    "unit": item.unit or "",
                    "rate": str(item.rate) if item.rate else "0",
                    "source": getattr(item, "source", ""),
                    "region": getattr(item, "region", ""),
                }
            )

        return {
            "renderer": "cost_items_table",
            "data": {"items": results, "total": total, "query": query},
            "summary": f"{total} cost items found for '{query}'",
        }
    except Exception as exc:
        logger.exception("handle_search_cwicr_database failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_suggest_norm(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Rank norm-library candidates for a described work.

    Thin read surface over ``norm_candidates`` - the same deterministic
    scorer the BOQ norm drawer and ``/boqs/{id}/norm-suggestions/`` use. The
    model may quote these rows; a person still picks the norm.
    """
    try:
        from app.modules.boq.tender_package import is_modern_non_sek_item
        from app.modules.norm_expansion.gaudi_analysis import norm_candidates

        query = (args.get("query") or args.get("description") or "").strip()
        unit = (args.get("unit") or "").strip() or None
        if not query:
            return {"renderer": "error", "data": {"error": "empty query"}, "summary": "Error: empty query"}

        modern_non_sek = is_modern_non_sek_item(query)
        cands = await norm_candidates(session, query, unit, limit=10)
        best_compat_score = max(
            (float(c.get("score") or 0) for c in cands if c.get("unit_compatible") and not c.get("spec_conflicts")),
            default=0.0,
        )
        sek_class = (
            "company_analysis_required"
            if (modern_non_sek or best_compat_score < 0.72)
            else "canonical_sek_norm"
        )
        rows = []
        for c in cands:
            variants_preview = [
                f"{v['jifwr']}: {v.get('qualifier') or v.get('name', '')[:60]} ({round(float(v.get('score') or 0), 3)})"
                for v in (c.get("variants") or [])[:5]
            ]
            rows.append(
                {
                    "jifwr": c.get("jifwr"),
                    "name": c.get("name") or "",
                    "unit": c.get("unit") or "",
                    "score": round(float(c.get("score") or 0), 4),
                    "book": c.get("book_name") or "",
                    "unit_compatible": bool(c.get("unit_compatible", True)),
                    "sek_classification": sek_class,
                    "variants": variants_preview,
                }
            )
        return {
            "renderer": "generic_table",
            "data": rows,
            "summary": f"{len(rows)} norm candidates for '{query}' (classification={sek_class}, best_compat_score={best_compat_score:.4f})",
        }
    except Exception as exc:
        logger.exception("handle_suggest_norm failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_match_prices(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Run the real price matcher on a line and return the closest corpus rows."""
    try:
        from app.modules.costs.matcher import canonized_median, match_cwicr_items, verify_pool

        query = (args.get("query") or args.get("description") or "").strip()
        unit = (args.get("unit") or "").strip() or None
        top_k = min(max(int(args.get("top_k") or 10), 1), 20)
        verify = bool(args.get("verify", True))
        if not query:
            return {"renderer": "error", "data": {"error": "empty query"}, "summary": "Error: empty query"}

        matches = await match_cwicr_items(
            session, query, unit=unit, region=None, source=None,
            mode="lexical", top_k=top_k,
        )
        rows = [
            {
                "code": m.code,
                "description": (m.description or "")[:120],
                "unit": m.unit or "",
                "rate": str(m.unit_rate) if m.unit_rate is not None else "",
                "currency": m.currency or "EUR",
                "price_as_of": m.price_as_of or "",
                "source": m.source or "",
                "score": round(float(m.score or 0), 4),
                "spec_verdict": m.spec_verdict or "",
                "canonized": m.canonized,
            }
            for m in matches
        ]
        med = canonized_median(matches)
        ver = verify_pool(query, matches) if verify else None
        if med["median"] is not None:
            rows.append(
                {
                    "code": "—",
                    "description": (
                        "единична наблюдавана канонизирана цена"
                        if med.get("lone")
                        else "МЕДИАНА на канонизираните кандидати"
                    ) + (" (разнороден пул)" if med.get("diverged") else ""),
                    "unit": unit or "",
                    "rate": str(med["median"]),
                    "currency": med.get("currency") or "EUR",
                    "price_as_of": "",
                    "source": "canonized_median",
                    "score": "",
                    "spec_verdict": "",
                    "canonized": True,
                }
            )
        n_excl = med.get("n_excluded_currency") or 0
        return {
            "renderer": "generic_table",
            "data": rows,
            "verification": ver,
            "summary": (
                f"{len(matches)} closest price candidates for '{query}'; "
                f"canonized={med['n_canonized']} median={med['median']} {med.get('currency') or 'EUR'}"
                + (f"; {n_excl} candidate(s) excluded — unprovable currency" if n_excl else "")
                + (
                    f"; pool verification: {ver['verdict']} ({ver['n_voters']} voters, {ver['n_conflicted_out']} vetoed out"
                    + (f", {len(ver['leaks'])} leak(s): " + "; ".join(f"{l['code']} {l['material'] or l['color'] or 'reused'}" for l in ver["leaks"][:3]) if ver["leaks"] else "")
                    + ")"
                    if ver
                    else ""
                )
            ),
        }
    except Exception as exc:
        logger.exception("handle_match_prices failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_norm_analysis(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Explode a norm jifwr into its priced recipe (себестойност build-up)."""
    try:
        from app.modules.norm_expansion.gaudi_analysis import explode_norm

        jifwr = (args.get("jifwr") or args.get("code") or "").strip()
        unit = (args.get("unit") or "").strip() or None
        if not jifwr:
            return {"renderer": "error", "data": {"error": "missing jifwr"}, "summary": "Error: missing jifwr"}

        analysis = await explode_norm(session, jifwr, to_unit=unit)
        if not analysis:
            return {"renderer": "generic_table", "data": [], "summary": f"Norm {jifwr} not found"}
        rows = []
        for comp in (analysis.get("components") or [])[:60]:
            rows.append(
                {
                    "resource": comp.get("name") or comp.get("resource_name") or "",
                    "class": comp.get("cls") if comp.get("cls") is not None else comp.get("group_id", ""),
                    "unit": comp.get("unit") or "",
                    "quantity": comp.get("quantity"),
                    "rate": str(comp.get("rate")) if comp.get("rate") is not None else "(unpriced)",
                    "rate_source": comp.get("rate_source") or "",
                }
            )
        title = analysis.get("norm_name") or analysis.get("name") or jifwr
        # Plausibility tripwire (F6): a recipe whose priced total is a wild
        # fraction of the literal-twin corpus median is a mapping bug, not a
        # bargain - flag it loudly instead of presenting it clean.
        plausibility: dict[str, Any] = {}
        try:
            from sqlalchemy import text as _sql

            from app.modules.cost_match.matcher import normalize_text as _nt
            from app.modules.costs.matcher import compute_canon_price

            priced_total = sum(
                float(c.get("quantity") or 0) * float(c.get("rate") or 0)
                for c in (analysis.get("components") or [])
                if c.get("rate") is not None
            )
            unpriced = sum(1 for c in (analysis.get("components") or []) if c.get("rate") is None)
            norm_desc = _nt(str(title))
            twin_rows = (
                await session.execute(
                    _sql(
                        "SELECT description, rate::numeric AS r FROM oe_costs_item "
                        "WHERE is_active AND rate ~ '^\\d+(\\.\\d+)?$'"
                    )
                )
            ).mappings().all()
            twins = [float(r["r"]) for r in twin_rows if _nt(r["description"] or "") == norm_desc]
            med = compute_canon_price(twins) if twins else None
            if priced_total and med:
                ratio = priced_total / med
                if ratio < 0.2 or ratio > 3.0:
                    plausibility = {
                        "warning": "IMPLAUSIBLE RECIPE TOTAL vs literal-twin corpus median — likely a rate-mapping bug, not a real price",
                        "recipe_total": round(priced_total, 2),
                        "twin_median": round(med, 2),
                        "twin_candidates": len(twins),
                        "ratio": round(ratio, 3),
                    }
            if unpriced:
                plausibility["unpriced_components"] = unpriced
                plausibility["unpriced_names"] = [
                    (c.get("name") or c.get("resource_name") or "")[:60]
                    for c in (analysis.get("components") or [])
                    if c.get("rate") is None
                ][:8]
        except Exception:
            logger.debug("norm plausibility check skipped", exc_info=True)
        return {
            "renderer": "generic_table",
            "data": rows,
            "plausibility": plausibility,
            "summary": f"Recipe for norm {jifwr} ({title}): {len(rows)} components"
            + (
                f", {plausibility['unpriced_components']} unpriced "
                f"({', '.join(plausibility['unpriced_names'][:3])}"
                f"{'…' if plausibility['unpriced_components'] > 3 else ''})"
                if plausibility.get("unpriced_components")
                else ""
            )
            + (f" — ⚠ {plausibility['warning']}" if plausibility.get("warning") else ""),
        }
    except Exception as exc:
        logger.exception("handle_norm_analysis failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_find_precedents(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Closest firm-analysis (анализ) documents by vocabulary - observed tender recipes."""
    try:
        from app.modules.norm_expansion.gaudi_analysis import precedent_suggestions

        query = (args.get("query") or args.get("description") or "").strip()
        unit = (args.get("unit") or "").strip() or None
        if not query:
            return {"renderer": "error", "data": {"error": "empty query"}, "summary": "Error: empty query"}

        cands = await precedent_suggestions(session, query, unit, limit=10)
        rows = [
            {
                "name": (c.get("name") or "")[:140],
                "unit": c.get("unit") or "",
                "score": round(float(c.get("score") or 0), 4),
                "source": c.get("source") or c.get("origin") or "",
            }
            for c in cands
        ]
        return {
            "renderer": "generic_table",
            "data": rows,
            "summary": f"{len(rows)} precedent analyses for '{query}'",
        }
    except Exception as exc:
        logger.exception("handle_find_precedents failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_synthesize_norm(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Compose a draft norm for a line the book cannot answer.

    Read surface over ``synthesis.synthesize_norm`` - observed precedent
    recipes, adapted nearest-norm structure, СЕК labor bounds. The draft
    is advisory with provenance on every row; confirm/mint lives on the
    position's ``norm-draft`` endpoints, never in chat.
    """
    try:
        from app.modules.norm_expansion import synthesis

        query = (args.get("query") or args.get("description") or "").strip()
        unit = (args.get("unit") or "").strip() or None
        if not query:
            return {"renderer": "error", "data": {"error": "empty query"}, "summary": "Error: empty query"}

        draft = await synthesis.synthesize_norm(session, query, unit)
        rows = [
            {
                "ресурс": r.get("name") or "",
                "мярка": r.get("unit") or "",
                "количество": r.get("qty"),
                "коеф": r.get("koef"),
                "група": r.get("group_name") or r.get("group_id"),
                "основа": r.get("basis"),
            }
            for r in draft.get("resources") or []
        ]
        bound = draft.get("labor_bound")
        if bound:
            rows.append(
                {
                    "ресурс": f"— рамка труд ({bound['label']})",
                    "мярка": "чч",
                    "количество": f"{bound['hh_lo']}–{bound['hh_hi']}"
                    + (
                        f" (→{bound['adj_lo']}–{bound['adj_hi']} след корекции)"
                        if bound.get("corrections") else ""
                    ),
                    "коеф": "",
                    "група": "Труд",
                    "основа": f"СЕК: в рамките={bound['within_bound']}",
                }
            )
        if not rows:
            rows = [
                {
                    "ресурс": "—",
                    "мярка": "",
                    "количество": "",
                    "коеф": "",
                    "група": "",
                    "основа": "нямa достатъчно доказателства",
                }
            ]
        return {
            "renderer": "generic_table",
            "data": rows,
            "summary": (
                f"Проект-норма за '{query}' — основа: {draft['basis']}, "
                f"книга: {draft.get('book_name') or '?'}, "
                f"{len(draft.get('resources') or [])} ресурсни реда "
                "(чернова - оператор потвърждава)"
            ),
        }
    except Exception as exc:
        logger.exception("handle_synthesize_norm failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_describe_corpus(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Self-description: what cost knowledge and matching machinery exists."""
    try:
        from sqlalchemy import func, select, text

        from app.modules.costs.models import CostItem

        rows: list[dict[str, Any]] = []
        total = await session.scalar(select(func.count()).select_from(CostItem))
        active = await session.scalar(
            select(func.count())
            .select_from(CostItem)
            .where(CostItem.is_active.is_(True))
        )
        rows.append({"area": "cost corpus", "metric": "rows_total", "value": total})
        rows.append(
            {
                "area": "cost corpus",
                "metric": "rows_active (the usable evidence pool)",
                "value": active,
            }
        )
        rows.append(
            {"area": "cost corpus", "metric": "rows_inactive (blocked/archived)", "value": (total or 0) - (active or 0)}
        )
        for src, n_all, n_act in (
            await session.execute(
                select(
                    CostItem.source,
                    func.count(),
                    func.count(CostItem.id).filter(CostItem.is_active.is_(True)),
                )
                .group_by(CostItem.source)
                .order_by(func.count().desc())
            )
        ).all():
            rows.append(
                {
                    "area": "cost corpus",
                    "metric": f"source={src or 'unknown'}",
                    "value": f"{n_act} active / {n_all} total",
                }
            )
        for cur, n in (
            await session.execute(
                select(CostItem.currency, func.count())
                .where(CostItem.is_active.is_(True))
                .group_by(CostItem.currency)
                .order_by(func.count().desc())
            )
        ).all():
            rows.append(
                {"area": "cost corpus", "metric": f"active currency={cur or 'unknown'}", "value": n}
            )
        vmin = await session.scalar(
            select(func.min(CostItem.price_as_of)).where(CostItem.is_active.is_(True))
        )
        vmax = await session.scalar(
            select(func.max(CostItem.price_as_of)).where(CostItem.is_active.is_(True))
        )
        if vmin or vmax:
            rows.append(
                {"area": "cost corpus", "metric": "active price_as_of range", "value": f"{vmin} → {vmax}"}
            )

        for tbl, label in (
            ("oe_norm_book", "norm books"),
            ("oe_norm_task", "norms (шифри)"),
            ("oe_norm_res", "norm resources"),
            ("oe_norm_resrec", "recipe rows"),
            ("oe_norm_precedent", "precedent analyses"),
        ):
            try:
                n = await session.scalar(text(f"SELECT count(*) FROM {tbl}"))
                rows.append({"area": "norm library", "metric": label, "value": n})
            except Exception:
                pass

        rows += [
            {"area": "matching", "metric": "price match", "value": "match_prices tool - deterministic candidate scoring over the corpus"},
            {"area": "matching", "metric": "corpus text search", "value": "search_cwicr_database tool - keyword/synonym recall"},
            {"area": "matching", "metric": "norm suggestion", "value": "suggest_norm tool - norm-book scoring"},
            {"area": "matching", "metric": "norm build-up", "value": "norm_analysis tool - priced recipe (себестойност)"},
            {"area": "matching", "metric": "precedents", "value": "find_precedents tool - observed tender analyses"},
            {"area": "contract", "metric": "authority", "value": "assistant suggests; deterministic scoring ranks; a person applies"},
        ]
        return {
            "renderer": "generic_table",
            "data": rows,
            "summary": (
                f"Corpus + matching machinery: {total} cost rows total, "
                f"{active} active (usable evidence pool)"
            ),
        }
    except Exception as exc:
        logger.exception("handle_describe_corpus failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_cost_model(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Get cost model summary for a project's BOQ."""
    try:
        from app.modules.boq.service import BOQService

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))
        svc = BOQService(session)
        boqs, _ = await svc.list_boqs_for_project(pid, limit=20)
        if not boqs:
            return {
                "renderer": "cost_model",
                "data": {},
                "summary": "No BOQs found - cannot compute cost model",
            }

        boq = _select_boq(boqs, args.get("boq_id"))
        if boq is None:
            return {
                "renderer": "error",
                "data": {
                    "error": "BOQ not found in this project",
                    "boqs": [{"boq_id": str(b.id), "boq_name": b.name} for b in boqs],
                },
                "summary": (
                    "Requested boq_id is not part of this project. "
                    "Available: " + ", ".join(f"'{b.name}' ({b.id})" for b in boqs)
                ),
            }
        structured = await svc.get_boq_structured(boq.id)

        # Extract cost breakdown
        sections = []
        for sec in getattr(structured, "sections", []):
            sections.append(
                {
                    "title": getattr(sec, "title", ""),
                    "subtotal": float(getattr(sec, "subtotal", 0)),
                    "position_count": len(getattr(sec, "positions", [])),
                }
            )

        markups = []
        for m in getattr(structured, "markups", []):
            markups.append(
                {
                    "name": getattr(m, "name", ""),
                    "category": getattr(m, "category", ""),
                    "percentage": float(getattr(m, "percentage", 0)),
                    "amount": float(getattr(m, "amount", 0)),
                }
            )

        return {
            "renderer": "cost_model",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "direct_cost": float(getattr(structured, "direct_cost", 0)),
                "net_total": float(getattr(structured, "net_total", 0)),
                "grand_total": float(getattr(structured, "grand_total", 0)),
                "sections": sections,
                "markups": markups,
            },
            "summary": (
                f"Cost model for '{boq.name}': "
                f"direct={getattr(structured, 'direct_cost', 0)}, "
                f"grand total={getattr(structured, 'grand_total', 0)}"
                + (
                    ""
                    if sections or markups
                    else "; flat bill — no section structure or markup config in this BOQ"
                )
            ),
        }
    except Exception as exc:
        logger.exception("handle_get_cost_model failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_compare_projects(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Compare key metrics across multiple projects."""
    try:
        from app.config import get_settings
        from app.modules.projects.service import ProjectService

        raw_ids = args.get("project_ids") or []
        if not isinstance(raw_ids, list) or not raw_ids:
            return _auth_error("project_ids must be a non-empty list")
        if len(raw_ids) > 20:
            return _auth_error("Cannot compare more than 20 projects at once")

        # Parse + authorize every ID before doing any work
        project_ids: list[uuid.UUID] = []
        for raw in raw_ids:
            try:
                pid = _parse_uuid(raw, "project_id")
                await _require_project_access(session, pid, user_id)
                project_ids.append(pid)
            except ToolAuthError as _te:
                # Skip IDs the user can't access; do not expose the reason
                logger.info("compare_projects: skipping %r (%s)", raw, _te)

        if not project_ids:
            return _auth_error("No accessible projects found in project_ids")

        svc = ProjectService(session, get_settings())
        comparisons = []
        for pid in project_ids:
            try:
                p = await svc.get_project(pid)
                comparisons.append(
                    {
                        "id": str(p.id),
                        "name": p.name,
                        "code": getattr(p, "project_code", ""),
                        "status": p.status,
                        "contract_value": float(getattr(p, "contract_value", 0) or 0),
                        "budget_estimate": float(getattr(p, "budget_estimate", 0) or 0),
                        "region": getattr(p, "region", ""),
                        "currency": getattr(p, "currency", "") or "",
                    }
                )
            except Exception:
                comparisons.append({"id": str(pid), "error": "Project not found"})

        return {
            "renderer": "project_comparison",
            "data": {"projects": comparisons},
            "summary": f"Compared {len(comparisons)} projects",
        }
    except Exception as exc:
        logger.exception("handle_compare_projects failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_run_validation(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Trigger a validation run for a project's BOQ and return the report.

    Runs the real ``ValidationModuleService.run_validation`` path - the same
    engine the Validation module's POST /run/ uses - then returns the fresh
    report with every non-passing rule result so flagged positions are
    readable straight from the response.
    """
    try:
        from app.modules.boq.service import BOQService
        from app.modules.validation.service import ValidationModuleService

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))

        svc = BOQService(session)
        boqs, _ = await svc.list_boqs_for_project(pid, limit=20)
        if not boqs:
            return {
                "renderer": "error",
                "data": {"error": "No BOQs found for this project"},
                "summary": "No BOQs found for this project",
            }
        boq = _select_boq(boqs, args.get("boq_id"))
        if boq is None:
            return {
                "renderer": "error",
                "data": {
                    "error": "BOQ not found in this project",
                    "boqs": [{"boq_id": str(b.id), "boq_name": b.name} for b in boqs],
                },
                "summary": (
                    "Requested boq_id is not part of this project. "
                    "Available: " + ", ".join(f"'{b.name}' ({b.id})" for b in boqs)
                ),
            }

        rule_sets = args.get("rule_sets") or ["boq_quality"]
        if isinstance(rule_sets, str):
            rule_sets = [rule_sets]
        vsvc = ValidationModuleService(session)
        result = await vsvc.run_validation(
            project_id=pid,
            boq_id=boq.id,
            rule_sets=list(rule_sets),
            user_id=uuid.UUID(user_id),
        )

        findings = [
            {
                "rule_id": r.get("rule_id"),
                "severity": r.get("severity"),
                "element_ref": r.get("element_ref"),
                "message": (r.get("message") or "")[:220],
                "suggestion": r.get("suggestion"),
            }
            for r in (result.get("results") or [])
            if not r.get("passed")
        ]
        return {
            "renderer": "validation_dashboard",
            "data": {
                "report_id": result.get("report_id"),
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "status": result.get("status"),
                "score": result.get("score"),
                "total_rules": result.get("total_rules"),
                "warning_count": result.get("warning_count"),
                "error_count": result.get("error_count"),
                "findings": findings,
            },
            "summary": (
                f"Validation run on '{boq.name}': status={result.get('status')} "
                f"score={result.get('score')} findings={len(findings)} "
                f"(warnings={result.get('warning_count')}, errors={result.get('error_count')})"
            ),
        }
    except Exception as exc:
        logger.exception("handle_run_validation failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_suggest_prices(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Run the batch price-suggestion pass on a project's BOQ.

    Same engine as POST /boqs/{id}/price-suggestions/: per unpriced work
    line the corpus matcher plus the precedent arm each contribute their
    10 closest candidates, persisted to metadata.price_suggestion. Advisory
    only - the handler never writes a rate.
    """
    try:
        from app.modules.boq.router import _price_suggestions_pass
        from app.modules.boq.service import BOQService

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))

        svc = BOQService(session)
        boqs, _ = await svc.list_boqs_for_project(pid, limit=20)
        if not boqs:
            return {
                "renderer": "error",
                "data": {"error": "No BOQs found for this project"},
                "summary": "No BOQs found for this project",
            }
        boq = _select_boq(boqs, args.get("boq_id"))
        if boq is None:
            return {
                "renderer": "error",
                "data": {"error": "BOQ not found in this project"},
                "summary": "Requested boq_id is not part of this project",
            }

        result = await _price_suggestions_pass(session, boq.id, svc)
        verdicts = result.get("verification_verdicts") or {}
        suspects = result.get("suspect_positions") or []
        return {
            "renderer": "generic_table",
            "data": [result],
            "summary": (
                f"Price suggestions on '{boq.name}': {result['positions_scored']} "
                f"unpriced lines scored, {result['suggested']} with candidates, "
                f"{result['no_evidence']} with no evidence, "
                f"{result['skipped_priced']} priced lines untouched"
                + (
                    f"; pool verification: {verdicts.get('clean', 0)} clean, {verdicts.get('suspect', 0)} suspect"
                    + (f" (positions {', '.join(suspects[:15])}{'…' if len(suspects) > 15 else ''})" if suspects else "")
                    if verdicts
                    else ""
                )
            ),
        }
    except Exception as exc:
        logger.exception("handle_suggest_prices failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# ── AI-HUB pricing lane (design: rel1/AIHUB_DESIGN.md §4-5) ────────────────
#
# list_unpriced_positions / get_price_suggestions / pricing_cards_for_lines /
# explain_price_match are read tools. propose_pricing_for_lines creates ONE
# boq.update_position proposal card per eligible line (all sharing one
# batch_id) through the same ``propose_action`` entry the model's own
# ``propose_*`` calls use - the tool writes cards only, never the rate:
# Apply re-runs the record's own REST gates (PATCH /positions/{id}) for the
# person approving. Like every propose_* tool it is not manager-gated: the
# assistant never has more rights than the person who clicks Apply.


def _suggestion_block(position_row: dict[str, Any]) -> dict[str, Any]:
    """The stored ``metadata.price_suggestion`` of a loaded position row."""
    md = position_row.get("metadata") or {}
    return md.get("price_suggestion") or {}


def _suggestion_voters(suggestion: dict[str, Any]) -> list[dict[str, Any]]:
    """Stored median voters: canonized corpus rows with a line-unit rate.

    ``canonized`` was already twin-adjusted at match time (identity twins
    decanonize every non-twin in the same pool), so these rows ARE the
    median pool the doctrine computed.
    """
    return [
        c
        for c in (suggestion.get("corpus") or [])
        if c.get("canonized") and c.get("rate_line_unit")
    ]


def _voter_rates_in(voters: list[dict[str, Any]], currency: str) -> list[float]:
    """Voter line-unit rates normalised to the bill currency (BGN via peg)."""
    from app.modules.costs.matcher import _rate_in_currency

    out: list[float] = []
    for c in voters:
        try:
            rate = float(c.get("rate_line_unit") or 0)
        except (TypeError, ValueError):
            continue
        conv = _rate_in_currency(rate, c.get("currency") or "", currency)
        if conv is not None and conv > 0:
            out.append(conv)
    return out


def _suggestion_voter_rates_spread(rates: list[float]) -> float | None:
    """max/min ratio of the voter rates - 1.0 on a single-voter pool."""
    if not rates:
        return None
    low, high = min(rates), max(rates)
    return high / low if low > 0 else None


def _price_suggestion_row(p: dict[str, Any], currency: str) -> dict[str, Any]:
    """Compact per-line view of the stored suggestion (read tools share it)."""
    sug = _suggestion_block(p)
    med = sug.get("median") or {}
    ver = sug.get("verification") or {}
    voters = _suggestion_voters(sug)
    rates = _voter_rates_in(voters, med.get("currency") or currency)
    spread = _suggestion_voter_rates_spread(rates)
    return {
        "position_id": p["id"],
        "ordinal": p["ordinal"],
        "description": p["description"][:140],
        "unit": p["unit"],
        "quantity": p["quantity"],
        "has_suggestion": bool(sug),
        "suggested_at": sug.get("at"),
        "voters": int(ver.get("n_voters") or len(voters)),
        "twin_voters": sum(1 for c in voters if c.get("id_twin")),
        "verdict": ver.get("verdict"),
        "n_conflicted_out": ver.get("n_conflicted_out"),
        "leaks": ver.get("leaks") or [],
        "median": med.get("median"),
        "currency": med.get("currency") or currency,
        "n_fresh": med.get("n_fresh"),
        "stale": bool(med.get("stale")),
        "spread_pct": round((spread - 1) * 100, 2) if spread else 0.0,
        "spread_ratio": round(spread, 4) if spread else 1.0,
    }


def _line_filter_set(args: dict[str, Any]) -> set[str] | None:
    """``line_filter`` -> a set of ordinals / position-ids, or None for all."""
    raw = args.get("line_filter")
    if raw in (None, "", [], {}) or (isinstance(raw, dict) and not raw):
        return None
    if isinstance(raw, str):
        parts = [t.strip() for t in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        parts = [str(t).strip() for t in raw]
    else:
        raise ToolAuthError("Invalid 'line_filter': expected a list of ordinals/ids or a comma-separated string")
    return {t for t in parts if t} or None


def _matches_line_filter(p: dict[str, Any], wanted: set[str] | None) -> bool:
    if wanted is None:
        return True
    return p["ordinal"] in wanted or p["id"] in wanted


async def _project_currency(session: AsyncSession, project_id: Any) -> str:
    """The bill's currency - stored on the project, same row the suggestion
    pass joins for ``canonized_median``. EUR fallback when unset."""
    from sqlalchemy import select

    from app.modules.projects.models import Project

    cur = await session.scalar(select(Project.currency).where(Project.id == project_id))
    return cur or "EUR"


async def handle_list_unpriced_positions(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Enumerate the unpriced leaf lines of a bill - server-side, paged.

    ``get_boq_items`` dumps descriptions through the context window; this
    enumerates the same set with a count line and a cursor so the model
    never transcribes a 2,000-line bill to find its gaps.
    """
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        unpriced = [p for p in positions if not p["unit_rate"]]
        wanted = _line_filter_set(args)
        if wanted is not None:
            unpriced = [p for p in unpriced if _matches_line_filter(p, wanted)]
        limit = min(max(int(args.get("limit") or 150), 1), 500)
        offset = max(int(args.get("offset") or 0), 0)
        page = unpriced[offset : offset + limit]
        rows = [
            {
                "id": p["id"],
                "ordinal": p["ordinal"],
                "description": p["description"][:140],
                "unit": p["unit"],
                "quantity": p["quantity"],
                "has_price_suggestion": bool(_suggestion_block(p)),
            }
            for p in page
        ]
        next_offset = offset + limit if offset + limit < len(unpriced) else None
        return {
            "renderer": "generic_table",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "unpriced": len(unpriced),
                "leaf_lines": len(positions),
                "returned": len(rows),
                "offset": offset,
                "next_offset": next_offset,
                "positions": rows,
            },
            "summary": (
                f"{len(unpriced)} of {len(positions)} leaf lines in '{boq.name}' are unpriced "
                f"(returned {len(rows)} at offset {offset}"
                + (f"; next_offset={next_offset}" if next_offset is not None else "")
                + ")"
            ),
        }
    except Exception as exc:
        logger.exception("handle_list_unpriced_positions failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_price_suggestions(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Batch read of stored ``metadata.price_suggestion`` per line - filtered server-side.

    Reads what ``suggest_prices`` persisted (voters, canonized median,
    spread, pool verdict, identity-twin presence); never re-runs the
    matcher. ``line_filter`` (ordinals/ids) narrows the set first.
    """
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        currency = await _project_currency(session, boq.project_id)
        min_voters = max(int(args.get("min_voters") or 0), 0)
        verdict_filter = _parse_str(args.get("verdict"), "verdict")
        max_spread = args.get("max_spread_pct")
        max_spread = float(max_spread) if max_spread not in (None, "") else None
        wanted = _line_filter_set(args)

        rows: list[dict[str, Any]] = []
        considered = 0
        for p in positions:
            if not _matches_line_filter(p, wanted):
                continue
            if not _suggestion_block(p):
                continue
            considered += 1
            row = _price_suggestion_row(p, currency)
            if row["voters"] < min_voters:
                continue
            if verdict_filter and row["verdict"] != verdict_filter:
                continue
            if max_spread is not None and row["spread_pct"] > max_spread:
                continue
            rows.append(row)

        limit = min(max(int(args.get("limit") or 100), 1), 300)
        offset = max(int(args.get("offset") or 0), 0)
        page = rows[offset : offset + limit]
        next_offset = offset + limit if offset + limit < len(rows) else None
        return {
            "renderer": "generic_table",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "lines_with_suggestions": considered,
                "returned": len(page),
                "matched": len(rows),
                "offset": offset,
                "next_offset": next_offset,
                "filters": {
                    "min_voters": min_voters,
                    "verdict": verdict_filter,
                    "max_spread_pct": max_spread,
                },
                "suggestions": page,
            },
            "summary": (
                f"Returned {len(page)} of {len(rows)} matching suggestions "
                f"({considered} of {len(positions)} leaf lines in '{boq.name}' carry a stored suggestion)"
                + (f"; next_offset={next_offset}" if next_offset is not None else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_get_price_suggestions failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# Clean-subset gate for the auto-apply lane (AIHUB_DESIGN §4 tool 3): a line
# earns a proposal card only when its stored suggestion pool is the honest
# kind - clean verification verdict, at least 3 voters OR a single
# identity-twin, voter rate spread inside 1.25x, every voter priced per the
# line's own unit, and the line's work actually signs (object family
# resolved). Each check is a mechanism, not a threshold on one row.
_PRICING_MAX_SPREAD = 1.25
_PRICING_ATTENTION_SHARE = 0.05


def _pricing_eligibility(
    p: dict[str, Any],
    *,
    bill_total: float,
    currency: str,
) -> tuple[bool, str, dict[str, Any]]:
    """(eligible, reason, detail) for one unpriced leaf line."""
    from app.modules.cost_match.matcher import _fold_unit_key
    from app.modules.cost_match.sign import sign
    from app.modules.costs.matcher import _rate_in_currency

    sug = _suggestion_block(p)
    if not sug:
        return False, "no_suggestion", {}
    ver = sug.get("verification") or {}
    med = sug.get("median") or {}
    if (ver.get("verdict") or "") != "clean":
        return False, f"verdict:{ver.get('verdict') or 'missing'}", {}
    voters = _suggestion_voters(sug)
    twins = [c for c in voters if c.get("id_twin")]
    lone_twin = len(voters) == 1 and len(twins) == 1
    if not (len(voters) >= 3 or lone_twin):
        return False, "voters<3", {}
    rates = _voter_rates_in(voters, med.get("currency") or currency)
    spread = _suggestion_voter_rates_spread(rates)
    if spread is not None and spread > _PRICING_MAX_SPREAD:
        return False, f"spread>{_PRICING_MAX_SPREAD}", {}
    line_unit_key = _fold_unit_key(p["unit"] or "")
    if any(_fold_unit_key(c.get("unit") or "") != line_unit_key for c in voters):
        return False, "unit_mismatch", {}
    if sign(p["description"], p["unit"] or None).object_family is None:
        return False, "signature_null", {}
    if lone_twin:
        twin = twins[0]
        try:
            rate = float(twin.get("rate_line_unit") or 0)
        except (TypeError, ValueError):
            rate = 0.0
        conv = _rate_in_currency(rate, twin.get("currency") or "", med.get("currency") or currency)
        rate = conv if conv is not None else 0.0
    else:
        try:
            rate = float(med.get("median") or 0)
        except (TypeError, ValueError):
            rate = 0.0
    if rate <= 0:
        return False, "no_median", {}
    proposed_value = p["quantity"] * rate
    attention = bill_total > 0 and proposed_value > _PRICING_ATTENTION_SHARE * bill_total
    return True, "", {
        "rate": rate,
        "currency": med.get("currency") or currency,
        "voters": len(voters),
        "lone_twin": lone_twin,
        "spread": round(spread, 4) if spread else 1.0,
        "proposed_value": proposed_value,
        "requires_attention": attention,
        "median": med,
    }


async def handle_propose_pricing_for_lines(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """One proposal card per clean-suggested line - cards only, never a rate write.

    Eligible lines (clean verdict, >=3 voters or lone identity-twin, voter
    spread <=1.25x, exact unit match, resolvable signature) each get a
    ``boq.update_position`` proposal carrying the canonized median rate
    (a lone twin proposes its own observed rate). All cards share one
    ``batch_id`` so the tray can apply them as a set. Ineligible lines are
    reported with the reason, never silently skipped. Lines whose proposed
    value exceeds 5% of the bill total are still carded, flagged
    ``requires_attention``.
    """
    try:
        from app.modules.erp_chat.actions.base import ActionError
        from app.modules.erp_chat.actions.service import propose_action

        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded
        # The bill's owning project - the lane pins boq_id, not the uuid.
        pid = _parse_uuid(args.get("project_id") or boq.project_id, "project_id")

        currency = await _project_currency(session, boq.project_id)
        bill_total = sum(p["total"] for p in positions)
        wanted = _line_filter_set(args)

        # The turn's own batch id groups the cards: attach_message links them
        # to the assistant message and "apply all" finds them under one id.
        batch_id = TURN_BATCH_ID.get() or str(uuid.uuid4())
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        attention: list[str] = []
        for p in positions:
            if p["unit_rate"]:
                continue
            if not _matches_line_filter(p, wanted):
                continue
            eligible, reason, detail = _pricing_eligibility(
                p, bill_total=bill_total, currency=currency
            )
            if not eligible:
                skipped.append(
                    {"position_id": p["id"], "ordinal": p["ordinal"], "reason": reason}
                )
                continue
            rationale = (
                f"canonized median of {detail['voters']} voters, spread {detail['spread']}x"
                if not detail["lone_twin"]
                else "single identity-twin voter - proposed at its own observed rate"
            )
            if detail["requires_attention"]:
                rationale += "; >5% of bill total - verify before apply"
            # Display-only signal on the card, derived from the same facts the
            # gates checked: a multi-voter median pool earns 0.9, a single
            # twin observation 0.75, and an attention flag caps either at 0.6.
            confidence = 0.75 if detail["lone_twin"] else 0.9
            if detail["requires_attention"]:
                confidence = min(confidence, 0.6)
            try:
                async with session.begin_nested():
                    dto = await propose_action(
                        session,
                        tool_name="propose_update_boq_position",
                        args={
                            "project_id": str(pid),
                            "boq_id": str(boq.id),
                            "position_id": p["id"],
                            "unit_rate": round(detail["rate"], 4),
                            "rationale": rationale,
                            "confidence": confidence,
                        },
                        user_id=user_id,
                        project_id=pid,
                        batch_id=batch_id,
                        chat_session_id=TURN_SESSION_ID.get(),
                    )
                card = dto.model_dump(mode="json")
                created.append(
                    {
                        "action_id": card.get("id"),
                        "position_id": p["id"],
                        "ordinal": p["ordinal"],
                        "unit_rate": detail["rate"],
                        "currency": detail["currency"],
                        "voters": detail["voters"],
                        "lone_twin": detail["lone_twin"],
                        "requires_attention": detail["requires_attention"],
                    }
                )
                if detail["requires_attention"]:
                    attention.append(p["ordinal"])
            except ActionError as exc:
                skipped.append(
                    {
                        "position_id": p["id"],
                        "ordinal": p["ordinal"],
                        "reason": f"proposal_refused:{exc.code}",
                    }
                )
            except Exception as exc:  # noqa: BLE001 - one bad line never kills the batch
                logger.exception("propose_pricing_for_lines: card for %s failed", p["id"])
                skipped.append(
                    {"position_id": p["id"], "ordinal": p["ordinal"], "reason": f"proposal_error:{exc}"}
                )
        return {
            "renderer": "action_proposal_batch",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "batch_id": batch_id,
                "created": len(created),
                "skipped": len(skipped),
                "proposals": created,
                "skipped_lines": skipped[:60],
                "requires_attention_ordinals": attention,
                "note": (
                    "Cards are pending proposals - nothing is priced yet. Apply "
                    "each card (or the batch) to commit the rate through the "
                    "normal position-update gates."
                ),
            },
            "summary": (
                f"Created {len(created)} pricing proposal cards for '{boq.name}' "
                f"(batch_id {batch_id[:8]}…); {len(skipped)} lines skipped "
                + (f"(top reasons: {', '.join(sorted({s['reason'].split(':')[0] for s in skipped})[:5])})" if skipped else "")
                + (f"; {len(attention)} lines flagged requires_attention (>5% of bill): {', '.join(attention[:10])}" if attention else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_propose_pricing_for_lines failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_pricing_cards_for_lines(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Informational per-line pricing cards - evidence only, no commit path.

    Same stored-suggestion data as get_price_suggestions, shaped as cards:
    ordinal, description, unit, qty, canonized median, voter count, a
    compact provenance line (how many corpus offers voted + freshest
    observation date) and the veto/leak summary. Lines without a stored
    suggestion are counted, not carded.
    """
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        currency = await _project_currency(session, boq.project_id)
        wanted = _line_filter_set(args)

        cards: list[dict[str, Any]] = []
        no_suggestion = 0
        for p in positions:
            if not _matches_line_filter(p, wanted):
                continue
            sug = _suggestion_block(p)
            if not sug:
                # Only an UNPRICED line is missing something when the pass
                # left it no suggestion; a priced line needs no card.
                if not p["unit_rate"]:
                    no_suggestion += 1
                continue
            row = _price_suggestion_row(p, currency)
            voters = _suggestion_voters(sug)
            dates = sorted(
                str(c.get("price_as_of") or "")[:10] for c in voters if c.get("price_as_of")
            )
            med = sug.get("median") or {}
            cards.append(
                {
                    **row,
                    "provenance": {
                        "offers": [str(c.get("code") or "") for c in voters],
                        "n_offers": len(voters),
                        "newest_price_as_of": dates[-1] if dates else None,
                        "oldest_price_as_of": dates[0] if dates else None,
                    },
                    "veto_summary": {
                        "conflicted_out": row["n_conflicted_out"],
                        "leaks": len(row["leaks"]),
                        "verdict": row["verdict"],
                    },
                    "pair_dice": bool(med.get("pair_dice")),
                }
            )
        limit = min(max(int(args.get("limit") or 100), 1), 300)
        offset = max(int(args.get("offset") or 0), 0)
        page = cards[offset : offset + limit]
        next_offset = offset + limit if offset + limit < len(cards) else None
        return {
            "renderer": "pricing_card",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "cards": page,
                "returned": len(page),
                "total_cards": len(cards),
                "no_suggestion": no_suggestion,
                "offset": offset,
                "next_offset": next_offset,
            },
            "summary": (
                f"{len(page)} of {len(cards)} pricing cards for '{boq.name}' "
                f"({no_suggestion} leaf lines carry no stored suggestion - run suggest_prices first)"
                + (f"; next_offset={next_offset}" if next_offset is not None else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_pricing_cards_for_lines failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_explain_price_match(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Deterministic gate-decision trace for one line (AIHUB_DESIGN §5).

    ``position_id`` traces the stored position; ``query`` (+ ``unit``)
    traces an ad-hoc line. Either way the payload is the real gate run per
    recalled candidate - the stage list with per-gate pass/veto and the
    evidence string - plus pool stats, the observed-median rule and the
    signer's abbreviation expansions. Same query -> same trace.
    """
    try:
        from app.modules.boq.models import BOQ, Position
        from app.modules.boq.price_evidence import build_price_evidence, trace_explanation
        from app.modules.cost_match import v2_adapter
        from app.modules.cost_match.sign import sign

        raw_id = (args.get("position_id") or "").strip()
        if raw_id:
            pid_pos = _parse_uuid(raw_id, "position_id")
            position = await session.get(Position, pid_pos)
            if position is None:
                return {"renderer": "error", "data": {"error": "position_not_found"}, "summary": "Position not found"}
            boq = await session.get(BOQ, position.boq_id)
            if boq is None:
                return {"renderer": "error", "data": {"error": "position_not_found"}, "summary": "Position not found"}
            try:
                await _require_project_access(session, boq.project_id, user_id)
            except ToolAuthError as te:
                return _auth_error(str(te))
            payload = await build_price_evidence(session, str(position.id), trace=True)
            if payload.get("error") == "position_not_found":
                return {"renderer": "error", "data": {"error": "position_not_found"}, "summary": "Position not found"}
            src = f"position {position.ordinal}"
        elif (args.get("boq_id") or "").strip():
            # Hub lane addressing: a pinned bill + optional ordinal, or the
            # first unpriced line when no target is given. Resolves to the
            # stored position, then the same evidence path as position_id.
            loaded = await _load_boq_positions(session, args, user_id)
            if isinstance(loaded, dict):
                return loaded
            boq, positions, _boqs = loaded
            ordinal = (args.get("ordinal") or "").strip()
            target = (
                next((p for p in positions if p["ordinal"] == ordinal), None)
                if ordinal
                else next((p for p in positions if not p["unit_rate"]), None)
            )
            if target is None:
                return {
                    "renderer": "error",
                    "data": {"error": "position_not_found", "ordinal": ordinal or None},
                    "summary": (
                        f"No line with ordinal '{ordinal}' in '{boq.name}'"
                        if ordinal
                        else f"No unpriced lines in '{boq.name}' - everything is priced"
                    ),
                }
            payload = await build_price_evidence(session, target["id"], trace=True)
            if payload.get("error") == "position_not_found":
                return {"renderer": "error", "data": {"error": "position_not_found"}, "summary": "Position not found"}
            src = f"position {target['ordinal']}"
        else:
            query = _parse_str(args.get("query") or args.get("description"), "query", required=True, max_length=2000)
            unit = _parse_str(args.get("unit"), "unit", max_length=20)
            if not query:
                return {"renderer": "error", "data": {"error": "empty query"}, "summary": "Error: empty query"}
            idx = await v2_adapter.ensure_loaded()
            q_sig = sign(query, unit)
            rows = idx.recall(q_sig)
            payload = await trace_explanation(
                session,
                q_sig,
                rows,
                screened=len(idx),
                position={"description_raw": query, "unit": unit},
            )
            src = f"query '{query[:60]}'"
        voters_n = (payload.get("pool") or {}).get("voters", 0)
        vetoed_n = (payload.get("pool") or {}).get("vetoed", 0)
        med = payload.get("median") or {}
        return {
            "renderer": "match_trace",
            "data": payload,
            "summary": (
                f"Gate trace for {src}: {voters_n} voters, {vetoed_n} vetoed "
                f"of {(payload.get('pool') or {}).get('recalled', 0)} recalled "
                f"(verdict {payload.get('verdict')}, pool {payload.get('pool_health')}); "
                f"median {med.get('value') or 'none'} {med.get('currency') or ''} "
                f"via {med.get('rule')}"
            ),
        }
    except Exception as exc:
        logger.exception("handle_explain_price_match failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def _handle_run_validation_list(
    session: AsyncSession, args: dict[str, Any], user_id: str
) -> dict[str, Any]:
    """(previous behaviour) List recent reports without triggering a run."""
    try:
        from app.modules.validation.repository import ValidationReportRepository

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as _te:
            return _auth_error(str(_te))
        repo = ValidationReportRepository(session)
        # Return the most recent validation reports
        reports = await repo.list_for_project(pid, limit=5)
        total = len(reports)

        if not reports:
            return {
                "renderer": "validation_dashboard",
                "data": {"reports": []},
                "summary": "No validation reports available. Run validation from the Validation module first.",
            }

        report_list = []
        for r in reports:
            report_list.append(
                {
                    "id": str(r.id),
                    "target_type": r.target_type,
                    "rule_set": r.rule_set,
                    "status": r.status,
                    "score": str(r.score) if r.score else None,
                    "total_rules": getattr(r, "total_rules", 0),
                    "passed_count": getattr(r, "passed_count", 0),
                    "warning_count": getattr(r, "warning_count", 0),
                    "error_count": getattr(r, "error_count", 0),
                    "created_at": str(r.created_at),
                }
            )

        return {
            "renderer": "validation_dashboard",
            "data": {"reports": report_list, "total": total},
            "summary": f"Latest validation: {reports[0].status} (score: {reports[0].score})",
        }
    except Exception as exc:
        logger.exception("handle_run_validation failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# ── Semantic memory tool handlers ────────────────────────────────────────


async def _generic_collection_search(
    args: dict[str, Any],
    *,
    short_type: str,
    summary_label: str,
    session: AsyncSession | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Shared implementation for the per-module search tools.

    Forwards to the unified search service with a single ``types`` filter
    so the AI can scope to BOQ / documents / tasks / risks / BIM in one
    call.  Returns a renderer hint the chat UI can use to display the
    matching cards.

    Access scoping mirrors the REST ``/search`` endpoint:

    * When the AI supplies a ``project_id`` we run ``_require_project_access``
      first, so a caller cannot enumerate a project they do not own by
      guessing its UUID (the unified service trusts a supplied project_id
      and skips its own fence - that trust only holds once we have verified
      access here).
    * When no ``project_id`` is given we thread ``user_id`` through so the
      service fences the cross-project search to the projects the caller may
      read. Without it the service would treat the caller as unrestricted
      (admin bypass) and leak hits from other tenants.
    """
    from app.modules.search.service import unified_search_service

    query = _parse_str(args.get("query"), "query", required=True, max_length=500) or ""
    project_id = args.get("project_id")
    if isinstance(project_id, str) and not project_id.strip():
        project_id = None
    limit_raw = args.get("limit", 10)
    try:
        limit = max(1, min(int(limit_raw), 50))
    except (TypeError, ValueError):
        limit = 10

    project_filter = project_id if isinstance(project_id, str) else None
    if project_filter and session is not None and user_id is not None:
        try:
            await _require_project_access(session, _parse_uuid(project_filter, "project_id"), user_id)
        except ToolAuthError as exc:
            # 404 posture - never confirm the project exists to a caller
            # who cannot see it; just return an empty, denied result.
            return _auth_error(str(exc))

    response = await unified_search_service(
        query=query,
        user_id=user_id,
        types=[short_type],
        project_id=project_filter,
        limit_per_collection=limit,
        final_limit=limit,
    )
    hits_payload = [
        {
            "id": hit.id,
            "title": hit.title,
            "snippet": hit.snippet,
            "score": hit.score,
            "module": hit.module,
            "collection": hit.collection,
            "project_id": hit.project_id,
            "payload": hit.payload,
        }
        for hit in response.hits
    ]
    return {
        "renderer": "semantic_search",
        "data": {
            "query": query,
            "type": short_type,
            "hits": hits_payload,
            "total": response.total,
            "facets": response.facets,
        },
        "summary": (
            f"{summary_label}: {response.total} match(es) for '{query}'"
            if response.total
            else f"{summary_label}: no matches for '{query}'"
        ),
    }


async def handle_search_boq_positions(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="boq", summary_label="BOQ search", session=session, user_id=user_id
    )


async def handle_search_documents(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="documents", summary_label="Documents search", session=session, user_id=user_id
    )


async def handle_search_tasks(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="tasks", summary_label="Tasks search", session=session, user_id=user_id
    )


async def handle_search_risks(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="risks", summary_label="Risks search", session=session, user_id=user_id
    )


async def handle_search_bim_elements(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="bim", summary_label="BIM elements search", session=session, user_id=user_id
    )


async def handle_search_rfis(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="rfi", summary_label="RFI search", session=session, user_id=user_id
    )


async def handle_search_submittals(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="submittals", summary_label="Submittals search", session=session, user_id=user_id
    )


async def handle_search_correspondence(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    return await _generic_collection_search(
        args, short_type="correspondence", summary_label="Correspondence search", session=session, user_id=user_id
    )


async def handle_search_anything(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Cross-collection unified search.

    Same access scoping as the per-module search tools: a supplied
    ``project_id`` is verified via ``_require_project_access`` (the service
    trusts it once authorised), and ``user_id`` is threaded through so an
    unscoped search is fenced to the caller's accessible projects.
    """
    from app.modules.search.service import unified_search_service

    query = _parse_str(args.get("query"), "query", required=True, max_length=500) or ""
    project_id = args.get("project_id")
    if isinstance(project_id, str) and not project_id.strip():
        project_id = None
    types_raw = args.get("types") or []
    types = [str(t) for t in types_raw if isinstance(t, str)] if isinstance(types_raw, list) else None
    limit_raw = args.get("limit", 20)
    try:
        limit = max(1, min(int(limit_raw), 50))
    except (TypeError, ValueError):
        limit = 20

    project_filter = project_id if isinstance(project_id, str) else None
    if project_filter:
        try:
            await _require_project_access(session, _parse_uuid(project_filter, "project_id"), user_id)
        except ToolAuthError as exc:
            return _auth_error(str(exc))

    response = await unified_search_service(
        query=query,
        user_id=user_id,
        types=types,
        project_id=project_filter,
        limit_per_collection=10,
        final_limit=limit,
    )
    hits_payload = [
        {
            "id": hit.id,
            "title": hit.title,
            "snippet": hit.snippet,
            "score": hit.score,
            "module": hit.module,
            "collection": hit.collection,
            "project_id": hit.project_id,
            "payload": hit.payload,
        }
        for hit in response.hits
    ]
    return {
        "renderer": "semantic_search",
        "data": {
            "query": query,
            "type": "all",
            "hits": hits_payload,
            "total": response.total,
            "facets": response.facets,
        },
        "summary": (
            f"Unified search: {response.total} hit(s) across "
            f"{sum(1 for v in response.facets.values() if v > 0)} module(s) for '{query}'"
            if response.total
            else f"Unified search: no matches for '{query}'"
        ),
    }


# ── Tool handler dispatch map ────────────────────────────────────────────────


# ── Whole-bill deterministic audits ─────────────────────────────────────────
# These four tools exist because the honest answer to 'провери цялото КСС' is
# a computed result, not the model paging 3,000 rows through get_boq_items.
# Each loads every leaf position once, classifies it, and returns compact
# aggregates + a flagged worklist. Writes always go through propose_* cards.


async def _resolve_project_id(session: AsyncSession, args: dict[str, Any]) -> Any:
    """``project_id`` from args, resolved through ``boq_id`` when absent.

    The hub workflow lanes pin the bill, not the project uuid - any handler
    that gates on project access resolves the owning project from the bill
    row here instead of failing on a missing field. The access check runs
    identically either way (404-over-403 posture, no IDOR shortcut).
    """
    pid_raw = args.get("project_id")
    if pid_raw in (None, ""):
        boq_raw = args.get("boq_id")
        if boq_raw not in (None, ""):
            from sqlalchemy import text as _sql_pid

            _parse_uuid(str(boq_raw).strip(), "boq_id")
            pid_raw = (
                await session.execute(
                    _sql_pid("SELECT project_id FROM oe_boq_boq WHERE id = :b"),
                    {"b": str(boq_raw).strip()},
                )
            ).scalar()
            if pid_raw in (None, ""):
                raise ToolAuthError(f"BOQ not found for boq_id '{boq_raw}'")
    return pid_raw


async def _load_boq_positions(
    session: AsyncSession, args: dict[str, Any], user_id: str
) -> tuple[Any, list[dict[str, Any]], list[Any]] | dict[str, Any]:
    """Resolve (project_id, boq_id?) -> (boq, positions, boqs) or an error dict.

    Leaf rows only in ``positions`` (headers/sections excluded) plus the raw
    parent_id map is preserved on each dict for context.
    """
    from app.modules.boq.service import BOQService

    try:
        pid_raw = await _resolve_project_id(session, args)
        pid = _parse_uuid(pid_raw, "project_id")
        await _require_project_access(session, pid, user_id)
    except ToolAuthError as te:
        return _auth_error(str(te))
    svc = BOQService(session)
    boqs, _ = await svc.list_boqs_for_project(pid, limit=20)
    if not boqs:
        return {"renderer": "error", "data": {"error": "No BOQs in this project"}, "summary": "No BOQs found"}
    boq = _select_boq(boqs, args.get("boq_id"))
    if boq is None:
        return {
            "renderer": "error",
            "data": {"error": "BOQ not found"},
            "summary": "Requested boq_id is not in this project",
        }
    boq_data = await svc.get_boq_with_positions(boq.id)
    # ``PositionResponse.description`` is contractually sanitised
    # (``sanitise_text`` collapses whitespace runs and strips) - audits that
    # inspect literal text (language/whitespace checks) must read what is
    # actually stored, straight from the table, keyed by position id.
    from sqlalchemy import text as _sql_desc

    raw_descriptions = {
        str(r["id"]): r["description"] or ""
        for r in (
            await session.execute(
                _sql_desc("SELECT id, description FROM oe_boq_position WHERE boq_id = :b"),
                {"b": str(boq.id)},
            )
        ).mappings().all()
    }
    positions: list[dict[str, Any]] = []
    for pos in boq_data.positions:
        unit = (pos.unit or "").strip()
        if unit.lower() == "section" or not (pos.description or "").strip():
            continue
        positions.append(
            {
                "id": str(pos.id),
                "ordinal": pos.ordinal or "",
                "description": (pos.description or "").strip(),
                "description_raw": raw_descriptions.get(str(pos.id), pos.description or ""),
                "unit": unit,
                "quantity": float(pos.quantity or 0),
                "unit_rate": float(pos.unit_rate or 0),
                "total": float(pos.total or 0),
                "parent_id": str(pos.parent_id) if pos.parent_id else None,
                "metadata": dict(pos.metadata or {}),
            }
        )
    return boq, positions, list(boqs)


async def handle_analyze_boq_coverage(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Full-bill discipline/package coverage analysis - every leaf line classified."""
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        from app.modules.schedule.linear_bg import SMR_PHASES, classify_smr_phase

        phase_stats: dict[str, dict[str, Any]] = {
            p.code: {
                "order": p.order,
                "title": p.title_bg.replace("Част: ", ""),
                "lines": 0,
                "priced": 0,
                "total_eur": 0.0,
            }
            for p in SMR_PHASES
        }
        unclassified: list[dict[str, Any]] = []
        unclassified_total = 0.0
        for p in positions:
            phase = classify_smr_phase(p["description"], "")
            st = phase_stats[phase.code]
            st["lines"] += 1
            st["total_eur"] = round(st["total_eur"] + p["total"], 2)
            if p["unit_rate"]:
                st["priced"] += 1
            # Finishes is the classifier's fallback - count lines that hit no
            # phase keyword at all so the model sees the unanchored share.
            if phase.code == "phase_11_finishes" and not any(
                ph.keywords_re.search(p["description"]) for ph in SMR_PHASES
            ):
                unclassified.append({"ordinal": p["ordinal"], "description": p["description"][:80]})
                unclassified_total += p["total"]

        present = [s for s in phase_stats.values() if s["lines"] > 0]
        missing = [
            {"order": s["order"], "package": s["title"]}
            for s in sorted(phase_stats.values(), key=lambda x: x["order"])
            if s["lines"] == 0
        ]
        # Under-represented: a package carrying <0.5% of bill value while being
        # structurally expected (instalations/roof on any building-type bill).
        grand = sum(s["total_eur"] for s in present) or 1.0
        thin = [
            {"order": s["order"], "package": s["title"], "lines": s["lines"], "share_pct": round(100 * s["total_eur"] / grand, 2)}
            for s in sorted(present, key=lambda x: x["order"])
            if s["total_eur"] / grand < 0.005
        ]
        return {
            "renderer": "boq_coverage",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "leaf_lines": len(positions),
                "grand_total_eur": round(grand, 2),
                "phases": [
                    {
                        "order": s["order"],
                        "package": s["title"],
                        "lines": s["lines"],
                        "priced": s["priced"],
                        "total_eur": s["total_eur"],
                    }
                    for s in sorted(present, key=lambda x: x["order"])
                ],
                "missing_packages": missing,
                "thin_packages": thin,
                "unclassified_lines": len(unclassified),
                "unclassified_total_eur": round(unclassified_total, 2),
                "unclassified_share_pct": round(100 * unclassified_total / grand, 2) if grand else 0.0,
                "unclassified_sample": unclassified[:15],
            },
            "summary": (
                f"КСС '{boq.name}': {len(positions)} leaf lines in {len(present)}/12 "
                f"packages, {len(missing)} packages absent "
                f"({', '.join(m['package'] for m in missing) or 'none'}), "
                f"{len(thin)} thin (<0.5% of value), {len(unclassified)} unclassified lines "
                f"(€{round(unclassified_total, 2)} — counted inside довършителни)."
            ),
        }
    except Exception as exc:
        logger.exception("handle_analyze_boq_coverage failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# Expected unit families per SMR phase - measurable work must be measured in
# its dimension, not in бр. A line in a 'wrong' family is flagged for review,
# never rewritten - the operator may legitimately price per бр (точка).
_PHASE_UNIT_FAMILIES: dict[str, set[str]] = {
    "phase_03_earthworks": {"m3", "m2", "t", "m"},
    "phase_04_structure": {"m3", "kg", "t", "m2", "m"},
    "phase_05_masonry": {"m2", "m3", "m"},
    "phase_06_roof_wp": {"m2", "m"},
    "phase_07_facade_joinery": {"m2", "pcs", "m"},
    "phase_08_vik": {"m", "pcs", "set"},
    "phase_09_electro": {"m", "pcs", "set", "kg"},
    "phase_10_hvac": {"m", "pcs", "set"},
    "phase_11_finishes": {"m2", "m", "kg", "pcs"},
    "phase_12_landscaping": {"m2", "m", "pcs", "m3"},
}
_MEASURABLE_WORK_RX = None  # built lazily


async def handle_audit_boq_units(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Flag leaf lines whose unit fights the work they describe."""
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        import re as _re
        from app.modules.schedule.linear_bg import BG_UNIT_ALIASES, classify_smr_phase

        global _MEASURABLE_WORK_RX
        if _MEASURABLE_WORK_RX is None:
            _MEASURABLE_WORK_RX = _re.compile(
                r"изкоп|насип|бетон|армировк|кофраж|зидар|мазилк|замазк|шпакловк|"
                r"настилк|облицовк|покрив|хидроизолац|топлоизолац|фасад|тръб|кабел|"
                r"асфалт|бордюр|тротоар|паваж",
                _re.IGNORECASE,
            )

        flags: list[dict[str, Any]] = []
        no_unit = 0
        zero_qty = 0
        pcs_measurable = 0
        family_mismatch = 0
        for p in positions:
            u_raw = p["unit"].strip().lower()
            u = BG_UNIT_ALIASES.get(u_raw, u_raw)
            issues: list[str] = []
            if not u_raw:
                issues.append("no_unit")
                no_unit += 1
            if p["quantity"] <= 0:
                issues.append("zero_qty")
                zero_qty += 1
            measurable = bool(_MEASURABLE_WORK_RX.search(p["description"]))
            if measurable and u == "pcs":
                issues.append("measurable_work_priced_per_pcs")
                pcs_measurable += 1
            phase = classify_smr_phase(p["description"], "")
            expected = _PHASE_UNIT_FAMILIES.get(phase.code)
            if u_raw and expected and u not in expected and measurable:
                issues.append(f"unit_family_mismatch_expect:{ '/'.join(sorted(expected)) }")
                family_mismatch += 1
            if issues:
                flags.append(
                    {
                        "id": p["id"],
                        "ordinal": p["ordinal"],
                        "description": p["description"][:90],
                        "unit": p["unit"],
                        "quantity": p["quantity"],
                        "issues": issues,
                    }
                )
        limit = min(max(int(args.get("limit") or 200), 1), 1000)
        return {
            "renderer": "boq_audit",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "leaf_lines": len(positions),
                "flagged": len(flags),
                "counts": {
                    "no_unit": no_unit,
                    "zero_qty": zero_qty,
                    "measurable_work_priced_per_pcs": pcs_measurable,
                    "unit_family_mismatch": family_mismatch,
                },
                "flags": flags[:limit],
                "truncated": len(flags) > limit,
            },
            "summary": (
                f"Unit audit '{boq.name}': {len(flags)}/{len(positions)} leaf lines flagged "
                f"({no_unit} no unit, {zero_qty} zero qty, {pcs_measurable} measurable work "
                f"per бр, {family_mismatch} unit-family mismatches)."
            ),
        }
    except Exception as exc:
        logger.exception("handle_audit_boq_units failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_audit_boq_prices(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Verify committed rates against the canonized corpus median - read-only."""
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        from sqlalchemy import text as _sql

        from app.modules.cost_match.matcher import _fold_unit_key, normalize_text
        from app.modules.costs.matcher import compute_canon_price

        # One corpus pull: normalized description+unit -> rate pool (Tier-1
        # literal twins only - the canon never mixes lookalikes into a median).
        corpus_rows = (
            await session.execute(
                _sql(
                    "SELECT description, unit, rate::numeric AS eur_rate FROM oe_costs_item "
                    "WHERE is_active AND rate ~ '^\\d+(\\.\\d+)?$' AND rate::numeric > 0"
                )
            )
        ).mappings().all()
        pool: dict[tuple[str, str], list[float]] = {}
        for r in corpus_rows:
            key = (normalize_text(r["description"]), _fold_unit_key(r["unit"] or ""))
            rate = float(r["eur_rate"])
            bucket = pool.setdefault(key, [])
            if rate not in bucket:
                bucket.append(rate)

        threshold = float(args.get("max_divergence_pct") or 25.0)
        flagged: list[dict[str, Any]] = []
        checked = 0
        no_corpus = 0
        confirmed = 0
        for p in positions:
            if not p["unit_rate"]:
                continue
            key = (normalize_text(p["description"]), _fold_unit_key(p["unit"]))
            rates = pool.get(key)
            if not rates:
                no_corpus += 1
                continue
            checked += 1
            median = compute_canon_price(rates)
            if median is None or median <= 0:
                continue
            div_pct = (p["unit_rate"] - median) / median * 100.0
            if abs(div_pct) > threshold:
                flagged.append(
                    {
                        "id": p["id"],
                        "ordinal": p["ordinal"],
                        "description": p["description"][:90],
                        "unit": p["unit"],
                        "committed_rate": round(p["unit_rate"], 2),
                        "canon_median": round(median, 2),
                        "divergence_pct": round(div_pct, 1),
                        "candidates": len(rates),
                    }
                )
            else:
                confirmed += 1
        flagged.sort(key=lambda x: -abs(x["divergence_pct"]))
        limit = min(max(int(args.get("limit") or 200), 1), 1000)
        return {
            "renderer": "boq_audit",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "priced_lines_checked": checked,
                "confirmed_within_pct": confirmed,
                "no_literal_corpus_match": no_corpus,
                "threshold_pct": threshold,
                "flagged": len(flagged),
                "flags": flagged[:limit],
                "truncated": len(flagged) > limit,
                "note": (
                    "Median = canonized literal-twin pool (min/max trimmed at >=5). "
                    "Lines without an identical corpus twin are reported as "
                    "no_literal_corpus_match - never guessed. Fixes go through "
                    "propose_boq_update_position; this tool writes nothing."
                ),
            },
            "summary": (
                f"Price audit '{boq.name}': {checked} lines had literal corpus twins - "
                f"{confirmed} within {threshold}% of canon median, {len(flagged)} flagged"
                + (f" (top: {flagged[0]['ordinal']} at {flagged[0]['divergence_pct']}%)" if flagged else "")
                + f", {no_corpus} lines had no literal corpus match."
            ),
        }
    except Exception as exc:
        logger.exception("handle_audit_boq_prices failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_audit_boq_descriptions(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Flag stub/placeholder/misfiled descriptions and same-desc-different-price rows."""
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        import re as _re

        from app.modules.cost_match.matcher import normalize_text

        stub = [
            {"id": p["id"], "ordinal": p["ordinal"], "description": p["description"], "issue": "stub_<10_chars"}
            for p in positions
            if len(p["description"]) < 10
        ]
        placeholder_rx = _re.compile(
            r"^(xxx|n/?a|todo|тбд|допълва се|неизвестн|смр|работи|маркировка|poz\.?\s*\d*)$",
            _re.IGNORECASE,
        )
        placeholder = [
            {"id": p["id"], "ordinal": p["ordinal"], "description": p["description"][:90], "issue": "placeholder_text"}
            for p in positions
            if placeholder_rx.match(p["description"].strip())
        ]
        header_misfiled = [
            {"id": p["id"], "ordinal": p["ordinal"], "description": p["description"][:90], "issue": "structural_header_priced_as_leaf"}
            for p in positions
            if p["unit_rate"]
            and len(p["description"]) > 3
            and p["description"] == p["description"].upper()
            and _re.match(r"^(част|етап|смр|вид работи|общи|подобект)", p["description"].strip(), _re.IGNORECASE)
        ]
        # Identical descriptions carrying different prices - canon preserves
        # them deliberately (same work, different context), but the operator
        # should confirm the split is intentional, not a copy drift.
        by_desc: dict[str, set[float]] = {}
        first_of: dict[str, dict[str, Any]] = {}
        for p in positions:
            key = normalize_text(p["description"])
            if not key or not p["unit_rate"]:
                continue
            by_desc.setdefault(key, set()).add(round(p["unit_rate"], 2))
            first_of.setdefault(key, p)
        desc_conflicts = [
            {
                "ordinal": first_of[k]["ordinal"],
                "description": first_of[k]["description"][:90],
                "distinct_rates": sorted(v),
                "issue": "same_description_different_prices",
            }
            for k, v in by_desc.items()
            if len(v) > 1
        ]
        flags = stub + placeholder + header_misfiled + desc_conflicts
        limit = min(max(int(args.get("limit") or 200), 1), 1000)
        return {
            "renderer": "boq_audit",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "leaf_lines": len(positions),
                "flagged": len(flags),
                "counts": {
                    "stub_<10_chars": len(stub),
                    "placeholder_text": len(placeholder),
                    "structural_header_priced_as_leaf": len(header_misfiled),
                    "same_description_different_prices": len(desc_conflicts),
                },
                "flags": flags[:limit],
                "truncated": len(flags) > limit,
            },
            "summary": (
                f"Description audit '{boq.name}': {len(flags)}/{len(positions)} flagged "
                f"({len(stub)} stubs, {len(placeholder)} placeholders, "
                f"{len(header_misfiled)} misfiled headers, {len(desc_conflicts)} "
                f"same-desc-different-price groups)."
            ),
        }
    except Exception as exc:
        logger.exception("handle_audit_boq_descriptions failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# ── Reach tools: resolution, lifecycle, index health, web, changelog ──────
# Fix the workflow holes the assistant surfaced in its own capability audit:
# rotting project ids (F1), invisible apply-feed (F8), silent index gaps
# (F4), no single-position read (F9), no changelog (F2), no outside-world
# reach (web), and no one-call project health composite.


async def handle_resolve_project(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Name/code/UUID-fragment -> candidate projects. Call BEFORE project tools."""
    try:
        from sqlalchemy import or_, select

        from app.modules.projects.models import Project

        query = (args.get("query") or args.get("name") or args.get("code") or "").strip()
        if not query:
            return {"renderer": "error", "data": {"error": "empty query"}, "summary": "Error: empty query"}
        cond = or_(
            Project.name.ilike(f"%{query}%"),
            Project.project_code.ilike(f"%{query}%"),
        )
        try:
            cond = or_(cond, Project.id == uuid.UUID(query))
        except ValueError:
            pass
        stmt = select(Project.id, Project.name, Project.project_code, Project.status, Project.currency).where(cond).limit(10)
        rows = (await session.execute(stmt)).mappings().all()
        visible = []
        for r in rows:
            try:
                await _require_project_access(session, r["id"], user_id)
            except ToolAuthError:
                continue
            visible.append(
                {
                    "project_id": str(r["id"]),
                    "name": r["name"],
                    "code": r["project_code"] or "",
                    "status": r["status"] or "",
                    "currency": r["currency"] or "EUR",
                }
            )
        # 'rel3000test' was a BOQ name, not a project name — the exact trap
        # this tool exists for. When no project matches, look up matching
        # bill names and surface their parent projects.
        if not visible:
            from app.modules.boq.models import BOQ

            boq_rows = (
                await session.execute(
                    select(BOQ.id, BOQ.name, BOQ.project_id).where(BOQ.name.ilike(f"%{query}%")).limit(10)
                )
            ).mappings().all()
            for br in boq_rows:
                proj = await session.get(Project, br["project_id"])
                if proj is None:
                    continue
                try:
                    await _require_project_access(session, br["project_id"], user_id)
                except ToolAuthError:
                    continue
                visible.append(
                    {
                        "project_id": str(br["project_id"]),
                        "name": proj.name,
                        "code": proj.project_code or "",
                        "status": proj.status or "",
                        "currency": proj.currency or "EUR",
                        "matched_via": f"boq '{br['name']}'",
                        "boq_id": str(br["id"]),
                    }
                )
        return {
            "renderer": "generic_table",
            "data": visible,
            "summary": (
                f"{len(visible)} accessible projects matching '{query}'"
                + (" (via bill name)" if visible and "matched_via" in visible[0] else "")
                + ("" if visible else " — ask the user for the exact name or code")
            ),
        }
    except Exception as exc:
        logger.exception("handle_resolve_project failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_position(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """One BOQ line by position_id, or by ordinal inside a project/bill (F9)."""
    try:
        from sqlalchemy import select

        from app.modules.boq.models import Position

        raw_id = (args.get("position_id") or "").strip()
        position = None
        if raw_id:
            try:
                pid = _parse_uuid(raw_id, "position_id")
                position = await session.get(Position, pid)
            except ToolAuthError:
                position = None
            if position is None:
                return {"renderer": "error", "data": {"error": "position_not_found"}, "summary": "Position not found"}
        else:
            ordinal = (args.get("ordinal") or "").strip()
            if not ordinal:
                return {"renderer": "error", "data": {"error": "need position_id or ordinal"}, "summary": "Error: need position_id or ordinal"}
            loaded = await _load_boq_positions(session, args, user_id)
            if isinstance(loaded, dict):
                return loaded
            _boq, positions, _boqs = loaded
            hits = [p for p in positions if p["ordinal"] == ordinal]
            if not hits:
                # Sections are excluded from the leaf list — the ordinal may
                # exist on a header. Resolve against ALL rows: a section hit
                # returns its leaf range; a true miss returns the bill's real
                # ordinal scheme so the next call lands.
                rows = (
                    (
                        await session.execute(
                            select(Position).where(Position.boq_id == _boq.id).order_by(Position.sort_order)
                        )
                    )
                    .scalars()
                    .all()
                )
                sec_rows = [r for r in rows if (r.unit or "").strip().lower() == "section"]
                leaf_ords = [p["ordinal"] for p in positions if p["ordinal"]]
                same = [r for r in rows if (r.ordinal or "") == ordinal]
                if same and all((r.unit or "").strip().lower() == "section" for r in same):
                    sec = same[0]
                    hi = next((s.sort_order for s in sec_rows if s.sort_order > sec.sort_order), None)
                    leaves = [
                        r
                        for r in rows
                        if r.sort_order > sec.sort_order
                        and (hi is None or r.sort_order < hi)
                        and (r.unit or "").strip().lower() != "section"
                    ]
                    leaf_list = [r.ordinal or "" for r in leaves]
                    hint = (
                        f"'{ordinal}' is a section header - its leaf positions "
                        f"are {', '.join(leaf_list[:20])}{'...' if len(leaf_list) > 20 else ''}. "
                        "Call get_position with a leaf ordinal, or search_boq_positions."
                        if leaf_list
                        else f"'{ordinal}' is a grouping header with no direct leaves - a subsection or the leaf rows follow it. Use search_boq_positions or get_boq_items to descend."
                    )
                    return {
                        "renderer": "generic_table",
                        "data": {
                            "is_section": True,
                            "ordinal": sec.ordinal or "",
                            "description": sec.description or "",
                            "leaf_ordinals": leaf_list,
                            "hint": hint,
                        },
                        "summary": (
                            f"'{ordinal}' is section «{(sec.description or '')[:60]}» - "
                            f"{len(leaves)} leaf positions "
                            f"({leaf_list[0]}..{leaf_list[-1] if leaf_list else '-'})"
                            if leaf_list
                            else f"'{ordinal}' is an empty section «{(sec.description or '')[:60]}»"
                        ),
                    }
                suffix = [o for o in leaf_ords if o.endswith("." + ordinal)]
                return {
                    "renderer": "error",
                    "data": {
                        "error": "position_not_found",
                        "ordinal": ordinal,
                        "leaf_ordinals_sample": leaf_ords[:6] + (["..."] if len(leaf_ords) > 9 else []) + leaf_ords[-3:],
                        "sections": [
                            {"ordinal": s.ordinal or "", "title": (s.description or "")[:60]}
                            for s in sec_rows[:15]
                        ],
                        "suffix_suggestions": suffix[:10],
                    },
                    "summary": (
                        f"Ordinal '{ordinal}' not found. Leaf ordinals run "
                        f"{leaf_ords[0]}..{leaf_ords[-1]} across {len(sec_rows)} sections."
                        + (f" Did you mean one of {suffix[:5]}?" if suffix else "")
                    )
                    if leaf_ords
                    else f"Ordinal '{ordinal}' not found - bill has no leaf positions",
                }
            if len(hits) > 1:
                # Ordinals repeat across sections — attach each hit's section
                # (by sort_order containment) so the caller can disambiguate.
                rows = (
                    (
                        await session.execute(
                            select(Position).where(Position.boq_id == _boq.id).order_by(Position.sort_order)
                        )
                    )
                    .scalars()
                    .all()
                )
                sec_rows = [r for r in rows if (r.unit or "").strip().lower() == "section"]
                by_id = {str(r.id): r for r in rows}
                ctx = []
                for h in hits:
                    row = by_id.get(h["id"])
                    sec = (
                        next(
                            (s for s in reversed(sec_rows) if row and s.sort_order < row.sort_order),
                            None,
                        )
                        if row
                        else None
                    )
                    ctx.append(
                        {
                            "position_id": h["id"],
                            "ordinal": h["ordinal"],
                            "section": f"{sec.ordinal}: {(sec.description or '')[:50]}" if sec else None,
                            "description": h["description"][:60],
                        }
                    )
                return {
                    "renderer": "error",
                    "data": {"error": "ordinal_ambiguous", "ordinal": ordinal, "candidates": ctx},
                    "summary": f"Ordinal '{ordinal}' appears {len(hits)} times: " + "; ".join(
                        f"{c['ordinal']} in {c['section'] or '?'}" for c in ctx[:5]
                    ),
                }
            position = await session.get(Position, _parse_uuid(hits[0]["id"], "position_id"))
        if position is None:
            return {"renderer": "error", "data": {"error": "position_not_found"}, "summary": "Position not found"}
        try:
            boq = await session.get(__import__("app.modules.boq.models", fromlist=["BOQ"]).BOQ, position.boq_id)
            if boq is not None:
                await _require_project_access(session, boq.project_id, user_id)
        except ToolAuthError as te:
            return _auth_error(str(te))
        md = position.metadata_ or {}
        return {
            "renderer": "generic_table",
            "data": {
                "position_id": str(position.id),
                "boq_id": str(position.boq_id),
                "ordinal": position.ordinal or "",
                "description": position.description or "",
                "unit": position.unit or "",
                "quantity": float(position.quantity or 0),
                "unit_rate": float(position.unit_rate or 0),
                "total": float(position.total or 0),
                "is_section": bool((position.unit or "").strip().lower() == "section"),
                "parent_id": str(position.parent_id) if position.parent_id else None,
                "price_source": (md.get("price_basis") or md.get("source") or ""),
                "has_price_suggestion": bool(md.get("price_suggestion")),
                "has_analysis": bool(md.get("analysis") or md.get("norm")),
            },
            "summary": f"поз. {position.ordinal}: {(position.description or '')[:70]} = {position.unit_rate} × {position.quantity} {position.unit}",
        }
    except Exception as exc:
        logger.exception("handle_get_position failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_list_pending_actions(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """The apply-feed the assistant was blind to (F8): proposals waiting on a person."""
    try:
        from sqlalchemy import select

        from app.modules.erp_chat.models import ChatAction

        status_filter = (args.get("status") or "").strip().lower() or None
        stmt = select(ChatAction).where(ChatAction.requested_by == _parse_uuid(user_id, "user_id"))
        project_id = (args.get("project_id") or "").strip()
        if project_id:
            try:
                stmt = stmt.where(ChatAction.project_id == _parse_uuid(project_id, "project_id"))
            except ToolAuthError:
                return _auth_error("invalid project_id")
        if status_filter:
            # An unknown status filter used to silently return zero rows -
            # the caller (the assistant lane) read that as "no cards exist"
            # and re-ran a 220s write lane, minting duplicate batches
            # (measured live: 24 + 25 pending proposals on the same 168
            # lines). Refuse loudly with the valid enum instead.
            from app.modules.erp_chat.actions.service import STATUSES

            wanted = [s.strip() for s in status_filter.split(",") if s.strip()]
            unknown = [s for s in wanted if s not in STATUSES]
            if unknown:
                return {
                    "renderer": "error",
                    "data": {
                        "error": "unknown_status",
                        "unknown": unknown,
                        "valid": list(STATUSES),
                    },
                    "summary": (
                        f"Unknown action status {unknown}; valid: "
                        f"{', '.join(STATUSES)} (default shows proposed + failed)"
                    ),
                }
            stmt = stmt.where(ChatAction.status.in_(wanted))
        else:
            stmt = stmt.where(ChatAction.status.in_(["proposed", "failed"]))
        stmt = stmt.order_by(ChatAction.created_at.desc())
        limit = min(max(int(args.get("limit") or 25), 1), 100)
        rows = (await session.execute(stmt.limit(limit))).scalars().all()
        data = [
            {
                "action_id": str(a.id),
                "action_type": a.action_type,
                "status": a.status,
                "title": a.title,
                "summary": (a.summary or "")[:160],
                "target": a.target_entity_type or "",
                "created_at": a.created_at.isoformat() if a.created_at else "",
                "error_code": a.error_code or "",
                "batch_id": a.batch_id or "",
            }
            for a in rows
        ]
        return {
            "renderer": "generic_table",
            "data": data,
            "summary": f"{len(data)} proposals awaiting a person ({status_filter or 'proposed|failed'})",
        }
    except Exception as exc:
        logger.exception("handle_list_pending_actions failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_get_action_status(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Did the operator apply / reject / revert a card? (F8)"""
    try:
        from app.modules.erp_chat.models import ChatAction

        action = await session.get(ChatAction, _parse_uuid(args.get("action_id"), "action_id"))
        if action is None or str(action.requested_by) != user_id:
            return {"renderer": "error", "data": {"error": "action_not_found"}, "summary": "Action not found"}
        return {
            "renderer": "generic_table",
            "data": {
                "action_id": str(action.id),
                "action_type": action.action_type,
                "status": action.status,
                "title": action.title,
                "created_at": action.created_at.isoformat() if action.created_at else "",
                "decided_at": action.decided_at.isoformat() if action.decided_at else "",
                "decision_note": action.decision_note or "",
                "applied_entity_id": action.applied_entity_id or "",
                "error": action.error or "",
                "reverted_at": action.reverted_at.isoformat() if action.reverted_at else "",
            },
            "summary": f"Action '{action.title}' is {action.status}",
        }
    except Exception as exc:
        logger.exception("handle_get_action_status failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_index_health(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Semantic-index coverage vs table rows — a silent zero-hit becomes loud (F4)."""
    try:
        from sqlalchemy import text as _sql

        from app.core.vector_index import all_collection_status

        status = all_collection_status()
        collections = status.get("multi_collection") or {}
        # Table-side counts for the collections the model relies on most.
        table_counts: dict[str, int] = {}
        for coll, table in (
            ("oe_boq_positions", "oe_boq_position"),
            ("oe_documents", "oe_documents_document"),
            ("oe_costs", "oe_costs_item"),
        ):
            try:
                table_counts[coll] = int(
                    (await session.execute(_sql(f"SELECT count(*) FROM {table}"))).scalar() or 0
                )
            except Exception:
                pass
        data = []
        for name, meta in collections.items():
            vecs = int(meta.get("vectors_count") or 0)
            rows = table_counts.get(name)
            coverage = round(100.0 * vecs / rows, 1) if rows else None
            state = "ready" if vecs > 0 else "NOT INDEXED"
            if rows and vecs and coverage is not None and coverage < 50:
                state = f"partial ({coverage}%)"
            data.append(
                {
                    "collection": name,
                    "module": meta.get("label") or name,
                    "vectors": vecs,
                    "table_rows": rows,
                    "state": state,
                }
            )
        unindexed = [d["collection"] for d in data if d["vectors"] == 0]
        return {
            "renderer": "generic_table",
            "data": data,
            "summary": (
                f"{len(data)} collections: {len(data) - len(unindexed)} indexed, "
                + (f"NOT INDEXED: {', '.join(unindexed)}" if unindexed else "all have vectors")
            ),
        }
    except Exception as exc:
        logger.exception("handle_index_health failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_recent_boq_changes(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """'What changed in this bill since X' — the changelog read (F2)."""
    try:
        from sqlalchemy import text as _sql

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as te:
            return _auth_error(str(te))
        hours = min(max(float(args.get("hours") or 72), 1), 24 * 90)
        limit = min(max(int(args.get("limit") or 50), 1), 300)
        boq_clause = ""
        params: dict[str, Any] = {"pid": str(pid), "lim": limit}
        if (args.get("boq_id") or "").strip():
            boq_clause = "AND boq_id = :boq"
            params["boq"] = (args.get("boq_id") or "").strip()
        rows = (
            await session.execute(
                _sql(
                    f"SELECT action, target_type, target_id, description, changes, created_at "
                    f"FROM oe_boq_activity_log WHERE project_id = :pid {boq_clause} "
                    f"AND created_at > now() - make_interval(hours => {int(hours)}) "
                    f"ORDER BY created_at DESC LIMIT :lim"
                ),
                params,
            )
        ).mappings().all()
        data = [
            {
                "action": r["action"],
                "target": f"{r['target_type']}:{str(r['target_id'])[:8]}",
                "description": (r["description"] or "")[:140],
                "changes": r["changes"],
                "at": r["created_at"].isoformat() if r["created_at"] else "",
            }
            for r in rows
        ]
        return {
            "renderer": "generic_table",
            "data": data,
            "summary": f"{len(data)} BOQ changes in the last {int(hours)}h",
        }
    except Exception as exc:
        logger.exception("handle_recent_boq_changes failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_project_health(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """One-call composite: priced coverage, risks, schedule staleness, pending actions."""
    try:
        from sqlalchemy import text as _sql

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as te:
            return _auth_error(str(te))
        out: dict[str, Any] = {"project_id": str(pid)}
        # boq_id scopes the position block to that one bill. Without it the
        # aggregate runs over every BOQ in the project, which callers read as
        # the current bill's numbers (6,473 lines reported for a 998-line KCC).
        boq_raw = str(args.get("boq_id") or "").strip()
        boq_scope = str(_parse_uuid(boq_raw, "boq_id")) if boq_raw else None
        out["scope"] = "boq" if boq_scope else "project"
        if boq_scope:
            out["boq_id"] = boq_scope
        # quantity/unit_rate/total are varchar on this table; sections are the
        # rows whose unit literally reads 'section'. Numeric predicates go
        # through a regex guard before the cast.
        row = (
            await session.execute(
                _sql(
                    "SELECT count(*) AS leaf, "
                    "count(*) FILTER (WHERE p.unit_rate ~ '^\\d+(\\.\\d+)?$' AND p.unit_rate::numeric > 0) AS priced, "
                    "coalesce(sum(p.total::numeric) FILTER (WHERE p.total ~ '^\\d+(\\.\\d+)?$'), 0) AS value "
                    "FROM oe_boq_position p JOIN oe_boq_boq b ON b.id = p.boq_id "
                    "WHERE b.project_id = :pid AND coalesce(p.unit,'') NOT ILIKE 'section'"
                    + (" AND p.boq_id = :boq" if boq_scope else "")
                ),
                {"pid": str(pid), **({"boq": boq_scope} if boq_scope else {})},
            )
        ).mappings().first()
        out["boq"] = {
            "leaf_lines": int(row["leaf"]),
            "priced": int(row["priced"]),
            "unpriced": int(row["leaf"]) - int(row["priced"]),
            "priced_pct": round(100 * row["priced"] / row["leaf"], 1) if row["leaf"] else None,
            "value_eur": float(row["value"]),
        }
        try:
            out["open_risks"] = int(
                (
                    await session.execute(
                        _sql(
                            "SELECT count(*) FROM oe_risk_register WHERE project_id = :pid "
                            "AND coalesce(status,'') NOT IN ('closed','retired','mitigated')"
                        ),
                        {"pid": str(pid)},
                    )
                ).scalar()
                or 0
            )
        except Exception:
            out["open_risks"] = 0
        acts = (
            await session.execute(
                _sql(
                    "SELECT count(*) AS n, "
                    "count(*) FILTER (WHERE coalesce(a.status,'') IN ('in_progress','started')) AS active, "
                    "max(a.end_date) AS last_plan FROM oe_schedule_activity a "
                    "JOIN oe_schedule_schedule s ON s.id = a.schedule_id WHERE s.project_id = :pid"
                ),
                {"pid": str(pid)},
            )
        ).mappings().first()
        out["schedule"] = {"activities": int(acts["n"]), "active": int(acts["active"]), "last_planned_end": str(acts["last_plan"] or "")}
        out["pending_actions"] = int(
            (
                await session.execute(
                    _sql(
                        "SELECT count(*) FROM oe_erp_chat_action WHERE project_id = :pid AND status IN ('proposed','failed')"
                    ),
                    {"pid": str(pid)},
                )
            ).scalar()
            or 0
        )
        val = (
            await session.execute(
                _sql(
                    "SELECT count(*) AS n, max(score) AS top_score, max(created_at) AS latest "
                    "FROM oe_validation_report WHERE project_id = :pid"
                ),
                {"pid": str(pid)},
            )
        ).mappings().first()
        out["validation"] = {"reports": int(val["n"]), "top_score": val["top_score"], "latest": str(val["latest"] or "")}
        flags = []
        if out["boq"]["unpriced"]:
            flags.append(f"{out['boq']['unpriced']} unpriced leaf lines")
        if not out["open_risks"]:
            flags.append("risk register is empty")
        if not out["schedule"]["activities"]:
            flags.append("schedule has no activities")
        if out["pending_actions"]:
            flags.append(f"{out['pending_actions']} proposals await a person")
        out["health_flags"] = flags
        return {
            "renderer": "generic_table",
            "data": out,
            "summary": " | ".join(flags) if flags else "Project looks healthy",
        }
    except Exception as exc:
        logger.exception("handle_project_health failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_web_search(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Advisory web search — Brave→Reserp→DuckDuckGo, no corpus writes ever."""
    try:
        import httpx

        from app.config import get_settings
        from app.modules.cost_match.webverify import _run_search

        query = (args.get("query") or "").strip()
        if not query:
            return {"renderer": "error", "data": {"error": "empty query"}, "summary": "Error: empty query"}
        limit = min(max(int(args.get("limit") or 6), 1), 10)
        settings = get_settings()
        async with httpx.AsyncClient() as client:
            hits = await _run_search(
                query,
                getattr(settings, "web_search_provider", "") or "duckduckgo",
                getattr(settings, "web_search_key", "") or "",
                client,
                reserp_key=getattr(settings, "reserp_api_key", "") or "",
            )
        data = [{"title": h["title"][:140], "url": h["url"], "snippet": h["snippet"][:280]} for h in hits[:limit]]
        return {
            "renderer": "generic_table",
            "data": data,
            "summary": f"{len(data)} web results for '{query}' (advisory — cite the URL, verify before relying)",
        }
    except Exception as exc:
        logger.exception("handle_web_search failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Web search unavailable: {exc}"}


async def handle_fetch_url(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Read one web page's visible text (hard-capped) — pairs with web_search."""
    try:
        import httpx

        from app.modules.cost_match.webverify import _run_fetch

        url = (args.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return {"renderer": "error", "data": {"error": "need an http(s) url"}, "summary": "Error: need an http(s) url"}
        async with httpx.AsyncClient() as client:
            text = await _run_fetch(url, client)
        return {
            "renderer": "generic_table",
            "data": {"url": url, "text": text[:6000]},
            "summary": f"Fetched {url} ({len(text)} chars, capped for the model)",
        }
    except Exception as exc:
        logger.exception("handle_fetch_url failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Fetch failed: {exc}"}


# ── Assistant memory: experience that survives the session ────────────────
# Per-user durable observations (operator preferences, project quirks,
# corrections learned the hard way). NEVER secrets, never prices — memory is
# context, not evidence. The table self-creates because a missing feature is
# worse than a lazy DDL.


_MEMORY_DDL = """
CREATE TABLE IF NOT EXISTS oe_erp_chat_memory (
    id BIGSERIAL PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    kind VARCHAR(24) NOT NULL DEFAULT 'note',
    content TEXT NOT NULL,
    project_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_erp_chat_memory_user ON oe_erp_chat_memory (user_id);
CREATE INDEX IF NOT EXISTS ix_erp_chat_memory_project ON oe_erp_chat_memory (project_id);
"""

async def _ensure_memory_table(session: AsyncSession) -> None:
    # Per-session probe, never a global flag: DDL runs inside the caller's
    # transaction, so a rolled-back turn must not leave the flag lying about
    # a table that does not exist for the next session.
    from sqlalchemy import text as _sql

    exists = (
        await session.execute(_sql("SELECT to_regclass('public.oe_erp_chat_memory') IS NOT NULL"))
    ).scalar()
    if exists:
        return
    for stmt in _MEMORY_DDL.split(";"):
        if stmt.strip():
            await session.execute(_sql(stmt))


async def handle_memory(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """recall / retain / forget durable observations for this operator."""
    try:
        from sqlalchemy import text as _sql

        await _ensure_memory_table(session)
        action = (args.get("action") or "recall").strip().lower()
        project_id = (args.get("project_id") or "").strip() or None
        if action == "retain":
            content = (args.get("content") or "").strip()
            if not content:
                return {"renderer": "error", "data": {"error": "content required"}, "summary": "Error: content required"}
            if len(content) > 2000:
                content = content[:2000]
            kind = (args.get("kind") or "note").strip()[:24] or "note"
            await session.execute(
                _sql(
                    "INSERT INTO oe_erp_chat_memory (user_id, kind, content, project_id) "
                    "VALUES (:u, :k, :c, :p)"
                ),
                {"u": user_id, "k": kind, "c": content, "p": project_id},
            )
            await session.flush()
            return {"renderer": "generic_table", "data": {"stored": True, "kind": kind}, "summary": f"Remembered ({kind})"}
        if action == "forget":
            mem_id = args.get("memory_id")
            if mem_id is None:
                return {"renderer": "error", "data": {"error": "memory_id required"}, "summary": "Error: memory_id required"}
            res = await session.execute(
                _sql("DELETE FROM oe_erp_chat_memory WHERE id = :i AND user_id = :u"),
                {"i": int(mem_id), "u": user_id},
            )
            await session.flush()
            return {
                "renderer": "generic_table",
                "data": {"deleted": res.rowcount > 0},
                "summary": "Forgotten" if res.rowcount else "Memory not found",
            }
        # recall
        query = (args.get("query") or "").strip()
        limit = min(max(int(args.get("limit") or 10), 1), 50)
        sql = (
            "SELECT id, kind, content, project_id, created_at FROM oe_erp_chat_memory "
            "WHERE user_id = :u"
        )
        params: dict[str, Any] = {"u": user_id, "lim": limit}
        if project_id:
            sql += " AND (project_id = :p OR project_id IS NULL)"
            params["p"] = project_id
        if query:
            sql += " AND content ILIKE :q"
            params["q"] = f"%{query}%"
        sql += " ORDER BY created_at DESC LIMIT :lim"
        rows = (await session.execute(_sql(sql), params)).mappings().all()
        data = [
            {
                "memory_id": r["id"],
                "kind": r["kind"],
                "content": r["content"],
                "project_id": r["project_id"] or "",
                "at": r["created_at"].isoformat() if r["created_at"] else "",
            }
            for r in rows
        ]
        return {
            "renderer": "generic_table",
            "data": data,
            "summary": f"{len(data)} memories" + (f" matching '{query}'" if query else ""),
        }
    except Exception as exc:
        logger.exception("handle_memory failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_linear_schedule(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """The Bulgarian Линеен график СМР for a project - phases, Акт events, crew/equipment/cashflow."""
    try:
        from app.modules.schedule.linear_bg import SMR_PHASES, compute_linear_schedule_analytics
        from app.modules.schedule.service import ScheduleService

        try:
            pid = _parse_uuid(await _resolve_project_id(session, args), "project_id")
            await _require_project_access(session, pid, user_id)
        except ToolAuthError as te:
            return _auth_error(str(te))
        svc = ScheduleService(session)
        schedules, _ = await svc.list_schedules_for_project(pid, limit=5)
        if not schedules:
            return {
                "renderer": "generic_table",
                "data": {"phases": [], "milestones": []},
                "summary": "No schedule for this project — generate the linear schedule from the BOQ first",
            }
        schedule = schedules[0]
        activities, _ = await svc.list_activities_for_schedule(schedule.id, limit=5000)
        analytics = compute_linear_schedule_analytics(activities=activities, bucket="auto")

        phases: dict[str, dict[str, Any]] = {}
        milestones: list[dict[str, Any]] = []
        for a in activities:
            atype = getattr(a, "activity_type", None) or "task"
            name = getattr(a, "name", "") or ""
            s = str(getattr(a, "start_date", "") or "")[:10]
            e = str(getattr(a, "end_date", "") or "")[:10]
            if atype == "milestone" or (name and ("Акт" in name or "акт" in name)):
                milestones.append({"name": name, "date": s, "type": atype})
                continue
            if atype != "task":
                continue
            key = (getattr(a, "wbs_code", None) or "").split(".")[0] or "other"
            st = phases.setdefault(key, {"lines": 0, "earliest": s, "latest": e})
            st["lines"] += 1
            if s and (not st["earliest"] or s < st["earliest"]):
                st["earliest"] = s
            if e and (not st["latest"] or e > st["latest"]):
                st["latest"] = e
        return {
            "renderer": "generic_table",
            "data": {
                "schedule_name": getattr(schedule, "name", "") or "",
                "activity_count": len(activities),
                "milestone_events": milestones,
                "phase_buckets": phases,
                "canonical_phases": [p.title_bg for p in SMR_PHASES],
                "analytics": {
                    k: v for k, v in analytics.items() if k in ("peak_workers", "total_man_hours", "calendar_days", "working_days", "start_date", "end_date", "total_cost_eur")
                },
            },
            "summary": (
                f"Линеен график '{getattr(schedule,'name','')}': {len(activities)} activities, "
                f"{len(milestones)} milestone events ({', '.join(m['name'] for m in milestones[:5]) or 'none'}), "
                f"peak {analytics.get('peak_workers', 0)} workers, {analytics.get('total_man_hours', 0)} ч.ч."
            ),
        }
    except Exception as exc:
        logger.exception("handle_linear_schedule failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_inspect_eop_tender(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Pull and parse all tender docs & rules for an EOP Tender ID."""
    try:
        from app.modules.boq.tender_package import inspect_eop_tender

        tender_id = str(args.get("tender_id") or "610421").strip()
        intel = inspect_eop_tender(tender_id, search_roots=args.get("search_roots"))
        return {
            "renderer": "generic_table",
            "data": intel,
            "summary": (
                f"EOP Tender {intel['tender_id']}: cap={intel['budget_cap_no_vat_eur']} EUR "
                f"(+{intel['contingency_pct']}% contingency), ceilings={intel['pricing_ceilings']}, "
                f"max_days={intel['schedule_constraints']['max_calendar_days']}, docs={intel['documents_count']}"
            ),
        }
    except Exception as exc:
        logger.exception("handle_inspect_eop_tender failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_read_eop_tender_document(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Read and search any document inside an EOP tender — dossier store first (all formats,
    incl. .doc/.docx/.xlsx/.xls and unpacked archives), live CAIS PDF path as fallback."""
    try:
        import asyncio as _asyncio

        tender_id = str(args.get("tender_id") or "").strip()
        if not tender_id:
            return {"renderer": "error", "data": {"error": "tender_id required"}, "summary": "Error: tender_id required"}

        from app.modules.boq.eop_dossier import read_dossier_document

        res = await _asyncio.to_thread(
            read_dossier_document,
            tender_id,
            args.get("doc_query"),
            args.get("section_or_keyword"),
        )
        if res.get("dossier_files"):
            return {
                "renderer": "generic_table",
                "data": res,
                "summary": (
                    f"Досие {res['tender_id']}: {res.get('documents_matched', 0)} документа съвпадат "
                    f"({res.get('dossier_files')} файла в досието) за '{args.get('section_or_keyword') or 'преглед'}'"
                ),
            }

        # No dossier yet — fall back to the live PDF path and hint the pull tool.
        from app.modules.boq.tender_package import read_eop_tender_document

        res = await _asyncio.to_thread(
            read_eop_tender_document,
            tender_id,
            args.get("doc_query"),
            args.get("section_or_keyword"),
        )
        res["hint"] = (
            "Живият път чете само PDF — за .doc/.docx/.xlsx/.xls и архиви "
            "извикай pull_eop_dossier(tender_id) първо."
        )
        return {
            "renderer": "generic_table",
            "data": res,
            "summary": f"EOP Tender {res['tender_id']}: read {res.get('documents_matched', 0)} PDF document(s) — pull_eop_dossier чете всички формати",
        }
    except Exception as exc:
        logger.exception("handle_read_eop_tender_document failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# This cluster's collation does not fold Cyrillic - PG ``lower()``/``ILIKE``
# leave 'ПРЕВОЗ' untouched (measured: lower('ПРЕВОЗ')='ПРЕВОЗ'), so
# case-insensitive corpus searches fold explicitly via translate() instead.
_FOLD_FROM = "ABCDEFGHIJKLMNOPQRSTUVWXYZАБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯ"
_FOLD_TO = "abcdefghijklmnopqrstuvwxyzабвгдежзийклмнопрстуфхцчшщъьюя"


async def handle_browse_norm_library(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Browse the 60 УСН/ТНС/СЕК books, kom headings, and norm family variants."""
    try:
        from sqlalchemy import text as _sql

        book_id = args.get("book_id")
        prefix = (args.get("prefix") or "").strip()
        query = (args.get("query") or "").strip().lower()

        if prefix:
            rows = (
                await session.execute(
                    _sql(
                        "SELECT t.jifwr, t.name, t.unit, t.book_id, b.name AS book_name, t.origin "
                        "FROM oe_norm_task t LEFT JOIN oe_norm_book b ON b.book_id = t.book_id "
                        "WHERE t.jifwr LIKE :p ORDER BY t.jifwr LIMIT 40"
                    ),
                    {"p": f"{prefix}%"},
                )
            ).mappings().all()
            return {
                "renderer": "generic_table",
                "data": [dict(r) for r in rows],
                "summary": f"{len(rows)} СЕК/УСН norms under prefix '{prefix}'",
            }
        if book_id is not None:
            koms = (
                await session.execute(
                    _sql(
                        "SELECT DISTINCT k.shif, k.name FROM oe_norm_kom k "
                        "WHERE EXISTS ("
                        "SELECT 1 FROM oe_norm_task t "
                        "WHERE t.book_id = :b AND t.jifwr LIKE k.shif || '%'"
                        ") ORDER BY k.shif LIMIT 50"
                    ),
                    {"b": int(book_id)},
                )
            ).mappings().all()
            tasks = (
                await session.execute(
                    _sql("SELECT jifwr, name, unit FROM oe_norm_task WHERE book_id = :b ORDER BY jifwr LIMIT 50"),
                    {"b": int(book_id)},
                )
            ).mappings().all()
            return {
                "renderer": "generic_table",
                "data": {"book_id": int(book_id), "headings": [dict(k) for k in koms], "sample_norms": [dict(t) for t in tasks]},
                "summary": f"Book {book_id}: {len(koms)} headings, {len(tasks)} sample norms",
            }
        if query:
            koms = (
                await session.execute(
                    _sql(
                        "SELECT k.shif, k.name, "
                        "(SELECT min(t.book_id) FROM oe_norm_task t WHERE t.jifwr LIKE k.shif || '%') AS book_id "
                        f"FROM oe_norm_kom k WHERE translate(k.name, '{_FOLD_FROM}', '{_FOLD_TO}') LIKE :q "
                        "ORDER BY k.shif LIMIT 30"
                    ),
                    {"q": f"%{query}%"},
                )
            ).mappings().all()
            return {
                "renderer": "generic_table",
                "data": [dict(k) for k in koms],
                "summary": f"{len(koms)} norm group headings matching '{query}'",
            }
        books = (
            await session.execute(
                _sql(
                    "SELECT b.book_id, b.name, count(t.jifwr) AS norm_count "
                    "FROM oe_norm_book b LEFT JOIN oe_norm_task t ON t.book_id = b.book_id "
                    "GROUP BY b.book_id, b.name ORDER BY b.book_id"
                )
            )
        ).mappings().all()
        return {
            "renderer": "generic_table",
            "data": [dict(b) for b in books],
            "summary": f"{len(books)} canonical УСН/ТНС/СЕК norm books",
        }
    except Exception as exc:
        logger.exception("handle_browse_norm_library failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_generate_eop_tender_package(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Adapt a BOQ to an EOP tender's rules, generate the 5 files, and run the ZOP Commission Disqualification Gate."""
    try:
        from app.modules.boq.tender_package import TenderPackageRequest, generate_boq_tender_package

        boq_id = str(args.get("boq_id") or "").strip()
        if not boq_id:
            return {"renderer": "error", "data": {"error": "boq_id required"}, "summary": "Error: boq_id required"}
        req = TenderPackageRequest(
            tender_id=args.get("tender_id"),
            top_up_amount=float(args.get("top_up_amount") or 0.0),
            duration_days=int(args["duration_days"]) if args.get("duration_days") else None,
            output_dir=args.get("output_dir"),
            search_roots=args.get("search_roots"),
        )
        audit = await generate_boq_tender_package(session, boq_id, req)
        return {
            "renderer": "generic_table",
            "data": audit,
            "summary": (
                f"ZOP Tender Package passed={audit['passed']}: {audit['positions_count']} positions, "
                f"{audit['analyses_count']} analyses, total_no_vat={audit['total_no_vat_eur']} EUR "
                f"(cap={audit['budget_cap_no_vat_eur']} EUR), {audit['schedule_duration_days']} days"
            ),
        }
    except Exception as exc:
        logger.exception("handle_generate_eop_tender_package failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


def _clamped_package_duration(value: Any) -> int | None:
    """Clamp a *derived* schedule duration to TenderPackageRequest's own bounds.

    A tender's recommended_calendar_days can legitimately sit below the
    request model's floor (T615402 recommends 9 days while the model needs
    >=10 to build a sane day-grid). Feeding the raw recommendation into the
    model crashes validation. Explicit user-supplied duration_days is NOT
    routed through this — the model should honestly reject that.
    """
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    from app.modules.boq.tender_package import TenderPackageRequest

    fld = TenderPackageRequest.model_fields["duration_days"]
    lo = next(
        (int(m.ge) for m in fld.metadata if getattr(m, "ge", None) is not None),
        1,
    )
    hi = next(
        (int(m.le) for m in fld.metadata if getattr(m, "le", None) is not None),
        None,
    )
    v = max(v, lo)
    return min(v, hi) if hi is not None else v


async def handle_pull_eop_dossier(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Pull the full CAIS dossier into the persistent store (download + unpack + extract)."""
    try:
        import asyncio as _asyncio

        from app.modules.boq.eop_dossier import pull_eop_dossier

        tender_id = str(args.get("tender_id") or "").strip()
        if not tender_id:
            return {"renderer": "error", "data": {"error": "tender_id required"}, "summary": "Error: tender_id required"}
        manifest = await _asyncio.to_thread(pull_eop_dossier, tender_id, force=bool(args.get("force")))
        meta = manifest.get("meta") or {}
        docs = manifest.get("documents") or []
        failed = [d["name"] for d in docs if any(f.get("status") == "failed" for f in d.get("files", []))]
        n_txt = manifest.get("text_files_extracted", 0)
        return {
            "renderer": "generic_table",
            "data": manifest,
            "summary": (
                f"Досие {manifest.get('tender_id')}: {meta.get('documents_count', 0)} документа от ЦАИС, "
                f"{n_txt} извлечени текста"
                + (f", {len(failed)} неуспешни: {', '.join(failed[:3])}" if failed else "")
                + (f" — КЕШИРАНО" if manifest.get("cached") else "")
                + (f" | грешки: {'; '.join((manifest.get('errors') or [])[:2])}" if manifest.get("errors") else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_pull_eop_dossier failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_pull_eop_offers(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Pull the public submitted offers for an EOP tender into the dossier store."""
    try:
        import asyncio as _asyncio

        from app.modules.boq.eop_dossier import pull_eop_offers

        tender_id = str(args.get("tender_id") or "").strip()
        if not tender_id:
            return {"renderer": "error", "data": {"error": "tender_id required"}, "summary": "Error: tender_id required"}
        manifest = await _asyncio.to_thread(pull_eop_offers, tender_id, force=bool(args.get("force")))
        offers = manifest.get("offers") or []
        ok = [o for o in offers if o.get("status") == "downloaded"]
        prices = ", ".join(f"{(o.get('bidder') or '?')[:30]}: {o.get('price')}" for o in ok[:5])
        return {
            "renderer": "generic_table",
            "data": manifest,
            "summary": (
                f"Оферти {manifest.get('tender_id')}: {len(ok)}/{len(offers)} изтеглени"
                + (f" ({prices})" if prices else "")
                + (f" — КЕШИРАНО" if manifest.get("cached") else "")
                + (f" | грешки: {'; '.join((manifest.get('errors') or [])[:2])}" if manifest.get("errors") else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_pull_eop_offers failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_evaluate_bid_offers(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Deterministic per-bidder evaluation over the pulled public offers."""
    try:
        import asyncio as _asyncio

        from app.modules.boq.eop_dossier import evaluate_bid_offers

        tender_id = str(args.get("tender_id") or "").strip()
        if not tender_id:
            return {"renderer": "error", "data": {"error": "tender_id required"}, "summary": "Error: tender_id required"}
        res = await _asyncio.to_thread(evaluate_bid_offers, tender_id)
        if res.get("error"):
            return {"renderer": "error", "data": res, "summary": f"Error: {res['error']}"}
        bidders = res.get("bidders") or []
        flagged = sum(1 for b in bidders if b.get("flags"))
        top = next((b for b in bidders if b.get("rank") == 1), None)
        return {
            "renderer": "generic_table",
            "data": res,
            "summary": (
                f"Оферти {res['tender_id']}: {res.get('n_offers')} оферти, "
                f"цени {res.get('price_min')}–{res.get('price_max')}"
                + (f" ({res['budget_cap']} {res.get('currency') or ''} таван)" if res.get("budget_cap") else "")
                + (f", {flagged} с флагове" if flagged else "")
                + (f" — №1 {top['bidder'][:30]} @ {top['price']}" if top else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_evaluate_bid_offers failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_evaluate_tender_offers(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Deep quantitative evaluation: parse priced bills, align to the
    reference КСС, emit the full matrix/ranking/flags/correlation substrate."""
    try:
        import asyncio as _asyncio
        from pathlib import Path as _Path

        from app.modules.boq import offer_eval
        from app.modules.boq.eop_dossier import DOSSIER_ROOT, _localize_manifest, _tid, load_dossier

        tender_id = str(args.get("tender_id") or "").strip()
        offers_dir = str(args.get("offers_dir") or "").strip()
        if not tender_id and not offers_dir:
            return {"renderer": "error", "data": {"error": "tender_id or offers_dir required"},
                    "summary": "Error: tender_id or offers_dir required"}

        meta: dict[str, Any] = {}
        if tender_id:
            tid = _tid(tender_id)
            if not tid:
                return {"renderer": "error", "data": {"error": f"not a numeric EOP tender id: {tender_id!r}"},
                        "summary": f"Error: not a numeric tender id"}
            root = DOSSIER_ROOT / f"T{tid}"
            offers = offer_eval.collect_offers_manifest(root)
            dossier = load_dossier(tid) or {}
            meta = dossier.get("meta") or {}
        else:
            root = _Path(offers_dir)
            offers = offer_eval.collect_offers_dir(root)
        if not offers:
            return {"renderer": "error",
                    "data": {"error": f"no offers found under {root}",
                             "hint": "pull_eop_offers(tender_id) first, or point offers_dir at extracted offer dirs"},
                    "summary": f"Error: no offers under {root}"}

        ref_kss = str(args.get("ref_kss") or "").strip() or None
        if tender_id and not ref_kss:
            # the tender's own КСС among dossier docs — exclude offer files
            offer_files = {str(f) for o in offers for f in o.get("files") or []}
            best = None
            for f in sorted(root.rglob("*.xls*")):
                if str(f) in offer_files or f.name.startswith("~$"):
                    continue
                if "kss" not in offer_eval._offer_doc_types(f.name):
                    continue
                try:
                    n = len(offer_eval.load_bill_xlsx(str(f)))
                except Exception:
                    continue
                if n and (best is None or n > best[0]):
                    best = (n, f)
            ref_kss = str(best[1]) if best else None

        def _run():
            res = offer_eval.evaluate_offers(
                offers, ref_bill=ref_kss, meta=meta,
                collusion_min_hits=int(args.get("collusion_min_hits") or 3),
            )
            if res.get("error"):
                return res
            if args.get("out_xlsx"):
                try:
                    out = root / "_analysis" / f"offer_eval_{tender_id or root.name}.xlsx"
                    res["xlsx"] = str(offer_eval.render_xlsx(res, out))
                except Exception as exc:  # noqa: BLE001
                    res["xlsx_error"] = str(exc)
            return res

        res = await _asyncio.to_thread(_run)
        if res.get("error"):
            return {"renderer": "error", "data": res, "summary": f"Error: {res['error']}"}
        top = res["ranking"][0] if res["ranking"] else None
        return {
            "renderer": "generic_table",
            "data": res,
            "summary": (
                f"Оценка на офертите: {res['n_offers']} оферти x {res['n_positions']} позиции, "
                f"{res['n_flagged_positions']} позиции с флаг, "
                f"{sum(1 for f in res.get('findings') or [] if f['status'] == 'ФЛАГ')} находки за проверка, "
                f"{sum(1 for f in res.get('findings') or [] if f['status'] == 'ПОТВЪРДЕНО')} потвърдени"
                + (f" — №1 {top['bidder'][:40]} @ {top['kss_sum']} €" if top else "")
                + (f" | xlsx: {res['xlsx']}" if res.get("xlsx") else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_evaluate_tender_offers failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_search_tender_history(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Search the harvested corpus of real submitted offers."""
    try:
        from app.modules.boq.eop_dossier import search_eop_history

        res = search_eop_history(query=args.get("query"))
        return {
            "renderer": "generic_table",
            "data": res,
            "summary": f"История на офертите: {res['hits_count']} попадения за '{res.get('query') or '*'}'",
        }
    except Exception as exc:
        logger.exception("handle_search_tender_history failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_tender_requirements_checklist(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Deterministic per-document requirement sheet for audits."""
    try:
        from app.modules.boq.eop_dossier import tender_requirements_checklist

        res = tender_requirements_checklist(doc_type=args.get("doc_type"))
        label = res.get("label") or "всички документи"
        return {
            "renderer": "generic_table",
            "data": res,
            "summary": f"Изисквания за {label}: {len(res.get('must', res.get('all_checklists', {})))} елемента",
        }
    except Exception as exc:
        logger.exception("handle_tender_requirements_checklist failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_tender_note(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Persistent consultant notebook per tender (read/append/list)."""
    try:
        from app.modules.boq.eop_dossier import tender_note

        res = tender_note(
            args.get("tender_id"),
            op=str(args.get("op") or "read"),
            text=args.get("text"),
        )
        if "error" in res:
            return {"renderer": "error", "data": res, "summary": f"Error: {res['error']}"}
        if res.get("notebooks") is not None:
            summary = f"{res['count']} тендерни бележника"
        elif res.get("appended"):
            summary = f"Записано в бележника на {res.get('tender_id')}"
        else:
            summary = f"Бележник {res.get('tender_id')}: {'има записи' if res.get('notes') else 'празен'}"
        return {"renderer": "generic_table", "data": res, "summary": summary}
    except Exception as exc:
        logger.exception("handle_tender_note failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_market_intel(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Public procurement market intelligence — buyers, suppliers, awarded contracts, TED notices."""
    try:
        import asyncio as _asyncio
        from app.modules.boq.eop_dossier import market_intel

        res = await _asyncio.to_thread(
            market_intel,
            str(args.get("action") or ""),
            args.get("filters"),
            args.get("year"),
            int(args.get("limit") or 25),
        )
        if res.get("error"):
            return {"renderer": "error", "data": res, "summary": f"Error: {res['error']}"}
        extra = f", общо {res.get('total_value_bgn')} BGN" if res.get("total_value_bgn") is not None else ""
        return {
            "renderer": "generic_table",
            "data": res,
            "summary": f"Пазарно разузнаване [{res.get('action')}]: {res.get('count')} записа{extra}",
        }
    except Exception as exc:
        logger.exception("handle_market_intel failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_tender_compliance_scan(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Deterministic labeled compliance/trap scan over an indexed tender_kb tender."""
    try:
        from app.modules.tender_kb import service as kb_service

        ref = str(args.get("tender_ref") or "").strip()
        if not ref:
            return {"renderer": "error", "data": {"error": "tender_ref required"}, "summary": "Error: tender_ref required"}
        want_digest = bool(args.get("digest"))
        out = await kb_service.analyze(
            session, ref,
            user_id=user_id if want_digest else None,
        )
        by_rule = out.get("findings_by_rule") or {}
        n_findings = len(out.get("findings") or [])
        n_hits = sum(int(v.get("hits", 0)) for v in by_rule.values())
        summary = (
            f"Compliance scan '{ref}': {n_findings} signals shown "
            f"({n_hits} chunk hits across {len(by_rule)} rule classes, "
            f"{out.get('n_chunks', 0)} chunks indexed)"
        )
        if want_digest:
            digest = out.get("digest") or {}
            summary += " + digest" if digest.get("answer") else " (digest unavailable)"
        return {"renderer": "generic_table", "data": out, "summary": summary}
    except Exception as exc:
        logger.exception("handle_tender_compliance_scan failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_legal_article(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Deterministic statute-article lookup with full provenance."""
    try:
        from app.modules.legal_kb import service as legal_service

        law_key = str(args.get("law_key") or "").strip()
        article_no = str(args.get("article_no") or "").strip()
        if not law_key or not article_no:
            return {"renderer": "error", "data": {"error": "law_key and article_no required"}, "summary": "Error: law_key and article_no required"}
        out = await legal_service.article(session, law_key, article_no)
        label = out.get("claim_label", "?")
        if out.get("found"):
            summary = (f"Article {out.get('article_no')} ({out.get('chapter') or law_key}) — "
                       f"{len(out.get('text') or '')} chars, claim={label}, "
                       f"consolidation={((out.get('doc') or {}).get('consolidation_label') or 'n/a')}")
        else:
            summary = f"Article {article_no} not found in {law_key} — {label}: {out.get('detail','')}"
        return {"renderer": "generic_table", "data": out, "summary": summary}
    except Exception as exc:
        logger.exception("handle_legal_article failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_legal_lookup(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Cited legal Q&A over legal_kb — sources always; synthesis on digest."""
    try:
        from app.modules.legal_kb import service as legal_service

        question = str(args.get("question") or "").strip()
        if not question:
            return {"renderer": "error", "data": {"error": "question required"}, "summary": "Error: question required"}
        law_key = args.get("law_key") or None
        want_digest = bool(args.get("digest"))
        limit = int(args.get("limit") or 8)
        out = await legal_service.ask(
            session, question,
            user_id=uuid.UUID(str(user_id)) if want_digest else None,
            law_key=law_key, limit=limit)
        n = out.get("n_sources", 0)
        ans = out.get("answer")
        summary = (f"Legal lookup: {n} cited sources"
                   + (" + synthesis" if ans else " (sources only)"))
        return {"renderer": "generic_table", "data": out, "summary": summary}
    except Exception as exc:
        logger.exception("handle_legal_lookup failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_evaluate_tender_package(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Evaluate an existing 5-file package on disk through the ZOP gate, plus advisory signals."""
    try:
        import re
        from pathlib import Path

        from sqlalchemy import text as _sql

        from app.modules.boq.tender_package import (
            TenderPackageRequest,
            inspect_eop_tender,
            sandbox_confined_dir,
            validate_zop_package_files,
        )

        output_dir = str(args.get("output_dir") or "").strip()
        boq_id = str(args.get("boq_id") or "").strip()
        tender_id = str(args.get("tender_id") or "").strip() or None
        dur_arg = args.get("duration_days")

        exports_root = Path(__file__).resolve().parents[5] / "erp-data" / "exports"
        out_dir: Path | None = None
        if output_dir:
            # Read path: a dir outside this checkout is refused, not redirected -
            # substituting another package would lie about what was evaluated.
            out_dir = sandbox_confined_dir(output_dir)
            if out_dir is None:
                return {
                    "renderer": "error",
                    "data": {
                        "error": "output_dir resolves outside this checkout",
                        "output_dir": output_dir,
                        "checkout_root": str(Path(__file__).resolve().parents[5]),
                    },
                    "summary": "Refused: output_dir is outside this checkout — sandbox lanes never read foreign trees.",
                }
        elif boq_id:
            tid_tag = re.sub(r"[^0-9A-Za-z_-]", "", str(tender_id or "BOQ"))
            out_dir = exports_root / f"{tid_tag}_{boq_id[:8]}"
        elif exports_root.is_dir():
            candidates = [d for d in exports_root.iterdir() if d.is_dir() and (d / "КСС.xlsx").exists()]
            out_dir = max(candidates, key=lambda d: d.stat().st_mtime) if candidates else None

        if out_dir is None or not out_dir.is_dir():
            return {
                "renderer": "error",
                "data": {"error": "no package found", "looked_in": str(out_dir or exports_root)},
                "summary": "No tender package found — pass output_dir, or boq_id of a generated package.",
            }

        tender_intel = (
            inspect_eop_tender(tender_id, search_roots=args.get("search_roots")) if tender_id else None
        )

        # Expected duration: explicit arg → tender recommendation → width found in the file.
        sched_c = (tender_intel or {}).get("schedule_constraints") or {}
        expected_days = int(dur_arg or sched_c.get("recommended_calendar_days") or 0)

        leaf_count: int | None = None
        if boq_id:
            leaf_count = int(
                (
                    await session.execute(
                        _sql(
                            "SELECT count(*) FROM oe_boq_position p "
                            "WHERE p.boq_id = :b "
                            f"AND COALESCE(translate(p.unit, '{_FOLD_FROM}', '{_FOLD_TO}'), '') NOT IN ('раздел', 'част', 'етап', 'подобект', 'група', 'section', 'header', '') "
                            "AND NOT EXISTS (SELECT 1 FROM oe_boq_position c WHERE c.parent_id = p.id)"
                        ),
                        {"b": boq_id},
                    )
                ).scalar()
                or 0
            ) or None

        if expected_days <= 0:
            # Measure the day-grid width from the Линеен file so the gate still
            # verifies against the tender's MAX even when the intended duration
            # is unknown — reported honestly in the summary.
            try:
                import openpyxl as _opx

                ws_lg = _opx.load_workbook(out_dir / "Линеен календарен график.xlsx", data_only=True)[
                    _opx.load_workbook(out_dir / "Линеен календарен график.xlsx", data_only=True).sheetnames[0]
                ]
                fixed = 15 if "Сметни" in str(ws_lg.cell(8, 3).value or "") else 12
                expected_days = max(0, int(ws_lg.max_column) - fixed)
            except Exception:  # noqa: BLE001
                expected_days = 0
        req = TenderPackageRequest(
            tender_id=tender_id,
            duration_days=_clamped_package_duration(expected_days),
        )
        audit = validate_zop_package_files(out_dir, req, tender_intel=tender_intel, expected_positions_count=leaf_count)

        # ── Advisory signals beyond the disqualification gate ────────────────
        advisory: list[str] = []
        sek_norms = fa_norms = generic_fa = 0
        try:
            import openpyxl as _opx

            ws_an = _opx.load_workbook(out_dir / "анализни_цени.xlsx", data_only=True)[
                _opx.load_workbook(out_dir / "анализни_цени.xlsx", data_only=True).sheetnames[0]
            ]
            norm_line = generic_hint = False
            for row_vals in ws_an.iter_rows(values_only=True):
                s = str(row_vals[0] or "") if row_vals else ""
                if s.startswith("Норма:"):
                    if re.search(r"ФА-\d+|Фирмена норма", s):
                        fa_norms += 1
                        norm_line, generic_hint = True, False
                    else:
                        sek_norms += 1
                        norm_line, generic_hint = False, False
                elif norm_line and any(
                    w in str(c or "") for c in row_vals for w in ("Работник строително-монтажни", "Основни и спомагателни строителни материали")
                ):
                    generic_hint = True
                elif norm_line and str(row_vals[1] or "") == "Ед. цена (евро без ДДС)":
                    if generic_hint:
                        generic_fa += 1
                    norm_line = False
        except Exception:  # noqa: BLE001
            logger.debug("evaluate_tender_package: analysis advisory scan failed", exc_info=True)
        if fa_norms:
            advisory.append(f"{fa_norms} фирмени анализа ({generic_fa} с generic fallback ресурси — кандидати за по-силна рецепта от прецедент)")
        if sek_norms:
            advisory.append(f"{sek_norms} СЕК/УСН/ТНС обосновани позиции")

        failed = [c["check"] for c in audit.get("compliance_checks", []) if not c.get("passed")]
        return {
            "renderer": "generic_table",
            "data": {**audit, "advisory": advisory, "evaluated_dir": str(out_dir), "tender_id": tender_id},
            "summary": (
                f"Evaluate {out_dir.name}: passed={audit['passed']} ({len(failed)} failed checks"
                + (f": {'; '.join(failed[:3])}" if failed else "")
                + f"), {audit['positions_count']} позиции, {audit.get('total_no_vat_eur')} € без ДДС, "
                f"{audit.get('schedule_duration_days')} дни"
            ),
        }
    except Exception as exc:
        logger.exception("handle_evaluate_tender_package failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# ── P3: EOP dossier lane (AIHUB_DESIGN §4 tools 6-7) ─────────────────────────

_UNKNOWN = "не е установено"


def _dossier_disk_truth(tid: str) -> dict[str, Any]:
    """On-disk state of a pulled dossier — the truth, not the manifest's claims.

    The manifest may record a foreign checkout's paths (dossiers pulled in
    prod carry ``C:\\lab\\idiot\\...`` strings). Counts here come from globbing
    the LOCAL ``DOSSIER_ROOT``, never from the manifest's ``path`` fields.
    """
    from app.modules.boq.eop_dossier import DOSSIER_ROOT

    tdir = DOSSIER_ROOT / f"T{tid}"
    truth: dict[str, Any] = {
        "exists": tdir.is_dir(),
        "dossier_dir": str(tdir),
        "raw_files": 0,
        "unpacked_files": 0,
        "text_files": 0,
        "has_notes": (tdir / "tender_notes.md").exists() if tdir.is_dir() else False,
        "has_project_card": (tdir / "project_card.md").exists() if tdir.is_dir() else False,
    }
    if not tdir.is_dir():
        return truth
    raw, unp, txt = tdir / "raw", tdir / "unpacked", tdir / "text"
    truth["raw_files"] = sum(1 for p in raw.iterdir() if p.is_file()) if raw.is_dir() else 0
    truth["unpacked_files"] = sum(1 for p in unp.rglob("*") if p.is_file()) if unp.is_dir() else 0
    truth["text_files"] = sum(1 for p in txt.glob("*.txt")) if txt.is_dir() else 0
    return truth


def _tender_id_arg(args: dict[str, Any]) -> str | None:
    """Normalise a tender_id arg to digits ('T610421' -> '610421'); None when empty."""
    import re as _re

    return _re.sub(r"[^0-9]", "", str(args.get("tender_id") or "")) or None


async def handle_eop_dossier_status(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """State of a pulled dossier: documents, extraction completeness, gaps. Never re-pulls."""
    try:
        import asyncio as _asyncio

        tid = _tender_id_arg(args)
        if not tid:
            return {"renderer": "error", "data": {"error": "tender_id required"}, "summary": "Error: tender_id required"}

        from app.modules.boq.eop_dossier import load_dossier

        manifest = await _asyncio.to_thread(load_dossier, tid)
        truth = await _asyncio.to_thread(_dossier_disk_truth, tid)

        if manifest is None and not truth["exists"]:
            return {
                "renderer": "eop_dossier_view",
                "data": {
                    "tender_id": f"T{tid}",
                    "pulled": False,
                    "status": _UNKNOWN,
                    "hint": "Досието не е изтеглено — извикай pull_eop_dossier(tender_id) първо.",
                    "dossier_root": truth["dossier_dir"],
                },
                "summary": f"Досие T{tid}: не е изтеглено ({_UNKNOWN}). Извикай pull_eop_dossier първо.",
            }

        meta = (manifest or {}).get("meta") or {}
        documents = []
        failures: list[str] = []
        for d in (manifest or {}).get("documents") or []:
            file_states = [
                {
                    "kind": "raw" if "/raw/" in str(f.get("path", "")).replace("\\", "/") else "unpacked",
                    "status": f.get("status"),
                    "bytes": f.get("bytes"),
                    "chars": f.get("chars"),
                    "error": f.get("error"),
                }
                for f in d.get("files") or []
            ]
            bad = [f for f in file_states if f.get("status") == "failed" or f.get("error")]
            if bad:
                failures.append(d.get("name") or str(d.get("doc_id")))
            documents.append(
                {
                    "name": d.get("name"),
                    "doc_id": d.get("doc_id"),
                    "files": file_states,
                    "failed": bool(bad),
                }
            )

        # Gaps: failed files, meta fields the pull never established, and a
        # manifest that claims texts the disk does not have.
        gaps: list[str] = []
        for key, label in (("name", "име"), ("buyer", "възложител"), ("estValue", "прогнозна стойност"), ("deadline", "краен срок")):
            if meta.get(key) in (None, ""):
                gaps.append(f"{label}: {_UNKNOWN}")
        if failures:
            gaps.append(f"{len(failures)} документа с неуспешни файлове: {', '.join(failures[:5])}")
        manifest_texts = int((manifest or {}).get("text_files_extracted") or 0)
        if truth["text_files"] == 0 and (manifest_texts or truth["raw_files"]):
            gaps.append("няма извлечени текстове (text/ е празна)")
        foreign_root = str((manifest or {}).get("original_root") or "")
        if foreign_root and foreign_root != truth["dossier_dir"]:
            gaps.append(f"манифестът е записан от друго дърво ({foreign_root}) — локалните файлове са на диска тук")

        data: dict[str, Any] = {
            "tender_id": f"T{tid}",
            "pulled": True,
            "pulled_at": (manifest or {}).get("pulled_at"),
            "cached": (manifest or {}).get("cached"),
            "meta": {
                "name": meta.get("name") or _UNKNOWN,
                "buyer": meta.get("buyer") or _UNKNOWN,
                "number": meta.get("number") or _UNKNOWN,
                "estValue": meta.get("estValue"),
                "currency": meta.get("currency") or _UNKNOWN,
                "deadline": meta.get("deadline") or _UNKNOWN,
                "url": meta.get("url") or _UNKNOWN,
                "documents_count": meta.get("documents_count"),
            },
            "documents": documents,
            "documents_count": len(documents),
            "extraction": {
                "raw_files": truth["raw_files"],
                "unpacked_files": truth["unpacked_files"],
                "text_files": truth["text_files"],
                "manifest_text_files": manifest_texts,
                "has_notes": truth["has_notes"],
                "has_project_card": truth["has_project_card"],
            },
            "errors": (manifest or {}).get("errors") or [],
            "gaps": gaps,
            "dossier_dir": truth["dossier_dir"],
        }

        if args.get("include_tender_rules"):
            from app.modules.boq.tender_package import inspect_eop_tender

            intel = await _asyncio.to_thread(
                inspect_eop_tender, f"T{tid}", search_roots=args.get("search_roots")
            )
            data["rules_extracted"] = {
                "budget_cap_no_vat_eur": intel.get("budget_cap_no_vat_eur"),
                "contingency_pct": intel.get("contingency_pct"),
                "pricing_ceilings": intel.get("pricing_ceilings"),
                "max_calendar_days": (intel.get("schedule_constraints") or {}).get("max_calendar_days"),
                "traps_count": len(intel.get("disqualification_traps") or []),
            }

        failed_n = len(failures)
        summary = (
            f"Досие T{tid}: {len(documents)} документа, {truth['text_files']} извлечени текста "
            f"({truth['raw_files']} raw, {truth['unpacked_files']} unpacked)"
            + (f", {failed_n} с грешки" if failed_n else "")
            + (f" | пропуски: {'; '.join(gaps[:2])}" if gaps else ", без пропуски")
        )
        return {"renderer": "eop_dossier_view", "data": data, "summary": summary}
    except Exception as exc:
        logger.exception("handle_eop_dossier_status failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


def _dossier_text_scan(tid: str, patterns: dict[str, str], *, max_per_field: int = 4) -> dict[str, list[dict[str, str]]]:
    """Bounded verbatim scan of the dossier's extracted texts.

    For each ``field -> regex`` entry returns the literal matches with the
    source text-file name, so every card fact that comes from the documents
    carries its evidence. Only matches the documents actually contain —
    nothing is inferred.
    """
    import re as _re

    from app.modules.boq.eop_dossier import _dossier_text_files

    out: dict[str, list[dict[str, str]]] = {k: [] for k in patterns}
    compiled = {k: _re.compile(v, _re.I) for k, v in patterns.items()}
    for fp in _dossier_text_files(tid):
        try:
            txt = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for field, rx in compiled.items():
            if len(out[field]) >= max_per_field:
                continue
            for m in rx.finditer(txt):
                span = _re.sub(r"\s+", " ", txt[max(0, m.start() - 80) : m.end() + 80]).strip()
                hit = {"file": fp.name.removesuffix(".txt"), "match": m.group(0).strip(), "context": span[:260]}
                if hit not in out[field]:
                    out[field].append(hit)
                if len(out[field]) >= max_per_field:
                    break
    return out


_CARD_SCAN_PATTERNS: dict[str, str] = {
    "eik": r"ЕИК(?:\s*по\s*БУЛСТАТ)?\s*[:№]?\s*(\d{6,13})",
    "guarantee": r"гаранци\w*[^\n]{0,140}",
    "opening": r"отваряне[^\n]{0,120}",
    "kss_mention": r"(?:КСС|количествен\w*\s+сметк\w*)[^\n]{0,80}",
}


async def handle_eop_project_card(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Structured project card from an already-pulled dossier.

    Reads the manifest, the local extraction truth, the deterministic rule
    scan and a verbatim text scan; every field a document did not state is
    "не е установено". Persists ``project_card.md`` beside the dossier and a
    ``kind='project_card'`` memory row. When no existing project matches the
    tender, a ``propose_create_project`` card is created — pending, never a
    project — for the operator to apply.
    """
    try:
        import asyncio as _asyncio

        from sqlalchemy import text as _sql

        tid = _tender_id_arg(args)
        if not tid:
            return {"renderer": "error", "data": {"error": "tender_id required"}, "summary": "Error: tender_id required"}

        from app.modules.boq.eop_dossier import DOSSIER_ROOT, load_dossier
        from app.modules.boq.tender_package import inspect_eop_tender

        manifest = await _asyncio.to_thread(load_dossier, tid)
        if manifest is None:
            return {
                "renderer": "error",
                "data": {"error": "dossier_not_pulled", "tender_id": f"T{tid}"},
                "summary": f"Досието за T{tid} не е изтеглено — извикай pull_eop_dossier(tender_id) първо.",
            }

        truth = await _asyncio.to_thread(_dossier_disk_truth, tid)
        intel = await _asyncio.to_thread(inspect_eop_tender, f"T{tid}", search_roots=args.get("search_roots"))
        scan = await _asyncio.to_thread(_dossier_text_scan, tid, _CARD_SCAN_PATTERNS)

        meta = manifest.get("meta") or {}
        sched = intel.get("schedule_constraints") or {}
        ceilings = intel.get("pricing_ceilings") or {}
        eval_m = intel.get("evaluation_methodology") or {}

        def _or_unknown(value: Any) -> Any:
            return value if value not in (None, "", [], {}) else _UNKNOWN

        eik = scan["eik"][0]["match"] if scan["eik"] else _UNKNOWN
        opening = scan["opening"][0]["context"] if scan["opening"] else _UNKNOWN
        guarantees = [h["context"] for h in scan["guarantee"][:3]] or [_UNKNOWN]

        sections: dict[str, Any] = {
            "ИДЕНТИТЕТ": {
                "tender_id": f"T{tid}",
                "име": _or_unknown(intel.get("project_title") or meta.get("name")),
                "възложител": _or_unknown(intel.get("contracting_authority") or meta.get("buyer")),
                "ЕИК": eik,
                "номер_процедура": _or_unknown(meta.get("number")),
                "ЦАИС": _or_unknown(meta.get("url") or f"https://app.eop.bg/today/{tid}"),
                "изтеглено": _or_unknown(manifest.get("pulled_at")),
            },
            "ФИНАНСИ": {
                "прогнозна_стойност_без_ДДС": intel.get("budget_cap_no_vat_eur")
                if intel.get("budget_cap_no_vat_eur") is not None
                else (meta.get("estValue") if meta.get("estValue") is not None else _UNKNOWN),
                "валута": _or_unknown(meta.get("currency")),
                "гаранции": guarantees,
            },
            "СРОК": {
                "макс_календарни_дни": sched.get("max_calendar_days") if sched.get("max_calendar_days") else _UNKNOWN,
                "краен_срок": _or_unknown(meta.get("deadline")),
                "отваряне": opening,
                "ред_актове": {
                    "начало": sched.get("start_milestone") or _UNKNOWN,
                    "край": sched.get("end_milestone") or _UNKNOWN,
                },
            },
            "ЦЕНООБРАЗУВАЩИ_ТАВАНИ": {
                "ДРТ_макс_%": ceilings.get("max_drt_pct") if ceilings.get("max_drt_pct") is not None else _UNKNOWN,
                "ДРМ_макс_%": ceilings.get("max_drm_pct") if ceilings.get("max_drm_pct") is not None else _UNKNOWN,
                "ДСР_макс_%": ceilings.get("max_dsr_pct") if ceilings.get("max_dsr_pct") is not None else _UNKNOWN,
                "печалба_макс_%": ceilings.get("max_profit_pct") if ceilings.get("max_profit_pct") is not None else _UNKNOWN,
                "часова_ставка_EUR": ceilings.get("labor_rate_eur") if ceilings.get("labor_rate_eur") is not None else _UNKNOWN,
                "непредвидени_%": intel.get("contingency_pct") if intel.get("contingency_pct") else _UNKNOWN,
                "лошо_време_резерв_%": sched.get("bad_weather_reserve_pct") if sched.get("bad_weather_reserve_pct") is not None else _UNKNOWN,
            },
            "ОЦЕНКА": {
                "процедура_type_raw": meta.get("procedureType") if meta.get("procedureType") is not None else _UNKNOWN,
                "КО_формула": _or_unknown(eval_m.get("formula")),
                "бонуси": eval_m.get("bonus_sections_30_pts") or [_UNKNOWN],
                "източник": eval_m.get("source") or _UNKNOWN,
            },
            "ИТР": sched.get("mandatory_itr_staff_day1_to_end") or [_UNKNOWN],
            "ПУСО": {
                "изисква_се": intel.get("puso_required") if intel.get("puso_required") is not None else _UNKNOWN,
                "цели": intel.get("puso_waste_recovery_targets") or _UNKNOWN,
            },
            "КСС_РАМКА": {
                "КСС_файлове": [
                    d.get("name")
                    for d in (manifest.get("documents") or [])
                    if d.get("name") and any(k in str(d["name"]).lower() for k in ("ксс", "сметка", "количествен", "образец"))
                ] or [_UNKNOWN],
                "позиции": _UNKNOWN,
                "СЕК_ФА_профил": _UNKNOWN,
            },
            "ДОСИЕ": {
                "документи": len(manifest.get("documents") or []),
                "извлечени_текстове": truth["text_files"],
                "unpacked_файлове": truth["unpacked_files"],
            },
            "КАПАНИ": intel.get("disqualification_traps") or [_UNKNOWN],
        }
        unknown_fields: list[str] = []
        for sect, body in sections.items():
            if isinstance(body, dict):
                unknown_fields.extend(
                    f"{sect}.{key}"
                    for key, val in body.items()
                    if val == _UNKNOWN or (isinstance(val, list) and val == [_UNKNOWN])
                )
            elif body == _UNKNOWN or (isinstance(body, list) and body == [_UNKNOWN]):
                unknown_fields.append(sect)

        # Persisted artefacts (dossier file + memory row) — explicit, declared.
        card_lines = [f"# Проектна карта — T{tid}", f"изтеглено: {manifest.get('pulled_at') or _UNKNOWN}", ""]
        for sect, body in sections.items():
            card_lines.append(f"## {sect}")
            if isinstance(body, dict):
                for key, val in body.items():
                    card_lines.append(f"- {key}: {val if not isinstance(val, list) else '; '.join(str(v) for v in val)}")
            else:
                card_lines.append(f"- {body if not isinstance(body, list) else '; '.join(str(v) for v in body)}")
            card_lines.append("")
        card_text = "\n".join(card_lines)
        card_path = DOSSIER_ROOT / f"T{tid}" / "project_card.md"
        await _asyncio.to_thread(card_path.write_text, card_text, "utf-8")

        await _ensure_memory_table(session)
        project_arg = _parse_str(args.get("project_id"), "project_id")
        await session.execute(
            _sql(
                "INSERT INTO oe_erp_chat_memory (user_id, kind, content, project_id) "
                "VALUES (:u, 'project_card', :c, :p)"
            ),
            {"u": user_id, "c": card_text[:2000], "p": project_arg},
        )
        await session.flush()

        # Existing project? A tender already imported must not be proposed again.
        existing: list[dict[str, Any]] = []
        probes = [p for p in (meta.get("number"), f"%{tid}%") if p]
        for probe in probes:
            rows = (
                await session.execute(
                    _sql(
                        "SELECT id, name, status FROM oe_projects_project "
                        "WHERE name ILIKE :p OR COALESCE(custom_fields->>'tender_number','') = :n "
                        "LIMIT 5"
                    ),
                    {"p": f"%{probe}%" if probe == meta.get("number") else probe, "n": str(meta.get("number") or "")},
                )
            ).mappings().all()
            for r in rows:
                if not any(e["id"] == str(r["id"]) for e in existing):
                    existing.append({"id": str(r["id"]), "name": r["name"], "status": r["status"]})

        creation_proposal: dict[str, Any] | None = None
        if not existing:
            from app.modules.erp_chat.actions.base import ActionError
            from app.modules.erp_chat.actions.service import propose_action

            batch_id = TURN_BATCH_ID.get() or str(uuid.uuid4())
            # Project names cap at 255 — a tender subject is often longer; the
            # card truncates at a word edge rather than dropping the proposal.
            raw_name = sections["ИДЕНТИТЕТ"]["име"] if sections["ИДЕНТИТЕТ"]["име"] != _UNKNOWN else f"Проект по търг T{tid}"
            card_name = raw_name[:250].rsplit(" ", 1)[0] if len(raw_name) > 255 else raw_name
            try:
                async with session.begin_nested():
                    dto = await propose_action(
                        session,
                        tool_name="propose_create_project",
                        args={
                            "name": card_name,
                            "contracting_authority": sections["ИДЕНТИТЕТ"]["възложител"] if sections["ИДЕНТИТЕТ"]["възложител"] != _UNKNOWN else None,
                            "tender_id": f"T{tid}",
                            "tender_number": meta.get("number"),
                            "estimated_value_no_vat": meta.get("estValue"),
                            "deadline": meta.get("deadline"),
                            "currency": meta.get("currency") or None,
                            "rationale": f"project card built from pulled dossier T{tid}; unknowns left empty",
                            "confidence": 0.8,
                        },
                        user_id=user_id,
                        project_id=project_arg,
                        batch_id=batch_id,
                        chat_session_id=TURN_SESSION_ID.get(),
                    )
                creation_proposal = dto.model_dump(mode="json")
            except ActionError as exc:
                creation_proposal = {"refused": exc.code, "message": exc.message}
            except Exception as exc:  # noqa: BLE001 - a failed proposal must not lose the card
                logger.exception("eop_project_card: create-project proposal failed")
                creation_proposal = {"refused": "internal_error", "message": str(exc)}

        return {
            "renderer": "project_card",
            "data": {
                "tender_id": f"T{tid}",
                "sections": sections,
                "unknown_fields": unknown_fields,
                "documents": [
                    {"name": d.get("name"), "doc_id": d.get("doc_id")}
                    for d in (manifest.get("documents") or [])
                ],
                "card_path": str(card_path),
                "memory_stored": True,
                "existing_projects": existing,
                "creation_proposal": creation_proposal,
                "evidence_scan": {k: v[:2] for k, v in scan.items() if v},
            },
            "summary": (
                f"Проектна карта T{tid}: {sections['ИДЕНТИТЕТ']['възложител']}, "
                f"стойност {sections['ФИНАНСИ']['прогнозна_стойност_без_ДДС']} {sections['ФИНАНСИ']['валута']}, "
                f"{len(unknown_fields)} полета '{_UNKNOWN}'"
                + (f", {len(existing)} съществуващи проекта" if existing else "")
                + (", предложена карта за нов проект" if isinstance(creation_proposal, dict) and creation_proposal.get("id") else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_eop_project_card failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# ── P4: BOQ audit lane (AIHUB_DESIGN §4 tools 8-12) ─────────────────────────

import re as _re_audits  # module-level: the audit helpers share compiled patterns

_ABBREV_FAMILIES: dict[str, tuple[str, ...]] = {
    "sqm": ("м2", "м²", "m2", "кв.м", "квм", "кв м"),
    "cbm": ("м3", "m3", "куб.м", "кубм", "куб м"),
    "pcs": ("бр.", "бр", "брой"),
    "mm": ("мм", "mm"),
    "cm": ("см", "cm"),
    "kg": ("кг", "kg"),
}


def _language_line_issues(pos: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministic BG spelling/punctuation flags for one description.

    Every issue carries the literal span it fired on — flags report, never
    rewrite. ``description_raw`` is the un-stripped text so whitespace checks
    see what is actually stored.
    """
    raw = pos.get("description_raw") or ""
    issues: list[dict[str, Any]] = []
    if not raw:
        return issues

    if raw != raw.strip():
        side = []
        if raw != raw.lstrip():
            side.append("начало")
        if raw != raw.rstrip():
            side.append("край")
        issues.append({"check": "edge_whitespace", "evidence": f"интервал в {' и '.join(side)}: {raw[:40]!r}…"})

    for m in _re_audits.finditer(r"\S( {2,})\S", raw):
        issues.append({"check": "double_space", "evidence": raw[max(0, m.start() - 15) : m.end() + 15]})
        break

    for token in raw.split():
        has_cyr = bool(_re_audits.search(r"[А-Яа-я]", token))
        has_lat = bool(_re_audits.search(r"[A-Za-z]", token))
        if has_cyr and has_lat:
            issues.append({"check": "mixed_script", "evidence": token})
            break

    m_rep = _re_audits.search(r"(?iu)\b([а-яa-z]{2,})\s+\1\b", raw)
    if m_rep:
        issues.append({"check": "repeated_word", "evidence": m_rep.group(0)})

    for open_c, close_c, check in (("(", ")", "unmatched_paren"), ("[", "]", "unmatched_bracket")):
        if raw.count(open_c) != raw.count(close_c):
            issues.append({"check": check, "evidence": f"{open_c}×{raw.count(open_c)} vs {close_c}×{raw.count(close_c)}: {raw[:60]}"})
    if raw.count('"') % 2 or raw.count("„") != raw.count("“"):
        issues.append({"check": "unmatched_quotes", "evidence": raw[:80]})

    tail = raw.rstrip()
    if tail and tail[-1] in ",;:":
        issues.append({"check": "dangling_terminator", "evidence": f"…{tail[-25:]}"})
    return issues


def _abbrev_variants(raw: str) -> dict[str, set[str]]:
    """Which spellings of each measurement family this text uses (м2 vs м² vs m2…)."""
    low = raw.lower()
    found: dict[str, set[str]] = {}
    for family, variants in _ABBREV_FAMILIES.items():
        for v in variants:
            if _re_audits.search(r"(?<![а-яa-z0-9])" + _re_audits.escape(v) + r"(?![а-яa-z0-9])", low):
                found.setdefault(family, set()).add(v)
    return found


def _lev1(a: str, b: str) -> bool:
    """True when ``b`` differs from ``a`` by at most one insert/delete/substitute."""
    if abs(len(a) - len(b)) > 1:
        return False
    if a == b:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(a) > len(b):
        a, b = b, a
    i = j = 0
    edits = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
        else:
            edits += 1
            j += 1
            if edits > 1:
                return False
    return True


async def handle_audit_boq_language(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Deterministic BG spelling/punctuation scan of every leaf description."""
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        limit = min(max(int(args.get("limit") or 300), 1), 2000)
        flagged: list[dict[str, Any]] = []
        check_counts: dict[str, int] = {}
        for p in positions:
            issues = _language_line_issues(p)
            if not issues:
                continue
            for i in issues:
                check_counts[i["check"]] = check_counts.get(i["check"], 0) + 1
            flagged.append({"id": p["id"], "ordinal": p["ordinal"], "description": p["description"][:120], "issues": issues})

        # Bill-wide consistency: an abbreviation spelled two ways across lines.
        family_variants: dict[str, dict[str, list[str]]] = {}
        for p in positions:
            for family, variants in _abbrev_variants(p["description_raw"]).items():
                for v in variants:
                    family_variants.setdefault(family, {}).setdefault(v, []).append(p["ordinal"])
        abbrev_collisions = {
            fam: {v: sorted(set(ords))[:8] for v, ords in sorted(vs.items())}
            for fam, vs in family_variants.items()
            if len(vs) > 1
        }

        # Same term spelled two ways: prefix-grouped, one-edit-distance pairs of
        # cyrillic content words (inflection variants included — advisory flags
        # with evidence, the operator judges).
        word_ordinals: dict[str, set[str]] = {}
        for p in positions:
            for w in set(_re_audits.findall(r"[А-Яа-я]{6,}", p["description"].lower())):
                word_ordinals.setdefault(w, set()).add(p["ordinal"])
        prefix_groups: dict[str, list[str]] = {}
        for w in word_ordinals:
            prefix_groups.setdefault(w[:4], []).append(w)
        collisions: list[dict[str, Any]] = []
        for group in prefix_groups.values():
            if len(collisions) >= 40:
                break
            for i, wa in enumerate(sorted(group)):
                for wb in group[i + 1 :]:
                    if _lev1(wa, wb):
                        collisions.append(
                            {
                                "variant_a": wa,
                                "variant_b": wb,
                                "ordinals_a": sorted(word_ordinals[wa])[:6],
                                "ordinals_b": sorted(word_ordinals[wb])[:6],
                            }
                        )
                        if len(collisions) >= 40:
                            break

        return {
            "renderer": "audit_report",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "leaf_lines": len(positions),
                "flagged_lines": len(flagged),
                "check_counts": check_counts,
                "flags": flagged[:limit],
                "abbrev_collisions": abbrev_collisions,
                "term_collisions": collisions,
                "note": "Flags carry the literal span they fired on; nothing is rewritten.",
            },
            "summary": (
                f"Езикова проверка на '{boq.name}': {len(flagged)}/{len(positions)} реда с бележки "
                f"({', '.join(f'{k}={v}' for k, v in sorted(check_counts.items())[:6]) or 'чисто'}"
                + (f", {len(abbrev_collisions)} съкратения с две форми" if abbrev_collisions else "")
                + (f", {len(collisions)} двойки сродни термина" if collisions else "")
                + ")"
            ),
        }
    except Exception as exc:
        logger.exception("handle_audit_boq_language failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


def _math_line_issues(p: dict[str, Any], *, tol: float = 0.01) -> list[dict[str, Any]]:
    """Arithmetic flags for one leaf line — literal numbers, never a verdict word."""
    issues: list[dict[str, Any]] = []
    qty, rate, total = p["quantity"], p["unit_rate"], p["total"]
    if qty < 0 or rate < 0 or total < 0:
        issues.append({"check": "negative_value", "evidence": f"количество={qty}, цена={rate}, стойност={total}"})
    computed = qty * rate
    if abs(computed - total) > tol:
        issues.append(
            {
                "check": "arithmetic_mismatch",
                "evidence": f"{qty} × {rate} = {round(computed, 4)} ≠ {total} (разлика {round(computed - total, 4)})",
            }
        )
    if qty > 0 and rate > 0 and total == 0:
        issues.append({"check": "rate_set_total_zero", "evidence": f"количество={qty}, цена={rate}, стойност=0"})
    if qty > 0 and rate == 0 and total > 0:
        issues.append({"check": "total_set_rate_zero", "evidence": f"количество={qty}, цена=0, стойност={total}"})
    if qty == 0 and rate > 0:
        issues.append({"check": "qty_zero_priced", "evidence": f"количество=0, цена={rate}"})
    return issues


async def handle_audit_boq_math(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Arithmetic audit: qty×rate, section sums, grand total, duplicate ordinals, qty=0."""
    try:
        from sqlalchemy import text as _sql

        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        tol = float(args.get("tolerance") or 0.01)
        limit = min(max(int(args.get("limit") or 300), 1), 2000)

        flags: list[dict[str, Any]] = []
        check_counts: dict[str, int] = {}
        ordinal_map: dict[str, list[str]] = {}
        for p in positions:
            ordinal_map.setdefault(p["ordinal"], []).append(p["id"])
            issues = _math_line_issues(p, tol=tol)
            for i in issues:
                check_counts[i["check"]] = check_counts.get(i["check"], 0) + 1
            if issues:
                flags.append({"ordinal": p["ordinal"], "id": p["id"], "issues": issues})

        dup_ordinals = [
            {"ordinal": o, "count": len(ids), "ids": ids[:6]}
            for o, ids in ordinal_map.items()
            if o and len(ids) > 1
        ]

        # Section sums: parent rows live outside the leaf set — one extra query
        # for every row of this bill, leaves and headers alike.
        rows = (
            await session.execute(
                _sql(
                    "SELECT id, parent_id, ordinal, description, unit, quantity, unit_rate, total "
                    "FROM oe_boq_position WHERE boq_id = :b"
                ),
                {"b": str(boq.id)},
            )
        ).mappings().all()
        children: dict[str, list[dict[str, Any]]] = {}
        by_id: dict[str, dict[str, Any]] = {}
        for r in rows:
            rid = str(r["id"])
            by_id[rid] = dict(r)
            if r["parent_id"]:
                children.setdefault(str(r["parent_id"]), []).append(dict(r))
        section_flags: list[dict[str, Any]] = []
        virtual_sections = 0
        for pid, kids in children.items():
            parent = by_id.get(pid)
            if parent is None:
                continue
            stored = float(parent["total"] or 0)
            kids_sum = round(sum(float(k["total"] or 0) for k in kids), 4)
            if stored == 0 and kids_sum > 0:
                virtual_sections += 1  # total computed at read time — counted, not flagged
                continue
            if abs(stored - kids_sum) > tol:
                section_flags.append(
                    {
                        "check": "section_sum_mismatch",
                        "ordinal": parent["ordinal"],
                        "evidence": f"раздел '{(parent['description'] or '')[:40]}': записано {stored} ≠ сума на децата {kids_sum} (разлика {round(stored - kids_sum, 4)})",
                    }
                )

        leaf_total = round(sum(p["total"] for p in positions), 2)
        stored_section_total = round(
            sum(float(r["total"] or 0) for r in rows if str(r["id"]) in children), 2
        )
        return {
            "renderer": "audit_report",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "leaf_lines": len(positions),
                "tolerance": tol,
                "check_counts": {**check_counts, "duplicate_ordinal": len(dup_ordinals), "section_sum_mismatch": len(section_flags)},
                "flags": flags[:limit],
                "duplicate_ordinals": dup_ordinals[:60],
                "section_flags": section_flags[:120],
                "virtual_sections": virtual_sections,
                "totals": {
                    "computed_leaf_total": leaf_total,
                    "stored_section_total": stored_section_total,
                    "all_rows": len(rows),
                    "section_rows": len(children),
                },
                "note": "Every flag carries the literal numbers it fired on; nothing is rewritten.",
            },
            "summary": (
                f"Аритметика на '{boq.name}': {len(positions)} реда, сума {leaf_total}"
                + (f", {check_counts.get('arithmetic_mismatch', 0)} сметни грешки" if check_counts.get("arithmetic_mismatch") else ", без сметни грешки")
                + (f", {len(dup_ordinals)} дублирани номера" if dup_ordinals else "")
                + (f", {len(section_flags)} раздела с несъответстваща сума" if section_flags else "")
                + (f", {check_counts.get('qty_zero_priced', 0)} реда с к-во 0" if check_counts.get("qty_zero_priced") else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_audit_boq_math failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


def _norm_refs_of(p: dict[str, Any]) -> tuple[list[str], bool]:
    """Declared norm references for one line, straight from its metadata.

    Returns ``(jifwrs, has_draft)`` — jifwrs verbatim (ФА- codes included,
    they are firm-analysis codes by construction), ``has_draft`` for a
    pending ``norm_draft`` block.
    """
    meta = p.get("metadata") or {}
    refs: list[str] = []
    for key in ("norm_jifwr", "norm_jifwrs"):
        v = meta.get(key)
        if isinstance(v, str) and v.strip():
            refs.append(v.strip())
        elif isinstance(v, list):
            refs.extend(str(x).strip() for x in v if str(x).strip())
    analysis = meta.get("norm_analysis") or {}
    if isinstance(analysis, dict):
        for key in ("jifwr", "jifwrs", "norm_jifwr"):
            v = analysis.get(key)
            if isinstance(v, str) and v.strip():
                refs.append(v.strip())
            elif isinstance(v, list):
                refs.extend(str(x).strip() for x in v if str(x).strip())
    draft = meta.get("norm_draft") or {}
    has_draft = bool(isinstance(draft, dict) and (draft.get("status") or draft.get("jifwr")))
    seen: set[str] = set()
    return [r for r in refs if not (r in seen or seen.add(r))], has_draft


async def handle_audit_boq_norms(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Per-line norm provenance: genuine СЕК ref, in-house norm, draft, or none."""
    try:
        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        from sqlalchemy import bindparam, text as _sql

        all_refs = sorted({ref for p in positions for ref in _norm_refs_of(p)[0]})
        resolved: dict[str, dict[str, Any]] = {}
        if all_refs:
            rows = (
                await session.execute(
                    _sql(
                        "SELECT jifwr, name, unit, origin, book_id FROM oe_norm_task WHERE jifwr IN :j"
                    ).bindparams(bindparam("j", expanding=True)),
                    {"j": all_refs},
                )
            ).mappings().all()
            resolved = {str(r["jifwr"]): dict(r) for r in rows}

        counts = {"sek_norm": 0, "inhouse_norm": 0, "unverified_norm": 0, "inhouse_draft": 0, "no_norm": 0}
        classes: dict[str, list[str]] = {k: [] for k in counts}
        flags: list[dict[str, Any]] = []
        priced_without_norm = 0
        inhouse_lines: list[dict[str, Any]] = []

        for p in positions:
            refs, has_draft = _norm_refs_of(p)
            sek: list[dict[str, Any]] = []
            inhouse: list[str] = []
            unverified: list[str] = []
            for ref in refs:
                if ref.upper().startswith("ФА") or ref.upper().startswith("FA"):
                    inhouse.append(ref)
                    continue
                row = resolved.get(ref)
                if row is None:
                    unverified.append(ref)
                elif (row.get("origin") or "").lower() == "library":
                    sek.append(row)
                else:
                    inhouse.append(ref)
            if sek and not inhouse and not unverified:
                cls = "sek_norm"
            elif inhouse or unverified:
                cls = "unverified_norm" if (unverified and not inhouse) else "inhouse_norm"
            elif has_draft:
                cls = "inhouse_draft"
            else:
                cls = "no_norm"
            counts[cls] += 1
            classes[cls].append(p["ordinal"])
            if unverified:
                flags.append({"ordinal": p["ordinal"], "check": "unverified_norm", "evidence": f"заявени шифри без запис в библиотеката: {', '.join(unverified)} — {_UNKNOWN}"})
            if cls in ("inhouse_norm", "inhouse_draft"):
                inhouse_lines.append({"ordinal": p["ordinal"], "description": p["description"], "refs": inhouse, "cls": cls})
            if p["unit_rate"] > 0 and cls == "no_norm":
                priced_without_norm += 1
                flags.append({"ordinal": p["ordinal"], "check": "priced_without_norm", "evidence": f"цена {p['unit_rate']} без обосновка"})

        # Reverse-combo: in-house lines whose work DOES exist in the СЕК
        # library — a doctrine violation (in-house norm justifies only work
        # the canonical books do not cover). Bounded scan; modern equipment
        # lines are skipped (they legitimately have no СЕК norm).
        from app.modules.boq.tender_package import is_modern_non_sek_item
        from app.modules.norm_expansion.gaudi_analysis import norm_candidates

        threshold = float(args.get("reverse_combo_threshold") or 0.72)
        combo_limit = min(max(int(args.get("reverse_combo_limit") or 60), 0), 300)
        checked = 0
        for line in inhouse_lines:
            if checked >= combo_limit:
                break
            if is_modern_non_sek_item(line["description"]):
                continue
            checked += 1
            try:
                cands = await norm_candidates(session, line["description"], None, limit=1)
            except Exception:  # noqa: BLE001
                continue
            if cands and float(cands[0].get("score") or 0) >= threshold:
                flags.append(
                    {
                        "ordinal": line["ordinal"],
                        "check": "sek_work_with_inhouse_norm",
                        "evidence": f"фирмена обосновка {', '.join(line['refs']) or line['cls']}, но библиотеката има {cands[0].get('jifwr')} '{str(cands[0].get('name'))[:60]}' (score {round(float(cands[0].get('score') or 0), 3)})",
                    }
                )

        return {
            "renderer": "audit_report",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "leaf_lines": len(positions),
                "norm_counts": counts,
                "priced_without_norm": priced_without_norm,
                "ordinals": {k: v[:80] for k, v in classes.items() if v},
                "flags": flags[:400],
                "reverse_combo": {"checked": checked, "threshold": threshold, "limit": combo_limit},
                "note": "ФА-/FA- codes and non-library origins are in-house norms; a jifwr missing from oe_norm_task is 'не е установено', never assumed СЕК.",
            },
            "summary": (
                f"Обосновки на '{boq.name}': СЕК={counts['sek_norm']}, фирмени={counts['inhouse_norm']}, "
                f"непроверени={counts['unverified_norm']}, чернови={counts['inhouse_draft']}, без={counts['no_norm']}"
                + (f" | {priced_without_norm} оценени без норма" if priced_without_norm else "")
                + (f" | {sum(1 for f in flags if f['check']=='sek_work_with_inhouse_norm')} фирмени при налична СЕК" if checked else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_audit_boq_norms failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_tender_readiness(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """One-call readiness verdict: every local audit plus the tender's rules.

    Runs the SAME audit handlers (coverage/units/descriptions/prices/math/
    norms/language — the trace is the real run, not a copy), then scores the
    measurable tender requirements from ``inspect_eop_tender`` and
    ``tender_requirements_checklist`` against the bill's own numbers.
    """
    try:
        import asyncio as _asyncio

        loaded = await _load_boq_positions(session, args, user_id)
        if isinstance(loaded, dict):
            return loaded
        boq, positions, _boqs = loaded

        audits: dict[str, Any] = {}
        for name, handler in (
            ("math", handle_audit_boq_math),
            ("norms", handle_audit_boq_norms),
            ("language", handle_audit_boq_language),
            ("units", handle_audit_boq_units),
            ("descriptions", handle_audit_boq_descriptions),
            ("prices", handle_audit_boq_prices),
            ("coverage", handle_analyze_boq_coverage),
        ):
            res = await handler(session, args, user_id)
            audits[name] = res.get("data") if isinstance(res, dict) else {"error": "no data"}

        unpriced = [p for p in positions if not p["unit_rate"]]
        grand_total = round(sum(p["total"] for p in positions), 2)

        tender_id = _tender_id_arg(args)
        intel: dict[str, Any] | None = None
        if tender_id:
            from app.modules.boq.tender_package import inspect_eop_tender

            intel = await _asyncio.to_thread(
                inspect_eop_tender, f"T{tender_id}", search_roots=args.get("search_roots")
            )

        requirements: list[dict[str, Any]] = []

        def _req(name: str, status: str, evidence: str) -> None:
            requirements.append({"requirement": name, "status": status, "evidence": evidence})

        priced_pct = round(100.0 * (len(positions) - len(unpriced)) / max(1, len(positions)), 1)
        _req(
            "КСС (Образец 2.1) — всички редове оценени",
            "satisfied" if not unpriced else "missing",
            f"{len(positions) - len(unpriced)}/{len(positions)} оценени ({priced_pct}%)"
            + (f"; без цена: {', '.join(p['ordinal'] for p in unpriced[:8])}" if unpriced else ""),
        )

        norms = audits.get("norms") or {}
        norm_counts = norms.get("norm_counts") or {}
        no_norm = int(norm_counts.get("no_norm") or 0)
        _req(
            "Анализ на единичната цена за всяка позиция",
            "satisfied" if positions and no_norm == 0 else ("missing" if no_norm else "unknown"),
            f"СЕК={norm_counts.get('sek_norm', 0)}, фирмени={norm_counts.get('inhouse_norm', 0)}"
            + (f", без норма={no_norm}" if no_norm else "")
            + (f", непроверени={norm_counts.get('unverified_norm', 0)}" if norm_counts.get("unverified_norm") else ""),
        )

        math_data = audits.get("math") or {}
        arith = int((math_data.get("check_counts") or {}).get("arithmetic_mismatch") or 0)
        _req(
            "Аритметика на КСС (количество × цена = стойност)",
            "satisfied" if arith == 0 else "missing",
            f"{arith} сметни грешки" if arith else "всички редове сметат",
        )

        if intel is not None:
            cap = intel.get("budget_cap_no_vat_eur")
            if cap is not None:
                _req(
                    "Оферта ≤ прогнозна стойност без ДДС",
                    "satisfied" if grand_total <= float(cap) else "missing",
                    f"КСС сума {grand_total} EUR vs таван {cap} EUR"
                    + (f" (надвишение {round(grand_total - float(cap), 2)})" if grand_total > float(cap) else f" (резерв {round(float(cap) - grand_total, 2)})"),
                )
            else:
                _req("Оферта ≤ прогнозна стойност без ДДС", "unknown", f"прогнозната стойност {_UNKNOWN} от документите")
            sched = intel.get("schedule_constraints") or {}
            _req(
                "Линеен график ≤ макс. календарни дни",
                "unknown",
                f"макс. срок {sched.get('max_calendar_days') or _UNKNOWN} дни; локалният график не е генериран — използвай generate_eop_tender_package",
            )
            ceilings = intel.get("pricing_ceilings") or {}
            _req(
                "Ценообразуващи тавани (ДРТ/ДРМ/ДСР/Печалба)",
                "unknown",
                f"извлечени тавани: {ceilings}; проверката става върху генерираните анализи — evaluate_tender_package",
            )
            for trap in (intel.get("disqualification_traps") or [])[:8]:
                _req("Дисквалифицираща клауза", "unknown", trap)
        else:
            _req("Тендерни изисквания", "unknown", "tender_id не е зададен — само локалните проверки са отчетени")

        from app.modules.boq.eop_dossier import tender_requirements_checklist

        checklist = tender_requirements_checklist()
        satisfied = sum(1 for r in requirements if r["status"] == "satisfied")
        missing = sum(1 for r in requirements if r["status"] == "missing")
        unknown = sum(1 for r in requirements if r["status"] == "unknown")

        return {
            "renderer": "audit_report",
            "data": {
                "boq_id": str(boq.id),
                "boq_name": boq.name,
                "tender_id": f"T{tender_id}" if tender_id else None,
                "verdicts": requirements,
                "score": {"satisfied": satisfied, "missing": missing, "unknown": unknown, "total": len(requirements)},
                "audits": audits,
                "requirements_sheet": checklist,
                "bill": {"leaf_lines": len(positions), "unpriced": len(unpriced), "grand_total": grand_total},
                "note": "'unknown' means the fact is not measurable from the pulled data — it is never guessed.",
            },
            "summary": (
                f"Готовност на '{boq.name}'"
                + (f" за T{tender_id}" if tender_id else "")
                + f": {satisfied} покрити, {missing} липсващи, {unknown} без данни от {len(requirements)} изисквания"
            ),
        }
    except Exception as exc:
        logger.exception("handle_tender_readiness failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


async def handle_export_tender_zip(session: AsyncSession, args: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Assemble the submission ZIP: the 5-file package + audit sheet + project card.

    Generates (or reuses) the package through ``generate_boq_tender_package``,
    bundles it into ``submission_T<tid>_<boq8>.zip`` in the exports dir, and
    returns the path + manifest. The operator downloads it explicitly — the
    tool only reports where the artifact is.
    """
    try:
        import asyncio as _asyncio
        import json as _json
        import re
        import zipfile
        from datetime import UTC, datetime
        from pathlib import Path

        from sqlalchemy import text as _sql

        from app.modules.boq.tender_package import sandbox_confined_dir

        boq_id_raw = str(args.get("boq_id") or "").strip()
        if not boq_id_raw:
            return {"renderer": "error", "data": {"error": "boq_id required"}, "summary": "Error: boq_id required"}

        # boq -> project resolution for the access gate (lanes pass boq_id only).
        proj_row = (
            await session.execute(
                _sql("SELECT project_id FROM oe_boq_boq WHERE id = :b"), {"b": boq_id_raw}
            )
        ).scalar_one_or_none()
        if proj_row is None:
            return {"renderer": "error", "data": {"error": "BOQ not found"}, "summary": "Error: BOQ not found"}
        try:
            await _require_project_access(session, uuid.UUID(str(proj_row)), user_id)
        except ToolAuthError as te:
            return _auth_error(str(te))

        tender_id = _tender_id_arg(args)
        tid_tag = re.sub(r"[^0-9A-Za-z_-]", "", str(tender_id or "BOQ"))
        exports_root = Path(__file__).resolve().parents[5] / "erp-data" / "exports"
        exports_root.mkdir(parents=True, exist_ok=True)

        # Write path: confine to a strict subdirectory under <checkout>/erp-data/exports
        # so generation, zip download, and open-export-folder share the same boundary.
        from app.modules.boq.tender_package import exports_confined_dir

        out_dir = exports_confined_dir(args.get("output_dir")) or exports_root / f"{tid_tag}_{boq_id_raw[:8]}"
        package_files = [
            "КСС.xlsx",
            "анализни_цени.xlsx",
            "Линеен календарен график.xlsx",
            "Диаграма на работната ръка.xlsx",
            "диаграма на механизацията.xlsx",
        ]
        missing = [f for f in package_files if not (out_dir / f).exists()]

        audit: dict[str, Any] | None = None
        generated = False
        if missing or args.get("regenerate"):
            from app.modules.boq.tender_package import TenderPackageRequest, generate_boq_tender_package

            req = TenderPackageRequest(
                tender_id=tender_id,
                duration_days=int(args["duration_days"]) if args.get("duration_days") else None,
                output_dir=str(out_dir),
                search_roots=args.get("search_roots"),
            )
            audit = await generate_boq_tender_package(session, boq_id_raw, req)
            if audit and audit.get("output_dir"):
                out_dir = Path(str(audit["output_dir"]))
            generated = True
            missing = [f for f in package_files if not (out_dir / f).exists()]
            if missing:
                return {
                    "renderer": "error",
                    "data": {"error": "package generation incomplete", "missing_files": missing, "audit": audit},
                    "summary": f"Пакетът не е пълен — липсват: {', '.join(missing)}",
                }
        else:
            from app.modules.boq.tender_package import (
                TenderPackageRequest,
                inspect_eop_tender,
                validate_zop_package_files,
            )

            intel = await _asyncio.to_thread(inspect_eop_tender, f"T{tender_id}", search_roots=args.get("search_roots")) if tender_id else None
            req = TenderPackageRequest(
                tender_id=tender_id,
                # None = validate against the schedule file's own term (no static default).
                duration_days=(
                    int(args["duration_days"]) if args.get("duration_days")
                    else _clamped_package_duration(
                        (intel or {}).get("schedule_constraints", {}).get("recommended_calendar_days")
                    )
                ),
            )
            audit = await _asyncio.to_thread(validate_zop_package_files, out_dir, req, tender_intel=intel)

        # Project card from the dossier (when pulled) rides inside the zip.
        card_src: Path | None = None
        if tender_id:
            from app.modules.boq.eop_dossier import DOSSIER_ROOT

            cand = DOSSIER_ROOT / f"T{tender_id}" / "project_card.md"
            card_src = cand if cand.exists() else None

        manifest_payload = {
            "tender_id": f"T{tender_id}" if tender_id else None,
            "boq_id": boq_id_raw,
            "generated_at": datetime.now(UTC).isoformat(),
            "package_dir": str(out_dir),
            "files": [{"name": f, "bytes": (out_dir / f).stat().st_size} for f in package_files if (out_dir / f).exists()],
            "zop_gate": {"passed": (audit or {}).get("passed"), "checks": (audit or {}).get("compliance_checks") or (audit or {}).get("checks")},
            "project_card": card_src.name if card_src else _UNKNOWN,
        }
        (out_dir / "_package_manifest.json").write_text(
            _json.dumps(manifest_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        audit_lines = [f"ZOP gate passed: {manifest_payload['zop_gate']['passed']}"]
        for c in manifest_payload["zop_gate"]["checks"] or []:
            if isinstance(c, dict):
                audit_lines.append(f"- [{'OK' if c.get('passed') else 'FAIL'}] {c.get('check')}: {str(c.get('detail') or '')[:160]}")
        (out_dir / "AUDIT.txt").write_text("\n".join(audit_lines), encoding="utf-8")

        zip_name = f"submission_T{tender_id or 'BOQ'}_{boq_id_raw[:8]}.zip"
        zip_path = exports_root / zip_name
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in package_files + ["_package_manifest.json", "AUDIT.txt"]:
                fp = out_dir / f
                if fp.exists():
                    zf.write(fp, arcname=f)
            if card_src:
                zf.write(card_src, arcname="project_card.md")

        return {
            "renderer": "generic_table",
            "data": {
                "zip_path": str(zip_path),
                "zip_name": zip_name,
                "zip_bytes": zip_path.stat().st_size,
                "package_dir": str(out_dir),
                "files": manifest_payload["files"],
                "generated": generated,
                "zop_gate_passed": manifest_payload["zop_gate"]["passed"],
                "project_card_included": bool(card_src),
                "note": "Изтегли файла от zip_path — нищо не е качено или изпратено само по себе си.",
            },
            "summary": (
                f"Пакет {zip_name}: {len(manifest_payload['files'])} файла, "
                f"ZOP gate passed={manifest_payload['zop_gate']['passed']}"
                + (", генериран наново" if generated else ", от съществуващ пакет")
                + (", с проектна карта" if card_src else "")
            ),
        }
    except Exception as exc:
        logger.exception("handle_export_tender_zip failed")
        return {"renderer": "error", "data": {"error": str(exc)}, "summary": f"Error: {exc}"}


# Permission classifier - keep in sync with TOOL_HANDLER_MAP below.
# Every handler here reads: all ``get_*`` / ``search_*`` / ``compare_projects``
# / ``run_validation`` (the latter returns a report from the persisted
# ValidationReport table - no mutation, no side effects).
#
# Changes are the ``propose_*`` tools of ``app.modules.erp_chat.actions``. They
# are not in this map and never meet the manager gate: a proposal writes
# nothing but a pending card, and the change happens when a person clicks
# Apply, under the record's own REST gates evaluated for that person. The
# assistant never has more rights than the person who clicks Apply; apply
# re-runs the REST gates.
#
# ``write`` stays as the fail-closed class for a handler that would write
# directly. None should exist (CLAUDE.md constraint 6): add an ActionSpec
# instead. A new handler left out of this map defaults to ``read``.
TOOL_PERMISSIONS: dict[str, ToolPermission] = {
    "get_all_projects": "read",
    "get_project_summary": "read",
    "get_boq_items": "read",
    "get_schedule": "read",
    "get_validation_results": "read",
    "get_risk_register": "read",
    "search_cwicr_database": "read",
    "suggest_norm": "read",
    "match_prices": "read",
    "norm_analysis": "read",
    "find_precedents": "read",
    "synthesize_norm": "read",
    "describe_corpus": "read",
    "get_cost_model": "read",
    "compare_projects": "read",
    "run_validation": "read",
    "suggest_prices": "read",
    "search_boq_positions": "read",
    "search_documents": "read",
    "search_tasks": "read",
    "search_risks": "read",
    "search_bim_elements": "read",
    "search_rfis": "read",
    "search_submittals": "read",
    "search_correspondence": "read",
    "search_anything": "read",
    "analyze_boq_coverage": "read",
    "audit_boq_units": "read",
    "audit_boq_prices": "read",
    "audit_boq_descriptions": "read",
    "resolve_project": "read",
    "get_position": "read",
    "list_pending_actions": "read",
    "get_action_status": "read",
    "index_health": "read",
    "recent_boq_changes": "read",
    "project_health": "read",
    "web_search": "read",
    "fetch_url": "read",
    "memory": "read",
    "linear_schedule": "read",
    "inspect_eop_tender": "read",
    "read_eop_tender_document": "read",
    "browse_norm_library": "read",
    "generate_eop_tender_package": "read",
    "evaluate_tender_package": "read",
    "pull_eop_dossier": "read",
    "pull_eop_offers": "read",
    "evaluate_bid_offers": "read",
    "evaluate_tender_offers": "read",
    "search_tender_history": "read",
    "tender_requirements_checklist": "read",
    "tender_note": "read",
    "market_intel": "read",
    # P3 EOP dossier lane + P4 audit lane (AIHUB_DESIGN §4). All read-class:
    # the audits mutate nothing, eop_project_card writes only declared
    # artefacts (dossier file + memory row + a PENDING proposal card — the
    # project is created by a person's Apply under the REST gates), and
    # export_tender_zip writes files into the exports dir exactly like
    # generate_eop_tender_package already does.
    "eop_dossier_status": "read",
    "eop_project_card": "read",
    "audit_boq_language": "read",
    "audit_boq_math": "read",
    "audit_boq_norms": "read",
    "tender_readiness": "read",
    "export_tender_zip": "read",
    # AI-HUB pricing lane (AIHUB_DESIGN §4-5). propose_pricing_for_lines is
    # "read" on purpose and never meets the manager gate, same as every
    # propose_*: it writes only pending ChatAction cards in a batch; the rate
    # commits when a person applies a card under the record's own REST gates.
    "list_unpriced_positions": "read",
    "get_price_suggestions": "read",
    "propose_pricing_for_lines": "read",
    "pricing_cards_for_lines": "read",
    "explain_price_match": "read",
    "tender_compliance_scan": "read",
    "legal_article": "read",
    "legal_lookup": "read",
}


TOOL_HANDLER_MAP: dict[str, Any] = {
    "get_all_projects": handle_get_all_projects,
    "get_project_summary": handle_get_project_summary,
    "get_boq_items": handle_get_boq_items,
    "get_schedule": handle_get_schedule,
    "get_validation_results": handle_get_validation_results,
    "get_risk_register": handle_get_risk_register,
    "search_cwicr_database": handle_search_cwicr_database,
    "suggest_norm": handle_suggest_norm,
    "match_prices": handle_match_prices,
    "norm_analysis": handle_norm_analysis,
    "find_precedents": handle_find_precedents,
    "synthesize_norm": handle_synthesize_norm,
    "describe_corpus": handle_describe_corpus,
    "get_cost_model": handle_get_cost_model,
    "compare_projects": handle_compare_projects,
    "run_validation": handle_run_validation,
    "suggest_prices": handle_suggest_prices,
    "search_boq_positions": handle_search_boq_positions,
    "search_documents": handle_search_documents,
    "search_tasks": handle_search_tasks,
    "search_risks": handle_search_risks,
    "search_bim_elements": handle_search_bim_elements,
    "search_rfis": handle_search_rfis,
    "search_submittals": handle_search_submittals,
    "search_correspondence": handle_search_correspondence,
    "search_anything": handle_search_anything,
    "analyze_boq_coverage": handle_analyze_boq_coverage,
    "audit_boq_units": handle_audit_boq_units,
    "audit_boq_prices": handle_audit_boq_prices,
    "audit_boq_descriptions": handle_audit_boq_descriptions,
    "resolve_project": handle_resolve_project,
    "get_position": handle_get_position,
    "list_pending_actions": handle_list_pending_actions,
    "get_action_status": handle_get_action_status,
    "index_health": handle_index_health,
    "recent_boq_changes": handle_recent_boq_changes,
    "project_health": handle_project_health,
    "web_search": handle_web_search,
    "fetch_url": handle_fetch_url,
    "memory": handle_memory,
    "linear_schedule": handle_linear_schedule,
    "inspect_eop_tender": handle_inspect_eop_tender,
    "read_eop_tender_document": handle_read_eop_tender_document,
    "browse_norm_library": handle_browse_norm_library,
    "generate_eop_tender_package": handle_generate_eop_tender_package,
    "evaluate_tender_package": handle_evaluate_tender_package,
    "pull_eop_dossier": handle_pull_eop_dossier,
    "pull_eop_offers": handle_pull_eop_offers,
    "evaluate_bid_offers": handle_evaluate_bid_offers,
    "evaluate_tender_offers": handle_evaluate_tender_offers,
    "search_tender_history": handle_search_tender_history,
    "tender_requirements_checklist": handle_tender_requirements_checklist,
    "tender_note": handle_tender_note,
    "market_intel": handle_market_intel,
    "eop_dossier_status": handle_eop_dossier_status,
    "eop_project_card": handle_eop_project_card,
    "audit_boq_language": handle_audit_boq_language,
    "audit_boq_math": handle_audit_boq_math,
    "audit_boq_norms": handle_audit_boq_norms,
    "tender_readiness": handle_tender_readiness,
    "export_tender_zip": handle_export_tender_zip,
    "list_unpriced_positions": handle_list_unpriced_positions,
    "get_price_suggestions": handle_get_price_suggestions,
    "propose_pricing_for_lines": handle_propose_pricing_for_lines,
    "pricing_cards_for_lines": handle_pricing_cards_for_lines,
    "explain_price_match": handle_explain_price_match,
    "tender_compliance_scan": handle_tender_compliance_scan,
    "legal_article": handle_legal_article,
    "legal_lookup": handle_legal_lookup,
}
