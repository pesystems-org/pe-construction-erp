"""Security and corpus write-fence regression tests (Batch 7: F1, F2, F3, F4, F6)."""

from __future__ import annotations

import io
import stat
import uuid
import zipfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.plugin_manager import ModulePluginManager
from app.modules.accounts.scope import RequestScope, bind_request_scope, reset_request_scope


def _has_dep(route: Any, key: str) -> bool:
    for dep in route.dependencies:
        fn = dep.dependency
        if getattr(fn, "permission_key", None) == key or getattr(fn, "permission", None) == key:
            return True
        if key in getattr(fn, "__qualname__", "") or key in getattr(fn, "__name__", ""):
            return True
        for cell in getattr(fn, "__closure__", None) or ():
            if cell.cell_contents == key:
                return True
    return False


def _has_platform_admin_dep(route: Any) -> bool:
    from app.dependencies import RequirePlatformAdmin

    for dep in route.dependencies:
        fn = dep.dependency
        if isinstance(fn, RequirePlatformAdmin):
            return True
    return False


# ── F1: match_elements no_match RBAC + corpus write-fence + chosen_candidate_id cleared


def test_f1_no_match_route_requires_boq_update_permission() -> None:
    from app.modules.match_elements import router as me_router

    route = next(
        r
        for r in me_router.router.routes
        if getattr(r, "path", "").endswith("/sessions/{session_id}/no-match")
    )
    assert _has_dep(route, "boq.update"), "no_match route must require boq.update permission"


@pytest.mark.asyncio
async def test_f1_custom_no_match_clears_candidate_and_never_writes_corpus() -> None:
    from app.modules.match_elements.schemas import NoMatchRequest
    from app.modules.match_elements.service import MatchElementsService

    svc = MatchElementsService.__new__(MatchElementsService)
    row = SimpleNamespace(
        group_key="wall_1",
        chosen_unit="m2",
        chosen_candidate_id=uuid.uuid4(),
        chosen_method="vector",
        confidence="0.8000",
        confirmed_at=None,
        status="pending",
        metadata_={},
        notes="",
    )
    spec = NoMatchRequest(
        group_key="wall_1",
        action="custom",
        custom_description="My custom wall",
        custom_unit="m2",
        custom_rate=Decimal("42.50"),
        save_to_my_catalogue=True,
    )
    await svc._apply_custom_position(None, uuid.uuid4(), row, spec)  # type: ignore[arg-type]
    assert row.chosen_candidate_id is None
    assert row.metadata_["custom_saved_to_catalogue"] is False
    assert row.metadata_["custom_position"]["rate"] == "42.50"

    assert not hasattr(svc, "_save_custom_cost_item")


# ── F2: webverify._run_fetch SSRF, CGNAT, DNS-pinning & redirect guard ─────


@pytest.mark.asyncio
async def test_f2_webverify_blocks_ssrf_cgnat_userinfo_and_pins_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.url_safety as url_safety
    from app.modules.cost_match import webverify

    # CGNAT 100.64.0.1 and IPv4-mapped loopback must be blocked directly by url_safety.
    for blocked_ip in ("http://100.64.0.1/", "http://[::ffff:127.0.0.1]/", "http://[::ffff:169.254.169.254]/"):
        with pytest.raises(url_safety.UnsafeUrlError):
            url_safety.validate_external_url(blocked_ip)

    calls: list[tuple[str, dict[str, str], Any]] = []

    class _FakeClient:
        async def get(self, url: str, headers: dict[str, str] | None = None, extensions: Any = None, **_kwargs: Any) -> httpx.Response:
            calls.append((url, dict(headers or {}), extensions))
            if url.startswith("https://93.184.216.34/start"):
                return httpx.Response(302, headers={"location": "http://169.254.169.254/metadata/instance"})
            raise AssertionError(f"must never fetch unsafe URL: {url}")

    async def _fake_resolve_pin(u: str) -> tuple[str, str, str | None]:
        if "\\" in u or "@" in u.split("/", 3)[2]:
            raise url_safety.UnsafeUrlError("forbidden")
        url_safety.validate_external_url(u)
        return "https://93.184.216.34/start", "public.example", "public.example"

    monkeypatch.setattr(url_safety, "resolve_and_validate_external_url_with_ip", _fake_resolve_pin)

    client = _FakeClient()
    for bad in (
        "file:///etc/passwd",
        "http://127.0.0.1:7100/api/health",
        "http://169.254.169.254/metadata/instance",
        "http://10.0.0.1/admin",
        "http://100.64.0.1/",
        "http://localhost:9000/",
        "http://a\\@127.0.0.1/",
        "http://user:pass@public.example/",
    ):
        with pytest.raises(webverify.WebVerifyError):
            await webverify._run_fetch(bad, client)  # type: ignore[arg-type]
    assert calls == []

    # Initial public fetch is DNS-pinned to validated IP with Host + sni_hostname + Connection: close; redirect to IMDS blocked.
    with pytest.raises(webverify.WebVerifyError):
        await webverify._run_fetch("https://public.example/start", client)  # type: ignore[arg-type]
    assert len(calls) == 1
    assert calls[0][0] == "https://93.184.216.34/start"
    assert calls[0][1]["Host"] == "public.example"
    assert calls[0][1]["Connection"] == "close"
    assert calls[0][2] == {"sni_hostname": "public.example"}


