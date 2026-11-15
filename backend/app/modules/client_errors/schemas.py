# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Pydantic schemas for the client-error sink endpoint.

The payload mirrors the anonymised entry produced by
``frontend/src/shared/lib/errorLogger.ts`` - emails, UUIDs, API keys,
bearer tokens, long numeric ids, and well-known PII JSON fields are
already scrubbed client-side before the POST is fired.

We enforce hard caps on every string field so a misbehaving client (or
an attacker bypassing the client-side scrub) cannot drive arbitrarily
large lines into the log pipeline.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator


class ClientErrorReport(BaseModel):
    """Incoming anonymised client-error payload.

    The journal fields (``level``/``category``/``session_id``/``locale``/
    ``app_version``/``context``) are all optional with defaults so older
    SPA bundles posting the v4.2 shape stay valid.
    """

    timestamp: str = Field(
        ...,
        max_length=64,
        description="ISO-8601 timestamp the error was captured in the browser.",
    )
    error_id: str = Field(
        ...,
        max_length=64,
        description=(
            "Client-generated short id (e.g. ``err_001``). Stable within a "
            "browser session so log readers can correlate repeat reports."
        ),
    )
    message: str = Field(
        ...,
        max_length=2048,
        description="Anonymised error message.",
    )
    stack_lines: list[str] = Field(
        default_factory=list,
        max_length=128,
        description="Anonymised stack trace, already split into lines.",
    )
    user_agent: str = Field(
        default="",
        max_length=512,
        description="navigator.userAgent of the originating browser.",
    )
    path: str = Field(
        default="",
        max_length=512,
        description="Pathname of the page that produced the error (no query string).",
    )
    level: str = Field(
        default="error",
        max_length=16,
        description="error | warning | info — the severity the client assigned.",
    )
    category: str = Field(
        default="js_error",
        max_length=32,
        description=(
            "js_error | api_error | react_error | network | ui_toast | "
            "validation | user_report — which capture arm produced the entry."
        ),
    )
    session_id: str = Field(
        default="",
        max_length=64,
        description="Per-tab browsing session id that groups occurrences by visit.",
    )
    locale: str = Field(
        default="",
        max_length=16,
        description="navigator.language at capture time.",
    )
    app_version: str = Field(
        default="",
        max_length=64,
        description="Frontend build version (APP_VERSION) that produced the error.",
    )
    context: dict[str, str] = Field(
        default_factory=dict,
        max_length=32,
        description="Anonymised key/value descriptors (endpoint, status, source...).",
    )

    @field_validator("context", mode="before")
    @classmethod
    def _coerce_context(cls, v: Any) -> dict[str, str]:
        """Coerce context values to strings and bound the map.

        A client may legitimately send numbers (``status: 500``) — stringify
        rather than 422 the whole report, and cap the map so the 8 KB body
        budget cannot be spent entirely on descriptor spam.
        """
        if not isinstance(v, dict):
            return {}
        out: dict[str, str] = {}
        for k, val in list(v.items())[:32]:
            key = str(k)[:64]
            out[key] = "" if val is None else str(val)[:512]
        return out


class ClientErrorIssueOut(BaseModel):
    """One persisted journal row as returned to the дневник inbox."""

    id: str
    created_at: str
    client_timestamp: str
    error_id: str
    session_id: str
    level: str
    category: str
    message: str
    stack_lines: list[str]
    path: str
    user_agent: str
    locale: str
    app_version: str
    context: dict[str, str]
    descriptors: list[str]
    fingerprint: str
    is_read: bool


class ClientErrorPage(BaseModel):
    """Paginated journal page — mirrors the notifications ``Page`` shape."""

    items: list[ClientErrorIssueOut]
    total: int
    unread_count: int
