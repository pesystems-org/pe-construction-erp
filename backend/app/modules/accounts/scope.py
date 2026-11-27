# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Account scope: which tables carry ``tenant_id``, and the filter that reads it.

Security audit 2026-11-26, phase 3 (SECURITY_AUDIT_2026-11-26.md §2c). Four
mechanisms, all general - no table is scoped by naming it in a router:

1. **Classification rule** (:func:`tenant_scoped_tables`): from the ORM
   metadata alone, decide which tables carry an account column and where its
   backfill comes from. The project table; every table with an owner/creator
   column or a FK to users (minus the platform tables); the company-wide
   roots (tables with no scope path at all, in the company-wide module
   prefixes); and the tables that already carried a user-keyed ``tenant_id``
   (re-keyed user -> account). Project-tree tables (268 with ``project_id``,
   190 reached through a FK chain, 5 via a BOQ) are NOT in the set: they
   inherit through the project, which the filter below makes account-aware.

2. **Dynamic columns** (:func:`ensure_tenant_columns`): the ``tenant_id``
   column is appended to those tables and mapped onto their classes at boot,
   from the same rule, so 136 model files do not each grow a copy-pasted
   column that one of them would forget. Alembic ``v70`` adds and backfills
   the same set in the database.

3. **Request scope** (:func:`bind_request_scope`): the caller's account and
   platform-admin flag, bound per request from the DB-hydrated payload (never
   from the raw token), read by the listeners and by the pricing predicates.

4. **ORM filter + stamp** (:func:`install_scope_listeners`): a
   ``do_orm_execute`` listener adds ``with_loader_criteria`` to every ORM
   SELECT for every mapped class that has the column, whenever a request scope
   is bound and the caller is not a platform admin. The default predicate for
   the first rollout is *mine or unowned* (``tenant_id = :me OR tenant_id IS
   NULL``) - a row the backfill could not attribute stays visible rather than
   vanishing; the project table is strict (``tenant_id = :me``). A
   ``before_flush`` listener stamps ``tenant_id`` on new rows that lack one and
   refuses a row aimed at another account. Background work (no request bound)
   is untouched, exactly like the RLS listener.

Raw ``text()`` SQL is outside the ORM filter - the documented residual that
phase 5 (RLS) closes.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
import uuid
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import Column, ForeignKey, MetaData, Table, bindparam, event, false, or_, true
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

logger = logging.getLogger(__name__)

TENANT_COLUMN: Final[str] = "tenant_id"
PROJECT_TABLE: Final[str] = "oe_projects_project"
ACCOUNT_TABLE: Final[str] = "oe_accounts_account"
USERS_TABLE: Final[str] = "oe_users_user"
BOQ_TABLE: Final[str] = "oe_boq_boq"

#: Columns that name a row's owner, in the order the backfill prefers them.
OWNER_COLUMNS: Final[tuple[str, ...]] = ("owner_id", "created_by", "user_id", "uploaded_by", "actor_id", "author_id")

#: Platform-level tables: identity and the account machinery itself. Never
#: account-scoped even though they reference users.
PLATFORM_TABLES: Final[frozenset[str]] = frozenset(
    {
        USERS_TABLE,
        "oe_users_session",
        "oe_users_api_key",
        ACCOUNT_TABLE,
        "oe_accounts_membership",
        # account-keyed by its own account_id; the accounts service filters it
        "oe_accounts_invite",
    }
)

#: Module prefixes whose root tables (no scope path) are company data, not
#: global reference. A root outside these prefixes (norm library, cost corpus,
#: countries, tax regimes, carbon / price-index factors, caches) stays global.
COMPANY_WIDE_PREFIXES: Final[tuple[str, ...]] = (
    "oe_equipment_",
    "oe_supplier_catalogs_",
    "oe_fx_",
    "oe_crm_",
    "oe_assemblies_",
    "oe_contracts_",
    "oe_service_",
    "oe_hse_",
    "oe_bi_dashboards_",
    "oe_notification_",
    "oe_resources_",
    "oe_portfolio_",
    "oe_clash_",
    "oe_einvoice_",
    "oe_finance_",
    "oe_eac_",
)

#: Tables whose NULL ``tenant_id`` means "shared by every account" by design
#: (operator decision 2026-11-26: FX market rates are shared, an
#: account-entered rate is private). Documented for phase 5's RLS policy; in
#: phase 3 every table except the project uses the same mine-or-unowned read.
SHARED_WHEN_NULL_PREFIXES: Final[tuple[str, ...]] = ("oe_fx_",)

#: Tables read strictly (``tenant_id = :me``): a project always has an owner.
STRICT_TABLES: Final[frozenset[str]] = frozenset({PROJECT_TABLE})