@pytest.mark.asyncio
async def test_f2_url_safety_ipv6_idn_and_invalid_port(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import socket

    import app.core.url_safety as url_safety

    # IPv6 literal Host header must be bracketed and sni_host must be None.
    pinned, host_hdr, sni = await url_safety.resolve_and_validate_external_url_with_ip(
        "http://[2606:4700:4700::1111]:8080/test"
    )
    assert pinned == "http://[2606:4700:4700::1111]:8080/test"
    assert host_hdr == "[2606:4700:4700::1111]:8080"
    assert sni is None

    # Out-of-range port raises UnsafeUrlError (not raw ValueError).
    with pytest.raises(url_safety.UnsafeUrlError):
        await url_safety.resolve_and_validate_external_url_with_ip("http://93.184.216.34:99999/test")

    # IDN Cyrillic (.бг) hostname is punycode-encoded for both Host and SNI.
    seen_hosts: list[str] = []

    async def _fake_getaddrinfo(self: Any, host: str, port: Any, **kwargs: Any) -> list[Any]:
        seen_hosts.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop.__class__, "getaddrinfo", _fake_getaddrinfo)
    pinned_idn, host_idn, sni_idn = await url_safety.resolve_and_validate_external_url_with_ip(
        "https://строител.бг/prices"
    )
    expected_ascii = "строител.бг".encode("idna").decode("ascii")
    assert seen_hosts == [expected_ascii]
    assert pinned_idn == "https://93.184.216.34/prices"
    assert host_idn == expected_ascii
    assert sni_idn == expected_ascii
    # Ensure httpx.Headers accepts the punycode Host without UnicodeEncodeError.
    assert httpx.Headers({"Host": host_idn, "Connection": "close"})["host"] == expected_ascii


# ── F3: BOQ router has no shared precedent write & all 8 norm routes require platform admin


def test_f3_boq_router_shared_writes_closed() -> None:
    from app.modules.boq import router as boq_router

    boq_router_src = (
        Path(__file__).resolve().parents[2] / "app" / "modules" / "boq" / "router.py"
    ).read_text(encoding="utf-8")
    assert "UPDATE oe_norm_precedent" not in boq_router_src
    assert "_can_write_res_map" in boq_router_src

    norm_admin_paths = {
        "/norm-resources/{kod}/{group_id}",
        "/norms/",
        "/norms/{jifwr}",
        "/norm-catalog/tasks/",
        "/norm-catalog/tasks/{jifwr}/",
        "/norm-catalog/books/{book_id}/adjust/",
        "/positions/{position_id}/norm-draft/confirm",
    }
    matched = 0
    for route in boq_router.router.routes:
        path = getattr(route, "path", "")
        if path in norm_admin_paths and _has_dep(route, "norms.admin"):
            assert _has_platform_admin_dep(route), f"Route {route.methods} {path} must require RequirePlatformAdmin"
            matched += 1
    assert matched == 8, f"Expected 8 norms.admin routes requiring platform admin, found {matched}"


# ── F4: cost_match corpus writers strictly gated to platform admin ──────────


def test_f4_promote_operator_price_route_requires_platform_admin() -> None:
    from app.modules.cost_match import router as cm_router

    route = next(
        r
        for r in cm_router.router.routes
        if getattr(r, "path", "").endswith("/results/{result_id}/promote-operator-price")
    )
    assert _has_platform_admin_dep(route), "promote-operator-price must require RequirePlatformAdmin"


