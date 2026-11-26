# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Per-account settings: brand, letterhead, document appearance (audit phase 4).

The three workspace settings that used to be one JSON file each under the data
dir are now an **overlay**: a request that runs under an account reads that
account's stored value first and falls back to the platform file; a request
with no account (the anonymous login page, background work) reads the file as
before. The readers in ``app.core.app_branding`` / ``company_profile`` /
``pdf_appearance`` call :func:`account_setting` and keep their own sanitisers,
so a stored account value can never be less valid than a file.

Storage is ``Account.settings`` (JSON, phase 2) under the keys in
:data:`SETTING_KEYS`. The readers are synchronous and run inside PDF/XLSX
exports, so they cannot query; a per-process cache keyed by account id serves
them, primed once per account per :data:`CACHE_TTL_SECONDS` by the auth door
(:func:`prime_account_settings`) and invalidated by every write in this process
(:func:`write_account_setting`). Another worker process sees a write after at
most one TTL.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Final

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.modules.accounts.models import Account
from app.modules.accounts.scope import current_account_id, is_platform_admin_request

logger = logging.getLogger(__name__)

SETTING_BRANDING: Final[str] = "branding"
SETTING_COMPANY_PROFILE: Final[str] = "company_profile"
SETTING_PDF_APPEARANCE: Final[str] = "pdf_appearance"
SETTING_KEYS: Final[frozenset[str]] = frozenset({SETTING_BRANDING, SETTING_COMPANY_PROFILE, SETTING_PDF_APPEARANCE})

#: How long a primed account settings dict is trusted in this process.
CACHE_TTL_SECONDS: Final[float] = 30.0

#: ``?scope=platform`` on a settings write: edit the install default (the file)
#: instead of the caller's account. Platform admins only.
PLATFORM_SCOPE: Final[str] = "platform"

_cache: dict[uuid.UUID, tuple[float, dict[str, Any]]] = {}


def _now() -> float:
    return time.monotonic()


def cached_settings(account_id: uuid.UUID | None) -> dict[str, Any] | None:
    """The primed settings for ``account_id`` if fresh, else ``None``."""
    if account_id is None:
        return None
    hit = _cache.get(account_id)
    if hit is None or hit[0] < _now():
        return None
    return hit[1]


def account_setting(key: str) -> Any | None:
    """Sync accessor for the readers: the current account's value for ``key``.

    ``None`` when no account is bound, the cache is cold, or the account never
    set that key - every one of which means "use the platform file".
    """
    settings = cached_settings(current_account_id())
    if not settings:
        return None
    value = settings.get(key)
    return value if value not in (None, {}, "") else None


def forget(account_id: uuid.UUID | None = None) -> None:
    """Drop one account's cached settings, or all of them."""
    if account_id is None:
        _cache.clear()
    else:
        _cache.pop(account_id, None)


async def prime_account_settings(session: AsyncSession, account_id: uuid.UUID | None, *, force: bool = False) -> None:
    """Load ``Account.settings`` into the cache when cold or expired. Never raises."""
    if account_id is None:
        return
    if not force and cached_settings(account_id) is not None:
        return
    try:
        row = (await session.execute(select(Account.settings).where(Account.id == account_id))).scalar_one_or_none()
    except Exception:  # noqa: BLE001 - a settings read must never fail a request
        logger.exception("account settings prime failed for %s", account_id)
        return
    _cache[account_id] = (_now() + CACHE_TTL_SECONDS, dict(row or {}))


async def write_account_setting(session: AsyncSession, account_id: uuid.UUID, key: str, value: Any | None) -> dict[str, Any]:
    """Set (or, with ``None``, clear) one key of the account's settings; returns the new dict.

    The caller commits (the request session does so at the end of the
    request). The cache is refreshed immediately so a read in the same
    process - the response, a sample PDF right after save - sees the write.
    """
    if key not in SETTING_KEYS:
        raise ValueError(f"unknown account setting {key!r}")
    account = await session.get(Account, account_id)
    if account is None:
        raise LookupError(f"account {account_id} not found")
    settings = dict(account.settings or {})
    if value is None:
        settings.pop(key, None)
    else:
        settings[key] = value
    account.settings = settings
    flag_modified(account, "settings")
    await session.flush()
    _cache[account_id] = (_now() + CACHE_TTL_SECONDS, dict(settings))
    return settings


def resolve_write_target(scope_param: str | None) -> uuid.UUID | None:
    """Where a settings write goes: the caller's account id, or ``None`` = the platform file.

    ``?scope=platform`` asks for the install default and is a platform
    admin's privilege; anyone else gets 403 rather than a silent fall-through
    to the file that every account inherits from.
    """
    if scope_param == PLATFORM_SCOPE:
        if not is_platform_admin_request():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only a platform admin may change the platform default; omit scope to change your account's.",
            )
        return None
    return current_account_id()
