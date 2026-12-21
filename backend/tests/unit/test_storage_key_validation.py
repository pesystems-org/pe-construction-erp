"""Security regression tests for untrusted path fields (Batch 5, Item 20)."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

from app.core.storage import is_cross_project_upload_path, is_safe_storage_key
from app.modules.bim_hub import router as bim_router
from app.modules.bim_hub.schemas import (
    BIMModelCreate,
    BIMModelUpdate,
    CreateModelFromDocumentRequest,
)
from app.modules.cde.schemas import RevisionCreate
from app.modules.cde.service import CDEService


@pytest.mark.parametrize(
    "key",
    [
        "uploads/drawing.pdf",
        "uploads/e2e/drawing.pdf",
        f"bim/{uuid.uuid4()}/{uuid.uuid4()}/geometry.glb",
        "reports/2026/summary.html",
    ],
)
def test_is_safe_storage_key_allows_normal_keys(key: str) -> None:
    assert is_safe_storage_key(key) is True


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/etc/passwd",
        "//server/share/secret.pdf",
        r"\\server\share\secret.pdf",
        r"C:\Windows\win.ini",
        "C:secret.pdf",
        "file:///etc/passwd",
        "../secret.env",
        "uploads/../../.env",
        r"uploads\..\..\.env",
        "uploads/./drawing.pdf",
        "uploads//drawing.pdf",
        "uploads/trailing/",
        "uploads/evil\x00.pdf",
        "uploads\\drawing.pdf",
        ".. /openestimate.db",
        "uploads/.. /secret.pdf",
        "uploads/.../secret.pdf",
        "uploads/foo./bar.pdf",
        "uploads/foo /bar.pdf",
        "uploads/drawing.pdf:$DATA",
        "uploads/drawing.pdf:stream",
        "uploads/CON",
        "uploads/CON .txt",
        "uploads/NUL.txt",
        "uploads/NUL .x",
        "uploads/CONIN$",
        "uploads/CONOUT$",
        "uploads/COM1/a.pdf",
        "uploads/line\nbreak.pdf",
        "   ",
        " uploads/a.pdf",
    ],
)
def test_is_safe_storage_key_rejects_unsafe_keys(key: str) -> None:
    assert is_safe_storage_key(key) is False


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "/etc/passwd",
        "../../.env",
        ".. /openestimate.db",
        "uploads/f.pdf:stream",
        "uploads/NUL",
        r"C:\secret.txt",
        "file:///etc/passwd",
    ],
)
def test_schemas_reject_untrusted_paths(bad_path: str) -> None:
    with pytest.raises(ValidationError):
        BIMModelCreate(project_id=uuid.uuid4(), name="m", canonical_file_path=bad_path)
    with pytest.raises(ValidationError):
        BIMModelUpdate(canonical_file_path=bad_path)
    with pytest.raises(ValidationError):
        RevisionCreate(file_name="a.pdf", storage_key=bad_path)


def test_schemas_accept_safe_relative_keys() -> None:
    m = BIMModelCreate(project_id=uuid.uuid4(), name="m", canonical_file_path="bim/a/b/geometry.glb")
    assert m.canonical_file_path == "bim/a/b/geometry.glb"
    r = RevisionCreate(file_name="a.pdf", storage_key="uploads/drawing.pdf")
    assert r.storage_key == "uploads/drawing.pdf"


@pytest.mark.asyncio
async def test_bim_http_routes_reject_canonical_file_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bim_router, "_verify_project_access", AsyncMock())
    monkeypatch.setattr(bim_router, "_verify_model_access", AsyncMock())
    svc = SimpleNamespace(session=object(), create_model=AsyncMock(), update_model=AsyncMock())

    # Even a safe-looking relative key is rejected on HTTP create/update.
    with pytest.raises(HTTPException) as exc_create:
        await bim_router.create_model(
            BIMModelCreate(project_id=uuid.uuid4(), name="m", canonical_file_path="bim/other/other/geometry.glb"),
            user_id=str(uuid.uuid4()),
            _perm=None,
            service=svc,
        )
    assert exc_create.value.status_code == 400
    svc.create_model.assert_not_awaited()

    with pytest.raises(HTTPException) as exc_update:
        await bim_router.update_model(
            uuid.uuid4(),
            BIMModelUpdate(canonical_file_path="bim/other/other/geometry.glb"),
            user_id=str(uuid.uuid4()),
            _perm=None,
            service=svc,
        )
    assert exc_update.value.status_code == 400
    svc.update_model.assert_not_awaited()

    # Explicitly sending canonical_file_path=None is also rejected (no geometry wipe).
    with pytest.raises(HTTPException) as exc_null:
        await bim_router.update_model(
            uuid.uuid4(),
            BIMModelUpdate(canonical_file_path=None),
            user_id=str(uuid.uuid4()),
            _perm=None,
            service=svc,
        )
    assert exc_null.value.status_code == 400


@pytest.mark.asyncio
async def test_create_model_from_document_blocks_outside_safe_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "secret.ifc"
    secret.write_bytes(b"ISO-10303-21;SECRET")
    upload_base = tmp_path / "uploads"
    upload_base.mkdir()

    fake_doc = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="secret.ifc",
        file_path=str(secret),
        metadata_={},
    )

    class _FakeDocRepo:
        def __init__(self, _session: Any) -> None:
            pass

        async def get_by_id(self, _doc_id: uuid.UUID) -> Any:
            return fake_doc

    import app.modules.documents.repository as doc_repo_mod
    import app.modules.documents.service as doc_svc_mod

    monkeypatch.setattr(doc_repo_mod, "DocumentRepository", _FakeDocRepo)
    monkeypatch.setattr(doc_svc_mod, "UPLOAD_BASE", upload_base)
    monkeypatch.setattr(bim_router, "_verify_project_access", AsyncMock())
    monkeypatch.setattr("app.core.storage.safe_data_roots", lambda: [tmp_path])

    svc = SimpleNamespace(session=object())
    for poisoned in ("../secret.ifc", "evil\x00.ifc"):
        fake_doc.file_path = poisoned
        with pytest.raises(HTTPException) as exc:
            await bim_router.create_model_from_document(
                CreateModelFromDocumentRequest(document_id=fake_doc.id),
                background_tasks=BackgroundTasks(),
                user_id=str(uuid.uuid4()),
                _perm=None,
                service=svc,
            )
        assert exc.value.status_code == 410

    # Absolute path outside safe_data_roots is rejected too.
    outside = tmp_path.parent / f"outside_{uuid.uuid4().hex}.ifc"
    outside.write_bytes(b"ISO-10303-21;OUTSIDE")
    try:
        fake_doc.file_path = str(outside)
        with pytest.raises(HTTPException) as exc:
            await bim_router.create_model_from_document(
                CreateModelFromDocumentRequest(document_id=fake_doc.id),
                background_tasks=BackgroundTasks(),
                user_id=str(uuid.uuid4()),
                _perm=None,
                service=svc,
            )
        assert exc.value.status_code == 410
    finally:
        outside.unlink(missing_ok=True)

    # Cross-project file inside UPLOAD_BASE must also be rejected with 410.
    other_project = upload_base / str(uuid.uuid4())
    other_project.mkdir()
    other_ifc = other_project / "victim.ifc"
    other_ifc.write_bytes(b"ISO-10303-21;VICTIM")
    for cross in (str(other_ifc), f"{other_project.name}/victim.ifc"):
        fake_doc.file_path = cross
        with pytest.raises(HTTPException) as exc:
            await bim_router.create_model_from_document(
                CreateModelFromDocumentRequest(document_id=fake_doc.id),
                background_tasks=BackgroundTasks(),
                user_id=str(uuid.uuid4()),
                _perm=None,
                service=svc,
            )
        assert exc.value.status_code == 410


def test_is_cross_project_upload_path_preserves_shared_and_module_dirs(tmp_path: Path) -> None:
    base = tmp_path / "uploads"
    base.mkdir()
    own_pid = uuid.uuid4()
    other_pid = uuid.uuid4()

    assert is_cross_project_upload_path(base / str(own_pid) / "a.pdf", base, own_pid) is False
    assert is_cross_project_upload_path(base / "uploads" / str(own_pid) / "a.pdf", base, own_pid) is False
    assert is_cross_project_upload_path(base / "cde" / str(own_pid) / "a.pdf", base, own_pid) is False
    assert is_cross_project_upload_path(base / "_shared" / "asset.ifc", base, own_pid) is False
    assert is_cross_project_upload_path(base / "demo" / "placeholder.pdf", base, own_pid) is False
    assert is_cross_project_upload_path(base / "property_dev" / "portal" / "kyc" / "b1" / "k.pdf", base, own_pid) is False
    assert is_cross_project_upload_path(base / "punchlist" / "photos" / "p.jpg", base, own_pid) is False

    assert is_cross_project_upload_path(base / str(other_pid) / "a.pdf", base, own_pid) is True
    assert is_cross_project_upload_path(base / "uploads" / str(other_pid) / "a.pdf", base, own_pid) is True
    assert is_cross_project_upload_path(base / "cde" / str(other_pid) / "a.pdf", base, own_pid) is True


@pytest.mark.asyncio
async def test_cde_service_rejects_model_construct_bypass() -> None:
    container = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), cde_state="wip", container_code="C1")
    svc = CDEService.__new__(CDEService)
    svc.get_container = AsyncMock(return_value=container)
    # Bypass Pydantic validator to test service-layer defense-in-depth directly.
    for bad_key in ("/etc/passwd", f"{uuid.uuid4()}/secret.pdf", "uploads/other/drawing.pdf"):
        bad_data = RevisionCreate.model_construct(
            file_name="x.pdf",
            storage_key=bad_key,
            document_id=None,
            file_size=None,
            mime_type=None,
            content_hash=None,
            is_preliminary=True,
            change_summary=None,
            metadata={},
        )
        with pytest.raises(HTTPException) as exc:
            await svc.create_revision(container.id, bad_data, user_id=str(uuid.uuid4()))
        assert exc.value.status_code == 400
