"""Phase 4 (audit 2026-11-26): account settings overlay on the three workspace readers.

No database: the cache is primed by hand, the request scope is bound by hand.
Precedence is account value -> platform file -> defaults; the cache expires;
``scope=platform`` is a platform admin's privilege.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from app.core import app_branding, company_profile, pdf_appearance
from app.modules.accounts import scope as scope_mod
from app.modules.accounts import settings as st


@pytest.fixture(autouse=True)
def _clean_cache():
    st.forget()
    yield
    st.forget()


def _bind(account_id: uuid.UUID | None, platform: bool = False):
    return scope_mod.bind_request_scope(scope_mod.RequestScope(account_id, platform))


def _prime(account_id: uuid.UUID, settings: dict, ttl: float = 30.0):
    st._cache[account_id] = (st._now() + ttl, settings)


def test_no_scope_reads_the_file_defaults(tmp_path):
    assert st.account_setting("branding") is None
    assert app_branding.read_branding(tmp_path) == app_branding.DEFAULT_BRANDING
    assert company_profile.read_company_profile(tmp_path) == company_profile.DEFAULT_COMPANY_PROFILE
    assert pdf_appearance.read_appearance(tmp_path) == pdf_appearance.DEFAULT_APPEARANCE


def test_account_value_wins_and_is_sanitised(tmp_path):
    acc = uuid.uuid4()
    _prime(
        acc,
        {
            "branding": {"mode": "text", "company_name": "  Фирма А  ", "logo_data_url": None},
            "company_profile": {"legal_name": "Фирма А ЕООД", "phone": "+359 2 000"},
            "pdf_appearance": {"accent_color": "#123456", "overrides": {"rfi": {"footer_text": "RFI A"}}},
        },
    )
    tok = _bind(acc)
    try:
        b = app_branding.read_branding(tmp_path)
        assert b["company_name"] == "Фирма А" and b["mode"] == "text"
        p = company_profile.read_company_profile(tmp_path)
        assert p["legal_name"] == "Фирма А ЕООД" and p["email"] == ""
        a = pdf_appearance.read_appearance(tmp_path)
        assert a["accent_color"] == "#123456"
        assert a["page_size"] == pdf_appearance.DEFAULT_APPEARANCE["page_size"]  # inherited
        if "rfi" in pdf_appearance.DOCUMENT_TYPES and "footer_text" in pdf_appearance.DOCUMENT_TYPES["rfi"].fields:
            assert pdf_appearance.resolve_appearance("rfi", tmp_path)["footer_text"] == "RFI A"
    finally:
        scope_mod.reset_request_scope(tok)
    # Out of the request: the file again.
    assert app_branding.read_branding(tmp_path) == app_branding.DEFAULT_BRANDING


def test_another_account_does_not_see_it(tmp_path):
    a, b = uuid.uuid4(), uuid.uuid4()
    _prime(a, {"branding": {"mode": "text", "company_name": "A"}})
    _prime(b, {})
    tok = _bind(b)
    try:
        assert app_branding.read_branding(tmp_path)["company_name"] == ""
    finally:
        scope_mod.reset_request_scope(tok)


def test_cache_expires_and_forget_drops_it():
    acc = uuid.uuid4()
    _prime(acc, {"branding": {"mode": "text", "company_name": "A"}}, ttl=-1.0)
    tok = _bind(acc)
    try:
        assert st.account_setting("branding") is None  # expired
        _prime(acc, {"branding": {"mode": "text", "company_name": "A"}})
        assert st.account_setting("branding")["company_name"] == "A"
        st.forget(acc)
        assert st.account_setting("branding") is None
    finally:
        scope_mod.reset_request_scope(tok)


def test_platform_scope_needs_a_platform_admin():
    acc = uuid.uuid4()
    tok = _bind(acc, platform=False)
    try:
        assert st.resolve_write_target(None) == acc
        with pytest.raises(HTTPException) as exc:
            st.resolve_write_target("platform")
        assert exc.value.status_code == 403
    finally:
        scope_mod.reset_request_scope(tok)
    tok = _bind(acc, platform=True)
    try:
        assert st.resolve_write_target("platform") is None
        assert st.resolve_write_target(None) == acc
    finally:
        scope_mod.reset_request_scope(tok)


def test_appearance_record_roundtrip():
    ws = dict(pdf_appearance.DEFAULT_APPEARANCE, accent_color="#abcdef")
    rec = pdf_appearance.make_record(ws, {})
    assert "overrides" not in rec and rec["accent_color"] == "#abcdef"
    back_ws, back_ov = pdf_appearance.split_record(rec)
    assert back_ws["accent_color"] == "#abcdef" and back_ov == {}
    assert pdf_appearance.make_record(dict(pdf_appearance.DEFAULT_APPEARANCE), {}) == {}
