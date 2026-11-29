"""Errors captured in the browser are read by the platform administrator only (2026-11-29).

Before: every signed-in user could list, mark and delete the captured errors of ALL accounts
(`_user_id: CurrentUserId` was the only gate) and a journal of them sat in every header.
Sending an error stays open and unauthenticated - a broken login page must still be able to say so.
"""
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.modules.accounts import scope
from app.modules.client_errors import router as ce


def test_anyone_but_the_platform_administrator_is_refused(monkeypatch):
    monkeypatch.setattr(scope, "is_platform_admin_request", lambda: False)
    with pytest.raises(HTTPException) as exc:
        ce.platform_admin_only("user-1")
    assert exc.value.status_code == 403


def test_the_platform_administrator_reads_them(monkeypatch):
    monkeypatch.setattr(scope, "is_platform_admin_request", lambda: True)
    assert ce.platform_admin_only("admin-1") == "admin-1"


def test_every_read_and_delete_route_carries_the_guard_and_sending_does_not():
    guarded = {}
    for r in ce.router.routes:
        names = {getattr(d.call, "__name__", "") for d in r.dependant.dependencies}
        for m in r.methods:
            guarded[(m, r.path)] = "platform_admin_only" in names
    assert guarded.pop(("POST", "/")) is False                       # sending a report stays open
    assert guarded and all(guarded.values()), guarded


def test_the_header_shows_no_error_journal_and_no_report_menu():
    header = (Path(__file__).resolve().parents[3] / "frontend" / "src" / "app" / "layout" / "Header.tsx").read_text(encoding="utf-8")
    assert "<IssueJournal" not in header and "<BugReportMenu />" not in header
