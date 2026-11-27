"""Every ``project_id`` column gets a foreign key to its project.

Audit 2026-11-27, the class behind the BIM orphans (v73). 69 tables carried
``project_id`` without a foreign key, so deleting a project left their rows
behind (the user purge of 2026-11-26 left ~1,500 such rows in 26 tables).

Rule (general, read from the database catalog, so tables that exist without a
model are covered too):

* every public base table with a ``project_id`` column and no foreign key on
  it to ``oe_projects_project`` (backup ``*_bak*`` tables excluded);
* if any non-NULL value is not shaped like a project id the table is SKIPPED
  and named - the column may mean something else, nothing is guessed;
* rows naming a project that no longer exists are deleted and the key is
  ``ON DELETE CASCADE`` - for nullable columns too. The app's own purge
  (``purge_project_children_without_cascade``) deletes every row of every
  table that carries the project's id, nullable or not, so the key states the
  same rule. Setting the reference to NULL instead was wrong: in many tables a
  NULL ``project_id`` means "shared by every project" (company-wide reports,
  saved filters, KPI definitions, portfolio KPI values, workspace ledger
  accounts and accounting connectors, workflow templates, built-in
  methodologies, tenant-wide service schedules, a user's global chat memory),
  so detaching turned a deleted project's private rows into shared ones. The
  first version of this file did exactly that on the local install
  (2026-11-27); ``v76_project_fk_cascade`` corrects databases it already ran on;
* tables in ``NO_PROJECT_KEY`` keep no key on purpose, with the reason stated
  there (a fiscal record whose counterpart a tax authority holds must not go
  with the project);
* one savepoint per table: a table whose key cannot be created (type mismatch)
  is rolled back and named, the rest still proceed.

The models declare the same keys (same change). The local install took a full
dump right before; other installs rely on the dump taken before the deploy.
Downgrade drops the keys this migration created; deleted rows are not restored.

Revision ID: v74_project_foreign_keys
Revises: v73_bim_project_foreign_keys
Create Date: 2026-11-27
"""
from __future__ import annotations

import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "v74_project_foreign_keys"
down_revision: Union[str, Sequence[str], None] = "v73_bim_project_foreign_keys"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.v74")

PROJECT = "oe_projects_project"
UUID_RE = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"

_CANDIDATES = """
select c.table_name, c.is_nullable = 'YES' as nullable
from information_schema.columns c
join information_schema.tables t on t.table_schema = c.table_schema and t.table_name = c.table_name
where c.table_schema = 'public' and t.table_type = 'BASE TABLE' and c.column_name = 'project_id'
  and c.table_name <> :project and c.table_name !~ '_bak'
  and not exists (
    select 1 from pg_constraint k
    join pg_attribute a on a.attrelid = k.conrelid and a.attnum = any(k.conkey)
    where k.contype = 'f' and k.conrelid = (c.table_schema || '.' || c.table_name)::regclass
      and a.attname = 'project_id')
order by 1
"""


# Tables whose ``project_id`` deliberately carries no key. Upstream states the
# reason in the model; a key - cascading or not - would contradict it.
NO_PROJECT_KEY = {
    # einvoice_clearance/models.py: "a cleared document is a fiscal record whose
    # counterpart is held by a tax authority" - deleting our side must not take
    # the record of the identifier that authority issued with it.
    "oe_einvoice_clearance_document",
}


def _fk_name(table: str) -> str:
    name = f"fk_{table}_project_id_{PROJECT}"
    return name if len(name) <= 63 else f"fk_{table[:40]}_project"


