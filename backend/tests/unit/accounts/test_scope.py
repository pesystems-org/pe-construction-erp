"""Phase 3 (audit 2026-11-26): the scope rule, the read predicate, the voter filter.

The classification is checked twice: on a synthetic metadata that isolates each
branch of the rule, and on the real metadata as a snapshot of the decisions
the operator confirmed (project scoped, corpus and norm library never, the
company-wide roots yes, owner-keyed tables yes, user-keyed tenant_id re-keyed).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.modules.accounts import scope as scope_mod


def _synthetic_metadata() -> sa.MetaData:
    md = sa.MetaData()
    sa.Table("oe_users_user", md, sa.Column("id", sa.String(36), primary_key=True))
    sa.Table("oe_accounts_account", md, sa.Column("id", sa.String(36), primary_key=True))
    sa.Table(
        "oe_projects_project",
        md,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("oe_users_user.id")),
    )
    sa.Table(  # project-tree child: inherits, not scoped
        "oe_boq_boq",
        md,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("oe_projects_project.id")),
    )
    sa.Table(  # owner-keyed
        "oe_subcontractors_subcontractor",
        md,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_by", sa.String(36)),
    )
    sa.Table(  # platform table referencing users: excluded
        "oe_users_session",
        md,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("oe_users_user.id")),
    )
    sa.Table("oe_equipment_equipment", md, sa.Column("id", sa.String(36), primary_key=True))  # company root
    sa.Table(  # child of a company root via FK: inherits
        "oe_equipment_fuel_log",
        md,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("equipment_id", sa.String(36), sa.ForeignKey("oe_equipment_equipment.id")),
    )
    sa.Table("oe_norm_task", md, sa.Column("id", sa.String(36), primary_key=True))  # reference root
    sa.Table(  # pre-existing user-keyed tenant_id
        "oe_contacts_contact",
        md,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36)),
        sa.Column("created_by", sa.String(36)),
    )
    return md


def test_rule_isolates_each_branch():
    plan = {s.name: s for s in scope_mod.tenant_scoped_tables(_synthetic_metadata())}
    assert plan["oe_projects_project"].rule == "project" and plan["oe_projects_project"].owner_column == "owner_id"
    assert plan["oe_subcontractors_subcontractor"].rule == "owner"
    assert plan["oe_subcontractors_subcontractor"].owner_column == "created_by"
    assert plan["oe_equipment_equipment"].rule == "root"
    assert plan["oe_contacts_contact"].rule == "rekey"
    for never in ("oe_boq_boq", "oe_equipment_fuel_log", "oe_norm_task", "oe_users_session", "oe_users_user"):
        assert never not in plan, never


def test_real_metadata_snapshot_of_operator_decisions():
    from app.database import Base

    scope_mod.import_all_models()
    plan = {s.name: s for s in scope_mod.tenant_scoped_tables(Base.metadata)}
    assert plan["oe_projects_project"].rule == "project"
    assert plan["oe_costs_catalog"].rule in ("owner", "rekey")  # created_by
    assert plan["oe_equipment_equipment"].rule == "root"
    assert plan["oe_fx_rate"].rule == "root"
    assert plan["oe_contacts_contact"].rule in ("rekey", "owner")
    for never in ("oe_costs_item", "oe_norm_task", "oe_norm_precedent", "oe_users_user", "oe_accounts_membership", "oe_boq_boq"):
        assert never not in plan, never
    # Size sanity: the inventory measured ~136 non-project tables + the project.
    assert 100 < len(plan) < 200, len(plan)


def test_ensure_tenant_columns_maps_and_is_idempotent():
    class B(DeclarativeBase):
        pass

    class Owner(B):
        __tablename__ = "oe_users_user"
        id: Mapped[str] = mapped_column(sa.String(36), primary_key=True)

    class Acc(B):
        __tablename__ = "oe_accounts_account"
        id: Mapped[str] = mapped_column(sa.String(36), primary_key=True)

    class Sub(B):
        __tablename__ = "oe_subcontractors_subcontractor"
        id: Mapped[str] = mapped_column(sa.String(36), primary_key=True)
        created_by: Mapped[str | None] = mapped_column(sa.String(36))

    import unittest.mock as um

    with um.patch.object(scope_mod, "import_all_models", lambda: None):
        added = scope_mod.ensure_tenant_columns(B)
        again = scope_mod.ensure_tenant_columns(B)
    assert added == 1 and again == 0
    assert "tenant_id" in Sub.__table__.c
    assert hasattr(Sub, "tenant_id")
    assert "tenant_id" not in Owner.__table__.c


def _cls(table_name: str, with_col: bool = True):
    col = sa.column("tenant_id") if with_col else None
    return SimpleNamespace(tenant_id=col, __table__=SimpleNamespace(name=table_name)) if with_col else SimpleNamespace(__table__=SimpleNamespace(name=table_name))


def test_predicate_strict_for_project_and_lenient_elsewhere():
    acc = uuid.uuid4()
    scope = scope_mod.RequestScope(acc, False)
    assert str(scope_mod.tenant_predicate(_cls("oe_x", with_col=False), scope)) == "true"
    assert str(scope_mod.tenant_predicate(_cls("oe_projects_project"), scope)) == "tenant_id = :tenant_id_1"
    lenient = str(scope_mod.tenant_predicate(_cls("oe_equipment_equipment"), scope))
    assert "tenant_id = :tenant_id_1" in lenient and "tenant_id IS NULL" in lenient


def test_predicate_for_anonymous_scope_fails_closed_on_project():
    scope = scope_mod.RequestScope(None, False)
    assert str(scope_mod.tenant_predicate(_cls("oe_projects_project"), scope)) == "false"
    assert str(scope_mod.tenant_predicate(_cls("oe_equipment_equipment"), scope)) == "tenant_id IS NULL"


def test_request_scope_roundtrip_and_platform_admin():
    assert scope_mod.current_scope() is None and scope_mod.filtering_active() is False
    tok = scope_mod.bind_request_scope(scope_mod.scope_from_payload({"tenant_id": str(uuid.uuid4()), "is_platform_admin": True}))
    try:
        assert scope_mod.is_platform_admin_request() is True
        assert scope_mod.filtering_active() is False  # platform admin: no narrowing
    finally:
        scope_mod.reset_request_scope(tok)
    tok = scope_mod.bind_request_scope(scope_mod.scope_from_payload({"tenant_id": "not-a-uuid"}))
    try:
        assert scope_mod.current_account_id() is None and scope_mod.filtering_active() is True
    finally:
        scope_mod.reset_request_scope(tok)
    assert scope_mod.current_scope() is None


def test_voter_filter_lets_shared_rows_vote_and_blocks_foreign_catalogs():
    mine = str(uuid.uuid4())
    other = str(uuid.uuid4())
    f = scope_mod.voter_allowed_for(frozenset({mine}))
    assert f is not None
    assert f(SimpleNamespace(meta={"catalog_id": None})) is True
    assert f(SimpleNamespace(meta={})) is True
    assert f(SimpleNamespace(meta={"catalog_id": mine})) is True
    assert f(SimpleNamespace(meta={"catalog_id": other})) is False
    assert scope_mod.voter_allowed_for(None) is None
    strict = scope_mod.voter_allowed_for(frozenset())
    assert strict(SimpleNamespace(meta={"catalog_id": other})) is False
    assert strict(SimpleNamespace(meta={"catalog_id": None})) is True