# ── Classification ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ScopedTable:
    name: str
    rule: str  # project | owner | root | rekey
    owner_column: str | None  # backfill source for owner-keyed tables


def import_all_models() -> None:
    """Import every ``app.modules.*.models`` (and the core tables) so the
    metadata is complete before classification. Mirrors tests/pg/conftest."""
    import app.core.audit  # noqa: F401
    import app.core.audit_log  # noqa: F401
    import app.core.data_repairs  # noqa: F401
    import app.core.pg_optimizations  # noqa: F401
    import app.core.translation.cache  # noqa: F401
    import app.modules as _modules_pkg

    for mod in pkgutil.iter_modules(_modules_pkg.__path__):
        if not mod.ispkg:
            continue
        name = f"app.modules.{mod.name}.models"
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise


def _direct_scope(table: Table) -> str | None:
    cols = {c.name for c in table.columns}
    fks = {fk.column.table.name for fk in table.foreign_keys} - {table.name}
    if table.name == PROJECT_TABLE:
        return "PROJECT"
    if TENANT_COLUMN in cols:
        return "tenant"
    if "project_id" in cols or PROJECT_TABLE in fks:
        return "project"
    if "boq_id" in cols or BOQ_TABLE in fks:
        return "boq"
    if ACCOUNT_TABLE in fks:
        return "account"
    if cols & set(OWNER_COLUMNS) or USERS_TABLE in fks:
        return "owner"
    return None


def _parents(table: Table, tables: dict[str, Table]) -> set[str]:
    return {fk.column.table.name for fk in table.foreign_keys if fk.column.table.name != table.name and fk.column.table.name in tables}


def _close_over_parents(covered: set[str], tables: dict[str, Table]) -> set[str]:
    """Fixpoint: a table with a FK parent that is covered is covered too."""
    changed = True
    while changed:
        changed = False
        for name, t in tables.items():
            if name not in covered and _parents(t, tables) & covered:
                covered.add(name)
                changed = True
    return covered


def _owner_column(table: Table) -> str | None:
    cols = {c.name for c in table.columns}
    for name in OWNER_COLUMNS:
        if name in cols:
            return name
    for fk in table.foreign_keys:
        if fk.column.table.name == USERS_TABLE:
            return fk.parent.name
    return None


def tenant_scoped_tables(metadata: MetaData) -> list[ScopedTable]:
    """The tables that carry (or will carry) ``tenant_id``, with their backfill rule.

    Pure over the metadata; deterministic order (by table name). Call it on
    metadata that has NOT yet been augmented by :func:`ensure_tenant_columns`
    when the distinction between "already had tenant_id" and "will get one"
    matters (the migration); after augmentation every listed table has it.
    """
    tables = {t.name: t for t in metadata.sorted_tables}
    direct = {name: _direct_scope(t) for name, t in tables.items()}
    # Pass 1: everything that is directly scoped, plus every descendant of it
    # through FK chains (the project tree, children of owner-keyed tables).
    covered = _close_over_parents({n for n, s in direct.items() if s is not None}, tables)
    # Pass 2: what is still uncovered and sits in a company-wide module is a
    # root that gets its own column; ITS descendants are then covered by it,
    # so a fuel log under an equipment row inherits, it does not get a column.
    uncovered = {
        n for n in tables if n not in covered and n not in PLATFORM_TABLES and n.startswith(COMPANY_WIDE_PREFIXES)
    }
    roots: set[str] = set()
    while uncovered:
        # The tops of the uncovered forest: no uncovered parent. Each layer
        # becomes a root, its descendants become covered, repeat for chains.
        layer = {n for n in uncovered if not (_parents(tables[n], tables) & uncovered)} or set(uncovered)
        roots |= layer
        covered = _close_over_parents(covered | layer, tables)
        uncovered = {n for n in uncovered if n not in covered}

    out: list[ScopedTable] = []
    for name in sorted(tables):
        t = tables[name]
        if name in PLATFORM_TABLES:
            continue
        scope = direct[name]
        if scope == "PROJECT":
            out.append(ScopedTable(name, "project", "owner_id"))
        elif scope == "tenant":
            # Already carries the column: a phase-3 dynamic column (augmented
            # earlier in this process) or a pre-existing user-keyed one.
            dynamic = getattr(t.c[TENANT_COLUMN], "_oe_dynamic", False)
            if dynamic:
                owner = _owner_column(t)
                out.append(ScopedTable(name, "owner" if owner else "root", owner))
            else:
                out.append(ScopedTable(name, "rekey", None))
        elif scope == "owner":
            out.append(ScopedTable(name, "owner", _owner_column(t)))
        elif name in roots:
            out.append(ScopedTable(name, "root", None))
    return out


