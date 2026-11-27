"""Project keys added by v74 cascade, nullable columns included.

The first version of ``v74_project_foreign_keys`` gave nullable ``project_id``
columns ``ON DELETE SET NULL``. In many of those tables a NULL ``project_id``
means "shared by every project" (company-wide BI reports, saved filters and KPI
definitions, portfolio KPI values, workspace ledger accounts and accounting
connectors, workflow templates, built-in methodologies, tenant-wide service
schedules, a user's global chat memory, a tenant-global warehouse), so deleting
a project would have turned its private rows into shared ones. The app's own
purge deletes every row carrying the project's id, nullable or not; the key now
says the same.

Exactly the 33 tables the first v74 keyed with ``SET NULL`` are touched, from a
frozen list (taken from the catalog profile of the install it ran on). Matching
by name is not enough: upstream's naming convention gives its own keys the very
name v74 uses, and upstream's four ``SET NULL`` project keys (assemblies, BOQ
activity log, resource assignments, service contracts) are deliberate and stay.

The first v74 also keyed ``oe_einvoice_clearance_document``, whose model says on
purpose that it has none (a cleared document is a fiscal record whose
counterpart a tax authority holds). That key is dropped here.

No rows are changed. Idempotent: a key that already cascades is left alone, so
on an install where the corrected v74 ran first this is a no-op. Downgrade
restores ``SET NULL`` on the same 33 tables and the e-invoice key.

Revision ID: v76_project_fk_cascade
Revises: v75_account_invites
Create Date: 2026-11-27
"""
from __future__ import annotations

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v76_project_fk_cascade"
down_revision: Union[str, Sequence[str], None] = "v75_account_invites"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.v76")

PROJECT = "oe_projects_project"

# The tables whose nullable ``project_id`` the first v74 keyed ``ON DELETE SET
# NULL`` (frozen; a revision must not change behaviour when other files move).
FIRST_V74_SET_NULL = frozenset({
    "oe_ai_agents_run", "oe_ai_estimate_job", "oe_ai_feedback", "oe_analytic_dimension",
    "oe_bi_dashboards_dashboard", "oe_bi_dashboards_kpi_definition", "oe_bi_dashboards_kpi_value",
    "oe_bi_dashboards_report_definition", "oe_bi_dashboards_report_schedule",
    "oe_bi_dashboards_saved_filter", "oe_cost_match_web_estimate", "oe_crm_opportunity",
    "oe_dashboards_preset", "oe_eac_block_graph", "oe_eac_ruleset", "oe_eac_rule",
    "oe_erp_chat_action", "oe_erp_chat_memory", "oe_erp_chat_session",
    "oe_finance_connector_config", "oe_finance_ledger_account", "oe_finance_sync_log",
    "oe_funding_source", "oe_integrations_config", "oe_methodology", "oe_pipeline_run",
    "oe_qms_calibration", "oe_service_recurring_schedule", "oe_supplier_catalogs_stock_movement",
    "oe_supplier_catalogs_warehouse", "oe_takeoff_cad_session", "oe_webhook_leads_source",
    "oe_workflows_approval",
})

# Same set as v74's NO_PROJECT_KEY (copied, not imported).
NO_PROJECT_KEY = frozenset({"oe_einvoice_clearance_document"})

# Keys on ``<table>.project_id`` -> oe_projects_project, with their delete rule
# ('c' cascade, 'n' set null, 'a' no action, 'r' restrict, 'd' set default).
_KEYS = """
select cl.relname as tbl, k.conname, k.confdeltype
from pg_constraint k
join pg_class cl on cl.oid = k.conrelid
join pg_namespace ns on ns.oid = cl.relnamespace
join pg_class pc on pc.oid = k.confrelid
join pg_attribute a on a.attrelid = k.conrelid and a.attnum = k.conkey[1]
where k.contype = 'f' and ns.nspname = 'public' and pc.relname = :project
  and array_length(k.conkey, 1) = 1 and a.attname = 'project_id'
order by 1
"""


def _v74_name(table: str) -> str:
    """The name ``v74_project_foreign_keys`` gives the key it creates."""
    name = f"fk_{table}_project_id_{PROJECT}"
    return name if len(name) <= 63 else f"fk_{table[:40]}_project"


def _keys() -> list[tuple[str, str, str]]:
    return [tuple(r) for r in op.get_bind().execute(sa.text(_KEYS), {"project": PROJECT}).all()]


def _retarget(want: str) -> None:
    bind = op.get_bind()
    code = {"CASCADE": "c", "SET NULL": "n"}[want]
    changed = 0
    for table, conname, deltype in _keys():
        if table not in FIRST_V74_SET_NULL or conname != _v74_name(table) or deltype == code:
            continue
        with bind.begin_nested():
            op.drop_constraint(conname, table, type_="foreignkey")
            op.create_foreign_key(conname, table, PROJECT, ["project_id"], ["id"], ondelete=want)
        changed += 1
        log.info("v76 %s: project key now ON DELETE %s", table, want)
    log.info("v76: %d project key(s) set to ON DELETE %s", changed, want)


def upgrade() -> None:
    for table, conname, _deltype in _keys():
        if table in NO_PROJECT_KEY and conname == _v74_name(table):
            op.drop_constraint(conname, table, type_="foreignkey")
            log.info("v76 %s: project key dropped (keeps none on purpose)", table)
    _retarget("CASCADE")


def downgrade() -> None:
    _retarget("SET NULL")
    insp = sa.inspect(op.get_bind())
    for table in sorted(NO_PROJECT_KEY):
        if not insp.has_table(table):
            continue
        if _v74_name(table) not in {fk.get("name") for fk in insp.get_foreign_keys(table)}:
            op.create_foreign_key(_v74_name(table), table, PROJECT, ["project_id"], ["id"], ondelete="CASCADE")
