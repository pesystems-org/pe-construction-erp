"""Catalog ops-key gate — security audit 2026-11-26 hygiene phase.

``require_catalog_ops_key`` guards the destructive catalogue writes (region
import / reseed, bulk price adjustment). The audit found it was the one
shared-secret gate in the tree comparing with plain ``!=`` (early-exit,
timing-observable) and that the live key file was 9 bytes long.

These tests pin the mechanism, not the live key:

* the comparison goes through ``hmac.compare_digest`` (constant time);
* a missing header is refused when a key is configured;
* no configured key means no gate (dev/test installs unchanged);
* a short configured key logs exactly one length-only warning per process.
"""

from __future__ import annotations

import logging

import pytest
from fastapi import HTTPException

from app.modules.catalog import router as catalog_router
from app.modules.catalog.router import (
    CATALOG_OPS_KEY_MIN_LENGTH,
    catalog_ops_key_matches,
    require_catalog_ops_key,
)

_GOOD_KEY = "k" * 48  # >= 32, obviously fixture data


@pytest.fixture(autouse=True)
def _reset_short_key_warning():
    catalog_router._SHORT_KEY_WARNED = False
    yield
    catalog_router._SHORT_KEY_WARNED = False


def test_matches_uses_constant_time_compare(monkeypatch):
    seen: list[tuple[bytes, bytes]] = []

    def _spy(a: bytes, b: bytes) -> bool:
        seen.append((a, b))
        return a == b

    monkeypatch.setattr(catalog_router.hmac, "compare_digest", _spy)
    assert catalog_ops_key_matches(_GOOD_KEY, _GOOD_KEY) is True
    assert catalog_ops_key_matches("wrong", _GOOD_KEY) is False
    # Both calls went through compare_digest with the bytes of both sides.
    assert seen == [
        (_GOOD_KEY.encode(), _GOOD_KEY.encode()),
        (b"wrong", _GOOD_KEY.encode()),
    ]


def test_missing_header_is_refused_when_key_configured():
    assert catalog_ops_key_matches(None, _GOOD_KEY) is False


def test_no_configured_key_means_no_gate():
    assert catalog_ops_key_matches(None, "") is True
    assert catalog_ops_key_matches("anything", "") is True


@pytest.mark.asyncio
async def test_dependency_403_on_wrong_or_missing_header(monkeypatch):
    monkeypatch.delenv("OE_CATALOG_OPS_KEY_FILE", raising=False)
    monkeypatch.setenv("OE_CATALOG_OPS_KEY", _GOOD_KEY)
    with pytest.raises(HTTPException) as exc:
        await require_catalog_ops_key(x_catalog_ops_key="nope")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await require_catalog_ops_key(x_catalog_ops_key=None)
    assert exc.value.status_code == 403
    # Correct key passes silently.
    assert await require_catalog_ops_key(x_catalog_ops_key=_GOOD_KEY) is None


@pytest.mark.asyncio
async def test_file_source_wins_over_env(monkeypatch, tmp_path):
    key_file = tmp_path / "ops.key"
    key_file.write_text(_GOOD_KEY + "\n", encoding="utf-8")
    monkeypatch.setenv("OE_CATALOG_OPS_KEY_FILE", str(key_file))
    monkeypatch.setenv("OE_CATALOG_OPS_KEY", "z" * 48)
    assert await require_catalog_ops_key(x_catalog_ops_key=_GOOD_KEY) is None
    with pytest.raises(HTTPException):
        await require_catalog_ops_key(x_catalog_ops_key="z" * 48)


def test_short_key_warns_once_with_length_only(monkeypatch, caplog):
    short = "abc123xyz"  # 9 chars - the live finding
    monkeypatch.delenv("OE_CATALOG_OPS_KEY_FILE", raising=False)
    monkeypatch.setenv("OE_CATALOG_OPS_KEY", short)
    with caplog.at_level(logging.WARNING, logger=catalog_router.logger.name):
        catalog_router._catalog_ops_key()
        catalog_router._catalog_ops_key()
    warnings = [r for r in caplog.records if "Catalog ops key is" in r.getMessage()]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert str(len(short)) in msg
    assert str(CATALOG_OPS_KEY_MIN_LENGTH) in msg
    assert short not in msg  # never the value


def test_long_key_does_not_warn(monkeypatch, caplog):
    monkeypatch.delenv("OE_CATALOG_OPS_KEY_FILE", raising=False)
    monkeypatch.setenv("OE_CATALOG_OPS_KEY", _GOOD_KEY)
    with caplog.at_level(logging.WARNING, logger=catalog_router.logger.name):
        catalog_router._catalog_ops_key()
    assert not [r for r in caplog.records if "Catalog ops key is" in r.getMessage()]
