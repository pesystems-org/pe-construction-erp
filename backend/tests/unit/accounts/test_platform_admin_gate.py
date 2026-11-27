"""``RequirePlatformAdmin``: install-wide operations need the platform flag.

An account admin (role admin, no flag) is refused; the flag alone decides,
and it comes from the DB-hydrated payload, never from the client.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.dependencies import RequirePlatformAdmin


@pytest.mark.asyncio
async def test_account_admin_is_refused():
    with pytest.raises(HTTPException) as exc:
        await RequirePlatformAdmin()({"sub": "u1", "role": "admin", "is_platform_admin": False})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_missing_flag_is_refused():
    with pytest.raises(HTTPException) as exc:
        await RequirePlatformAdmin()({"sub": "u1", "role": "admin"})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_platform_admin_passes():
    assert await RequirePlatformAdmin()({"sub": "u1", "role": "admin", "is_platform_admin": True}) is None


def test_install_wide_routes_carry_the_gate():
    """The routes that act on the whole installation are wired to the gate."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "app"
    expected = {
        "main.py": 4,
        "core/partner_pack/router.py": 6,
        "core/module_router.py": 2,
        "modules/costs/router.py": 3,
        "modules/bim_hub/router.py": 1,
        "modules/admin/permissions_router.py": 2,
        "modules/jobs/router.py": 1,
        "modules/users/router.py": 2,
    }
    for rel, count in expected.items():
        text = (root / rel).read_text(encoding="utf-8")
        assert text.count("RequirePlatformAdmin()") >= count, rel