# ── Dynamic columns ───────────────────────────────────────────────────────────

_augmented: set[int] = set()


def ensure_tenant_columns(base: Any) -> int:
    """Append ``tenant_id`` to every scoped table lacking it and map it. Idempotent.

    Returns how many tables were augmented in this call. Runs after all models
    are imported (it imports them itself), before ``create_all`` / the schema
    heal, so a fresh install gets the columns from the metadata and an
    upgraded one from alembic ``v70`` - the same set either way.
    """
    from app.database import GUID

    # Only a declarative base has mappers to extend. The schema heal is duck-typed
    # (anything with ``.metadata``), and its tests drive it with a bare metadata
    # holder; augmenting that would invent columns the test never declared.
    if getattr(base, "registry", None) is None:
        return 0
    if id(base.metadata) in _augmented:
        return 0
    import_all_models()
    metadata: MetaData = base.metadata
    added = 0
    registry = base.registry
    mappers_by_table: dict[str, list[Any]] = {}
    for mapper in registry.mappers:
        if mapper.local_table is not None:
            mappers_by_table.setdefault(mapper.local_table.name, []).append(mapper)
    for scoped in tenant_scoped_tables(metadata):
        table = metadata.tables[scoped.name]
        if TENANT_COLUMN in table.c:
            continue
        col = Column(
            TENANT_COLUMN,
            GUID(),
            ForeignKey(f"{ACCOUNT_TABLE}.id", name=f"fk_{scoped.name}_tenant_account"),
            nullable=True,
            index=True,
        )
        col._oe_dynamic = True  # type: ignore[attr-defined]
        table.append_column(col)
        for mapper in mappers_by_table.get(scoped.name, []):
            if TENANT_COLUMN not in mapper.attrs:
                mapper.add_property(TENANT_COLUMN, col)
        added += 1
    _augmented.add(id(metadata))
    if added:
        logger.info("account scope: tenant_id mapped onto %d tables", added)
    return added


# ── Request scope ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RequestScope:
    account_id: uuid.UUID | None
    is_platform_admin: bool


_UNSET: Final = object()
_request_scope: ContextVar[Any] = ContextVar("account_request_scope", default=_UNSET)


def _coerce_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def scope_from_payload(payload: dict[str, Any] | None) -> RequestScope:
    """Build the request scope from a DB-hydrated payload (anonymous -> no account)."""
    if not payload:
        return RequestScope(None, False)
    return RequestScope(_coerce_uuid(payload.get("tenant_id")), bool(payload.get("is_platform_admin")))


def bind_request_scope(scope: RequestScope) -> Token[Any]:
    return _request_scope.set(scope)


def reset_request_scope(token: Token[Any]) -> None:
    try:
        _request_scope.reset(token)
    except (ValueError, LookupError):
        pass


def current_scope() -> RequestScope | None:
    """The bound scope, or ``None`` outside a request (background / system work)."""
    value = _request_scope.get()
    return None if value is _UNSET else value


def current_account_id() -> uuid.UUID | None:
    scope = current_scope()
    return scope.account_id if scope else None


def scope_owner(fallback: Any) -> str | None:
    """The owner key a module stamps on, and filters, its rows by (audit F14).

    Under a request this is the caller's ACCOUNT - the value the flush stamp
    writes and the read filter compares - as a string, because the legacy
    owner columns (``Contact.tenant_id`` and friends) are ``String(36)``.
    Outside a request (a service called directly from a unit test,
    background work) no account is bound and no guard is active either, so
    the caller's own id comes back unchanged: the pre-phase-3 rule, kept
    only where phase 3 does not apply. Modules that used to write
    ``tenant_id = user_id`` call this instead of choosing a key themselves.
    """
    account = current_account_id()
    if account is not None:
        return str(account)
    return str(fallback) if fallback is not None else None


def is_platform_admin_request() -> bool:
    scope = current_scope()
    return bool(scope and scope.is_platform_admin)


def filtering_active() -> bool:
    """True when ORM reads must be narrowed: a request is bound and it is not a platform admin."""
    scope = current_scope()
    return scope is not None and not scope.is_platform_admin


# ── Predicates ────────────────────────────────────────────────────────────────


def tenant_predicate(cls: Any, scope: RequestScope) -> Any:
    """The read predicate for one mapped class under ``scope``.

    No ``tenant_id`` attribute -> ``true()`` (unfiltered). Strict tables
    (project) -> equality, which for an anonymous scope means no rows.
    Everything else -> mine or unowned.
    """
    col = getattr(cls, TENANT_COLUMN, None)
    if col is None:
        return true()
    table_name = getattr(getattr(cls, "__table__", None), "name", "")
    if scope.account_id is None:
        return false() if table_name in STRICT_TABLES else col.is_(None)
    if table_name in STRICT_TABLES:
        return col == scope.account_id
    return or_(col == scope.account_id, col.is_(None))


