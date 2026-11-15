"""Lane <-> tool-schema contract: every hub_command lane step must emit
args the target tool actually declares.

The bug class this guards: a lane step emitting an arg the tool does not
accept (``suggest_prices`` getting ``boq_id`` while ``project_id`` was
declared required) or an arg shape the parser rejects (``line_filter:
{}``). Both surfaced as mid-lane tool errors that KIMI then had to
self-recover - the lane must be correct on its own.

For every mode in ``workflows._LANES`` we resolve the step list with a
fake-but-plausible context (no DB calls - lane builders only assemble
args) and assert, per step:

- the tool exists in the read-tool registry or the propose_* action specs;
- every arg name is declared in the tool's ``input_schema.properties``;
- every ``required`` schema name is present in the step's args.
"""

from __future__ import annotations

import uuid

import pytest

from app.modules.erp_chat import tools, workflows

_BOQ = str(uuid.uuid4())
_PROJECT = str(uuid.uuid4())
_TENDER = "T615649"
_POSITION = str(uuid.uuid4())

# Each mode gets the minimal params a menu pick would carry. ctx_boq_id is
# what client_context.boq_id provides; pricing modes must work on it alone.
_CTX = {
    "pricing.auto_apply": ({}, _BOQ),
    "pricing.suggest": ({}, _BOQ),
    "pricing.investigate": ({}, _BOQ),                    # no target -> first unpriced
    "eop.load": ({"tender_id": _TENDER}, None),
    "audit.boq": ({}, _BOQ),
    "audit.eop": ({"tender_id": _TENDER}, _BOQ),
}

_SCHEMAS = {t["name"]: t.get("input_schema") or {} for t in tools.TOOL_DEFINITIONS}
# propose_* tools are advertised through the action registry, not the read
# tool definitions - they accept the same documented args by construction.
_SCHEMAS.setdefault(
    "propose_pricing_for_lines",
    {"properties": {"project_id": {}, "boq_id": {}, "line_filter": {}}, "required": []},
)
_SCHEMAS.setdefault(
    "propose_create_project",
    {"properties": {"name": {}, "buyer": {}, "tender_id": {}, "meta": {}}, "required": []},
)


@pytest.mark.parametrize("mode", sorted(_CTX))
def test_lane_steps_match_tool_schemas(mode: str) -> None:
    params, ctx_boq = _CTX[mode]
    steps = workflows.steps_for(mode, params, ctx_boq_id=ctx_boq)
    assert steps, f"lane {mode} resolved to no steps"
    for step in steps:
        schema = _SCHEMAS.get(step.tool)
        assert schema is not None, f"{mode}: unknown tool '{step.tool}'"
        props = set(schema.get("properties") or {})
        emitted = set(step.args)
        assert emitted <= props, (
            f"{mode} -> {step.tool}: undeclared args {emitted - props} "
            f"(schema knows {sorted(props)})"
        )
        missing = set(schema.get("required") or []) - emitted
        assert not missing, (
            f"{mode} -> {step.tool}: required args {missing} not emitted "
            f"(emitted {sorted(emitted)})"
        )


def test_investigate_explicit_targets() -> None:
    """position_id / ordinal / query forms all emit schema-clean args."""
    for params in (
        {"position_id": _POSITION},
        {"ordinal": "403"},
        {"query": "ЗАСИПВАНЕ С ТРАМБОВАНЕ", "unit": "м3"},
    ):
        steps = workflows.steps_for("pricing.investigate", params, ctx_boq_id=_BOQ)
        assert steps and len(steps) >= 1
        step = steps[-1]
        assert step.tool == "explain_price_match"
        emitted = set(step.args)
        props = set(_SCHEMAS["explain_price_match"]["properties"])
        assert emitted <= props, f"undeclared args {emitted - props}"


def test_no_line_filter_means_no_filter_key() -> None:
    """``line_filter`` must not be emitted as an empty dict - the parser
    rejects the shape; absence already means 'all lines'."""
    steps = workflows.steps_for("pricing.suggest", {}, ctx_boq_id=_BOQ)
    for step in steps:
        assert step.args.get("line_filter") is None, (
            f"{step.tool} got line_filter={step.args.get('line_filter')!r}"
        )