@pytest.mark.asyncio
async def test_f4_cost_match_mint_learn_promote_and_bulk_refuse_non_platform_admin() -> None:
    from app.modules.cost_match.service import CostMatchService, DecisionPayloadError

    svc = CostMatchService.__new__(CostMatchService)
    svc.session = AsyncMock()

    for scope in (None, RequestScope(uuid.uuid4(), False), RequestScope(uuid.uuid4(), 1)):  # type: ignore[arg-type]
        tok = bind_request_scope(scope) if scope is not None else None
        try:
            with pytest.raises(DecisionPayloadError):
                await svc.promote_operator_price(SimpleNamespace(), SimpleNamespace(id=uuid.uuid4()), decided_by=None)
            with pytest.raises(DecisionPayloadError):
                await svc._mint_operator_price_claim(
                    code="OPR-TEST-1",
                    description="Concrete slab",
                    unit="m3",
                    rate=Decimal("100"),
                    currency="EUR",
                    region="BG",
                    metadata={},
                )
            res = await svc._learn_ruling_price(
                SimpleNamespace(region="BG"),
                SimpleNamespace(id=uuid.uuid4(), run_id=uuid.uuid4(), source_description="Concrete", source_unit="m3", factors={}),
                SimpleNamespace(id=uuid.uuid4(), decided_rate=Decimal("100"), decided_unit="m3", decided_currency="EUR", decision="confirm", decided_by=None),
            )
            assert res is None
            await svc._learn_ratified_prices(
                SimpleNamespace(id=uuid.uuid4()),
                project=SimpleNamespace(id=uuid.uuid4(), region="BG"),
                runs={},
                newest_result_by_pos={},
                wanted={},
                learned={},
            )
            svc.session.execute.assert_not_awaited()
        finally:
            if tok is not None:
                reset_request_scope(tok)


# ── F6: plugin_manager zip-slip, top_dir confinement, symlink, uninstall & SSRF


@pytest.mark.asyncio
async def test_f6_plugin_manager_blocks_escapes_cross_mod_and_cleans_backup(tmp_path: Path) -> None:
    mods = tmp_path / "modules"
    mods.mkdir()
    other = mods / "auth"
    other.mkdir()
    (other / "router.py").write_text("# intact", encoding="utf-8")

    mgr = ModulePluginManager(mods)
    try:
        # 1. Cross-module overwrite via second top-level dir
        buf_cross = io.BytesIO()
        with zipfile.ZipFile(buf_cross, "w") as zf:
            zf.writestr("demo_mod/manifest.py", "name='demo'")
            zf.writestr("auth/router.py", "# pwned")
        buf_cross.seek(0)
        with zipfile.ZipFile(buf_cross, "r") as zf:
            with pytest.raises(ValueError, match="outside module directory"):
                await mgr._install_from_zipfile(zf)
        assert (other / "router.py").read_text(encoding="utf-8") == "# intact"

        # 2. Root-level manifest.py refused
        buf_root = io.BytesIO()
        with zipfile.ZipFile(buf_root, "w") as zf:
            zf.writestr("manifest.py", "name='root'")
        buf_root.seek(0)
        with zipfile.ZipFile(buf_root, "r") as zf:
            with pytest.raises(ValueError, match="No manifest.py"):
                await mgr._install_from_zipfile(zf)

        # 3. Classic zip-slip, symlink, backslash traversal, and Windows alias
        for bad_entry in ("../escape.txt", r"demo_mod\..\..\escape2.txt", "demo_mod/NUL.txt", "demo_mod/bad."):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("demo_mod/manifest.py", "name='demo'")
                zf.writestr(bad_entry, "pwned")
            buf.seek(0)
            with zipfile.ZipFile(buf, "r") as zf:
                with pytest.raises(ValueError):
                    await mgr._install_from_zipfile(zf)
        assert not (tmp_path / "escape.txt").exists()

        buf_sym = io.BytesIO()
        with zipfile.ZipFile(buf_sym, "w") as zf:
            zf.writestr("demo_mod/manifest.py", "name='demo'")
            zi = zipfile.ZipInfo("demo_mod/link")
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        buf_sym.seek(0)
        with zipfile.ZipFile(buf_sym, "r") as zf:
            with pytest.raises(ValueError, match="Symlink"):
                await mgr._install_from_zipfile(zf)

        # 4. Uninstall rejects traversal names
        with pytest.raises(ValueError):
            await mgr.uninstall("../auth")

        # 5. SSRF in install_from_url
        from app.core.url_safety import UnsafeUrlError

        with pytest.raises(UnsafeUrlError):
            await mgr.install_from_url("http://127.0.0.1:7100/api/health")

        # 6. Successful upgrade cleans up hidden backup dir
        good_src = (
            "from app.core.module_loader import ModuleManifest\n"
            "manifest = ModuleManifest(name='oe_demo', display_name='Demo', version='1.0.0', description='d', author='a', category='core')\n"
        )
        buf_ok = io.BytesIO()
        with zipfile.ZipFile(buf_ok, "w") as zf:
            zf.writestr("demo_mod/manifest.py", good_src)
        buf_ok.seek(0)
        with zipfile.ZipFile(buf_ok, "r") as zf:
            await mgr._install_from_zipfile(zf)
        buf_ok.seek(0)
        with zipfile.ZipFile(buf_ok, "r") as zf:
            await mgr._install_from_zipfile(zf)
        assert (mods / "demo_mod" / "manifest.py").exists()
        assert not (mods / ".demo_mod.bak").exists()
        assert not (mods / "demo_mod.bak").exists()
    finally:
        await mgr.close()