def _caller_account_value() -> str | None:
    """The bound account as the filter's parameter value, read when a statement RUNS."""
    account = current_account_id()
    return str(account) if account is not None else None


def scoped_read_criteria(cls: Any) -> Any:
    """The read criteria the listener attaches for one mapped class.

    One expression per class for EVERY caller; the account is a bound
    parameter whose value is fetched from the request scope at execution time.
    For a request with no account the parameter is NULL, and ``tenant_id =
    NULL`` matches nothing: a strict table yields no rows and any other table
    yields its unowned rows - the same answers :func:`tenant_predicate` gives.

    Why not ``lambda cls: tenant_predicate(cls, scope)`` (the form until
    2026-11-27): SQLAlchemy caches a loader-criteria lambda and afterwards only
    re-reads the closure values it could track. Values produced inside a
    called function are not tracked, so closure tracking had been switched
    off - and the account of whoever ran the first filtered statement after
    start-up stayed baked into that statement. Measured with the real
    listener: first caller A, then caller B and an anonymous caller both ran
    ``tenant_id = <A>``. This function closes over nothing, so there is
    nothing to cache wrongly.
    """
    col = getattr(cls, TENANT_COLUMN, None)
    if col is None:
        return true()
    mine = col == bindparam("oe_scope_account", callable_=_caller_account_value, type_=col.type, unique=True)
    table_name = getattr(getattr(cls, "__table__", None), "name", "")
    if table_name in STRICT_TABLES:
        return mine
    return or_(mine, col.is_(None))


# ── Listeners ─────────────────────────────────────────────────────────────────

_installed: set[int] = set()


def _stamp_and_refuse(session: Session) -> None:
    scope = current_scope()
    if scope is None:
        return  # background / system work: leave rows as written
    for obj in list(session.new):
        if not hasattr(obj, TENANT_COLUMN):
            continue
        current = getattr(obj, TENANT_COLUMN)
        if current is None:
            if scope.account_id is not None:
                setattr(obj, TENANT_COLUMN, scope.account_id)
            continue
        if scope.is_platform_admin:
            continue
        if _coerce_uuid(current) != scope.account_id:
            raise PermissionError(
                f"refusing to write {type(obj).__name__} for another account "
                f"({current} != {scope.account_id})"
            )
    for obj in list(session.dirty):
        if not hasattr(obj, TENANT_COLUMN) or scope.is_platform_admin:
            continue
        current = _coerce_uuid(getattr(obj, TENANT_COLUMN))
        if current is not None and current != scope.account_id:
            raise PermissionError(
                f"refusing to update {type(obj).__name__} owned by another account "
                f"({current} != {scope.account_id})"
            )


def install_scope_listeners(session_class: type[Session], base: Any) -> None:
    """Register the read filter and the write stamp once per Session class."""
    key = id(session_class)
    if key in _installed:
        return
    _installed.add(key)

    @event.listens_for(session_class, "do_orm_execute")
    def _filter(state: ORMExecuteState) -> None:
        if not state.is_select or state.is_column_load or state.is_relationship_load:
            # Relationship / column loads inherit the parent's criteria.
            return
        scope = current_scope()
        if scope is None or scope.is_platform_admin:
            return
        # The criteria carry no per-request value: the account is a parameter
        # read when the statement runs (see scoped_read_criteria for what went
        # wrong before). The lambda is only a doorway: SQLAlchemy instruments
        # the names the outermost callable reads, so the work happens one call
        # down, in a plain function. It closes over nothing, so there is no
        # closure for tracking to follow.
        state.statement = state.statement.options(
            with_loader_criteria(
                base,
                lambda cls: scoped_read_criteria(cls),
                include_aliases=True,
                track_closure_variables=False,
            )
        )

    @event.listens_for(session_class, "before_flush")
    def _stamp(session: Session, flush_context, instances) -> None:  # noqa: ANN001, ARG001
        _stamp_and_refuse(session)


def voter_allowed_for(allowed_catalogs: frozenset[str] | None) -> Callable[[Any], bool] | None:
    """A v2 voter filter: rows with no catalog (shared market) always vote;
    rows from a catalog vote only when that catalog is in ``allowed_catalogs``.
    ``None`` (platform admin / no request) -> no filter."""
    if allowed_catalogs is None:
        return None

    def _ok(row: Any) -> bool:
        cat = (getattr(row, "meta", None) or {}).get("catalog_id")
        return not cat or str(cat) in allowed_catalogs

    return _ok