def test_derived_duration_respects_request_bounds() -> None:
    """A tender can legitimately recommend fewer calendar days than the
    package model's floor (T615402 recommends 9; ge=10). Derived durations
    fed into TenderPackageRequest must be clamped to the model's own
    declared bounds - explicit user args are validated honestly instead.
    Guards the evaluate/export crash observed live on audit.eop."""
    from app.modules.boq.tender_package import TenderPackageRequest
    from app.modules.erp_chat.tools import _clamped_package_duration

    fld = TenderPackageRequest.model_fields["duration_days"]
    lo = next(int(m.ge) for m in fld.metadata if getattr(m, "ge", None) is not None)
    hi = next(int(m.le) for m in fld.metadata if getattr(m, "le", None) is not None)

    assert _clamped_package_duration(lo - 1) == lo
    assert _clamped_package_duration(hi + 1) == hi
    assert _clamped_package_duration(9) == lo
    assert _clamped_package_duration(120) == 120
    assert _clamped_package_duration(None) is None
    assert _clamped_package_duration(0) is None
    # The clamped output must always construct a valid request.
    for v in (9, 1, lo - 1, hi + 10, 5000):
        req = TenderPackageRequest(duration_days=_clamped_package_duration(v))
        assert lo <= req.duration_days <= hi


def test_resolve_project_id_names_the_real_illness() -> None:
    """A boq_id that does not resolve must surface 'BOQ not found' - not
    'Missing required field project_id', which mis-reported a nonexistent
    BOQ as a missing argument (observed live: the caller pasted a valid-
    looking UUID belonging to no bill in the database)."""
    import asyncio
    from app.modules.erp_chat.tools import _resolve_project_id, ToolAuthError

    class _StubResult:
        def __init__(self, value):
            self._value = value

        def scalar(self):
            return self._value

    class _StubSession:
        def __init__(self, value):
            self._value = value
            self.seen_sql = []

        async def execute(self, stmt, params=None):
            self.seen_sql.append(str(stmt))
            return _StubResult(self._value)

    async def _run():
        ghost = str(uuid.uuid4())
        s_missing = _StubSession(None)
        try:
            await _resolve_project_id(s_missing, {"boq_id": ghost})
            raise AssertionError("expected ToolAuthError")
        except ToolAuthError as exc:
            assert "BOQ not found" in str(exc), str(exc)
            assert ghost in str(exc)

        s_found = _StubSession(_PROJECT)
        got = await _resolve_project_id(s_found, {"boq_id": ghost})
        assert got == _PROJECT

        # explicit project_id wins without any DB lookup
        s_none = _StubSession(None)
        got = await _resolve_project_id(s_none, {"project_id": _PROJECT, "boq_id": ghost})
        assert got == _PROJECT
        assert not s_none.seen_sql

        # malformed boq_id -> invalid-uuid error, not a raw DB exception
        try:
            await _resolve_project_id(_StubSession(None), {"boq_id": "not-a-uuid"})
            raise AssertionError("expected ToolAuthError")
        except ToolAuthError as exc:
            assert "boq_id" in str(exc)

        # neither supplied -> None (callers then report the missing field)
        assert await _resolve_project_id(_StubSession(None), {}) is None

    asyncio.run(_run())


def test_project_scoped_handlers_use_shared_resolver() -> None:
    """Every project-scoped handler must resolve project context through
    ``_resolve_project_id`` so a pinned boq_id works everywhere - a raw
    ``args.get('project_id')`` parse silently refuses the hub context.
    Static sweep: the literal may only appear inside the resolver itself."""
    import inspect, re
    import app.modules.erp_chat.tools as T

    src = inspect.getsource(T)
    hits = [
        src[: m.start()].count("\n") + 1
        for m in re.finditer(
            r'_parse_uuid\(\s*args\.get\("project_id"\)\s*,\s*"project_id"', src
        )
    ]
    assert not hits, (
        f"raw project_id parses at lines {hits} - "
        "route them through _resolve_project_id"
    )
