"""The account read filter must bind the CALLER's account, whatever came first (2026-11-27).

``accounts.scope`` narrows every ORM SELECT with one cached lambda per mapped
class. The lambda closed over the request scope and compared the tenant column
to ``scope.account_id``. SQLAlchemy analyses such a lambda once per class and
afterwards only re-extracts the closure values it managed to track - and a
value that is ``None`` on that first run is not tracked. So when the first
query on a table after start-up came from a request with no account (an
anonymous request: login, register, a public page), the filter for that table
stayed ``tenant_id = NULL OR tenant_id IS NULL`` for the life of the process:
every account stopped seeing its own rows in it and saw only the unowned ones.

Found on the EAC block graphs (a saved graph read back as 404); the same
applied to any table. These tests drive the real listener on a private
in-memory database, in the order that used to break.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from app.database import GUID
from app.modules.accounts import scope as acc

A = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
B = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000002")


class _Base(DeclarativeBase):
    pass


class _Doc(_Base):
    __tablename__ = "t_scope_doc"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20))
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)


class _Note(_Base):
    __tablename__ = "t_scope_note"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20))
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)


class _Session(Session):
    """A Session class of its own, so the listeners do not land on the app's."""


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    _Base.metadata.create_all(engine)
    acc.install_scope_listeners(_Session, _Base)
    with _Session(engine) as s:  # no scope bound = system work: rows kept as written
        for cls in (_Doc, _Note):
            s.add_all([cls(name="of A", tenant_id=A), cls(name="of B", tenant_id=B), cls(name="unowned")])
        s.commit()
    yield engine
    engine.dispose()


def _names(engine, cls, account: uuid.UUID | None, *, admin: bool = False) -> list[str]:
    token = acc.bind_request_scope(acc.RequestScope(account, admin))
    try:
        with _Session(engine) as s:
            return sorted(row.name for row in s.query(cls).all())
    finally:
        acc.reset_request_scope(token)


def test_an_anonymous_first_query_does_not_blind_the_accounts(db) -> None:
    # The order that broke it: a request with no account touches the table first.
    assert _names(db, _Doc, None) == ["unowned"]
    assert _names(db, _Doc, A) == ["of A", "unowned"]
    assert _names(db, _Doc, B) == ["of B", "unowned"]
    # ... and an anonymous request afterwards still sees no account's rows.
    assert _names(db, _Doc, None) == ["unowned"]


def test_an_account_first_query_does_not_leak_into_the_next_caller(db) -> None:
    assert _names(db, _Note, A) == ["of A", "unowned"]
    assert _names(db, _Note, B) == ["of B", "unowned"]
    assert _names(db, _Note, None) == ["unowned"]
    assert _names(db, _Note, A) == ["of A", "unowned"]


def test_a_platform_admin_and_system_work_are_not_narrowed(db) -> None:
    assert _names(db, _Doc, A, admin=True) == ["of A", "of B", "unowned"]
    with _Session(db) as s:  # nothing bound
        assert len(s.query(_Doc).all()) == 3


def test_an_explicit_owner_condition_still_meets_the_filter(db) -> None:
    # The EAC shape: the module filters by owner itself, the listener adds its own.
    _names(db, _Doc, None)  # the poisoning order first
    token = acc.bind_request_scope(acc.RequestScope(A, False))
    try:
        with _Session(db) as s:
            mine = s.query(_Doc).filter(_Doc.tenant_id == A).all()
            theirs = s.query(_Doc).filter(_Doc.tenant_id == B).all()
    finally:
        acc.reset_request_scope(token)
    assert [d.name for d in mine] == ["of A"]
    assert theirs == []
