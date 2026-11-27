"""A project's rows go with the project: every key to it cascades.

The app's purge (``purge_project_children_without_cascade``) deletes every row
of every table that carries the project's id, nullable column or not. The
database keys must state the same rule, because in many tables a NULL
``project_id`` means "shared by every project" (company-wide BI reports and
saved filters, portfolio KPI values, workspace ledger accounts and accounting
connectors, workflow templates, built-in methodologies, tenant-wide service
schedules, a user's global chat memory). ``ON DELETE SET NULL`` on such a
column turns a deleted project's private rows into shared ones - the first
version of v74 did exactly that (2026-11-27), corrected by v76.

The exceptions are the six keys that upstream declared ``SET NULL`` before
v74, each for a reason of its own, and the tables v74 leaves without a key on
purpose (``NO_PROJECT_KEY``: the e-invoice clearance document, a fiscal record).
A new non-cascading key to the project has to be added here with its reason,
which is the point: the choice is made on purpose, not by default.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

UPSTREAM_SET_NULL = {
    # A sub-project survives its parent.
    ("oe_projects_project", "parent_project_id"),
    # Resources and their assignments outlive one project's use of them.
    ("oe_resources_resource", "home_project_id"),
    ("oe_resources_assignment", "project_id"),
    # A service contract (warranty, maintenance) outlives the build.
    ("oe_service_contract", "project_id"),
    # The BOQ activity log keeps its history.
    ("oe_boq_activity_log", "project_id"),
    # Upstream choice; NULL is a library assembly. The purge deletes a
    # project's assemblies before the project row, so the rule does not fire
    # through the app (reported 2026-11-27, not changed here).
    ("oe_assemblies_assembly", "project_id"),
}

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _project_keys() -> list[tuple[str, str, str]]:
    from tests._pg import _import_all_models

    _import_all_models()
    from app.database import Base

    keys = []
    for table in Base.metadata.sorted_tables:
        for fk in table.foreign_keys:
            if fk.column.table.name == "oe_projects_project" and fk.column.name == "id":
                keys.append((table.name, fk.parent.name, (fk.ondelete or "").upper()))
    return keys


def test_the_model_set_was_actually_read() -> None:
    assert len(_project_keys()) > 200, "too few project keys found - the model import is broken"


def test_every_key_to_a_project_cascades_unless_named() -> None:
    wrong = sorted(
        f"{t}.{c} ON DELETE {rule or 'NO ACTION'}"
        for t, c, rule in _project_keys()
        if rule != "CASCADE" and (t, c) not in UPSTREAM_SET_NULL
    )
    assert not wrong, (
        "these keys to oe_projects_project do not cascade; a project's rows must "
        "go with it (NULL often means 'shared'), or add the key to "
        f"UPSTREAM_SET_NULL with its reason: {wrong}"
    )


def test_the_named_exceptions_still_exist() -> None:
    present = {(t, c) for t, c, _ in _project_keys()}
    stale = sorted(UPSTREAM_SET_NULL - present)
    assert not stale, f"exceptions name keys that no longer exist: {stale}"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "table",
    ["oe_qms_itp_plan", "oe_bi_dashboards_report_definition", "oe_supplier_catalogs_warehouse", "x" * 60],
)
def test_v76_finds_the_keys_by_the_name_v74_gave_them(table: str) -> None:
    v74 = _load("v74_project_foreign_keys")
    v76 = _load("v76_project_fk_cascade")
    assert v76._v74_name(table) == v74._fk_name(table)


def test_a_table_that_keeps_no_project_key_on_purpose_has_none() -> None:
    # e-invoice clearance: a cleared document is a fiscal record whose
    # counterpart a tax authority holds; it must not go with the project.
    v74 = _load("v74_project_foreign_keys")
    v76 = _load("v76_project_fk_cascade")
    assert v74.NO_PROJECT_KEY == v76.NO_PROJECT_KEY == {"oe_einvoice_clearance_document"}
    keyed = {t for t, _c, _r in _project_keys()}
    assert not (v74.NO_PROJECT_KEY & keyed), sorted(v74.NO_PROJECT_KEY & keyed)


def test_v76_and_the_v74_downgrade_never_reach_an_upstream_key() -> None:
    # Upstream's naming convention gives its own project keys the name v74 uses,
    # so both migrations work from frozen table lists, never by name alone. The
    # first draft of v76 matched by name and would have turned upstream's
    # deliberate SET NULL keys into CASCADE (caught by a rolled-back rehearsal).
    v74 = _load("v74_project_foreign_keys")
    v76 = _load("v76_project_fk_cascade")
    upstream_tables = {t for t, c in UPSTREAM_SET_NULL if c == "project_id"}
    assert len(v74.KEYED_BY_V74) == 69
    assert len(v76.FIRST_V74_SET_NULL) == 33
    assert v76.FIRST_V74_SET_NULL <= v74.KEYED_BY_V74
    assert not (v76.FIRST_V74_SET_NULL & upstream_tables)
    assert not (v74.KEYED_BY_V74 & upstream_tables)
    assert not (v76.FIRST_V74_SET_NULL & v76.NO_PROJECT_KEY)


def test_v74_never_detaches_a_row_into_the_shared_scope() -> None:
    src = (VERSIONS / "v74_project_foreign_keys.py").read_text(encoding="utf-8")
    code = src.split('"""', 2)[2]
    assert "SET project_id = NULL" not in code
    assert 'ondelete="SET NULL"' not in code