# data-rewrite-ack: table=<every FK-less project_id table> growth=bounded rows=delete rows naming a deleted project, once
# boot-repair: gap - the boot heal cannot add a key over dangling rows; this migration clears them first, per table
def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text(_CANDIDATES), {"project": PROJECT}).all()
    added = skipped = 0
    for table, _nullable in rows:
        if table in NO_PROJECT_KEY:
            log.info("v74 skip %s: keeps no project key on purpose", table)
            continue
        odd = bind.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE project_id IS NOT NULL AND project_id::text !~ :re"),
            {"re": UUID_RE},
        ).scalar()
        if odd:
            log.warning("v74 skip %s: %d project_id value(s) are not project ids", table, odd)
            skipped += 1
            continue
        dangling = f"project_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {PROJECT} p WHERE p.id::text = {table}.project_id::text)"
        try:
            with bind.begin_nested():
                n = bind.execute(sa.text(f"DELETE FROM {table} WHERE {dangling}")).rowcount
                op.create_foreign_key(_fk_name(table), table, PROJECT, ["project_id"], ["id"], ondelete="CASCADE")
        except sa.exc.DBAPIError as exc:
            log.warning("v74 skip %s: key could not be created (%s)", table, type(exc.orig).__name__)
            skipped += 1
            continue
        added += 1
        if n:
            log.info("v74 %s: %d row(s) naming a deleted project deleted, key ON DELETE CASCADE", table, n)
    log.info("v74: %d foreign key(s) added, %d table(s) skipped", added, skipped)


# The tables this migration keyed on the install it was written against (the
# catalog profile of 2026-11-27, frozen). Downgrade drops keys on these only:
# upstream's naming convention gives its own project keys the very same name,
# so matching by name alone would drop keys this migration never created.
KEYED_BY_V74 = frozenset({
    "oe_ai_agents_run", "oe_ai_estimate_job", "oe_ai_feedback", "oe_analytic_dimension",
    "oe_bi_dashboards_dashboard", "oe_bi_dashboards_kpi_definition", "oe_bi_dashboards_kpi_value",
    "oe_bi_dashboards_report_definition", "oe_bi_dashboards_report_schedule",
    "oe_bi_dashboards_saved_filter", "oe_boq_position_copilot_message", "oe_cost_item_usage",
    "oe_cost_match_pattern", "oe_cost_match_result", "oe_cost_match_review_event",
    "oe_cost_match_web_estimate", "oe_crm_opportunity", "oe_dashboards_preset",
    "oe_design_options_option", "oe_eac_block_graph", "oe_eac_ruleset", "oe_eac_rule",
    "oe_einvoice_clearance_document", "oe_erp_chat_action", "oe_erp_chat_memory",
    "oe_erp_chat_session", "oe_evm_forecast", "oe_finance_budget", "oe_finance_connector_config",
    "oe_finance_evm_snapshot", "oe_finance_invoice", "oe_finance_ledger_account",
    "oe_finance_ledger", "oe_finance_sync_log", "oe_full_evm_baseline", "oe_full_evm_measure",
    "oe_funding_source", "oe_fx_policy", "oe_integrations_config", "oe_methodology",
    "oe_pipeline_run", "oe_portfolio_membership", "oe_procurement_po",
    "oe_procurement_requisition", "oe_qms_audit", "oe_qms_calibration", "oe_qms_inspection",
    "oe_qms_itp_plan", "oe_qms_ncr", "oe_qms_punch_item", "oe_rebar_shape",
    "oe_reporting_generated", "oe_reporting_kpi_snapshot", "oe_rfq_rfq", "oe_schedule_baseline",
    "oe_schedule_evm_snapshot", "oe_schedule_progress", "oe_service_recurring_schedule",
    "oe_supplier_catalogs_po", "oe_supplier_catalogs_pr", "oe_supplier_catalogs_stock_movement",
    "oe_supplier_catalogs_warehouse", "oe_takeoff_cad_session", "oe_teams_team",
    "oe_tendering_package", "oe_transmittals_transmittal", "oe_validation_report",
    "oe_webhook_leads_source", "oe_workflows_approval",
})


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for table in sorted(KEYED_BY_V74):
        if not insp.has_table(table):
            continue
        for fk in insp.get_foreign_keys(table):
            if fk.get("name") == _fk_name(table):
                op.drop_constraint(fk["name"], table, type_="foreignkey")
