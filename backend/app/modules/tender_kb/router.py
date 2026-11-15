# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Tender-kb router — index, ask, analyze, status."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from app.dependencies import CurrentUserId, RequirePermission, SessionDep
from app.modules.tender_kb import service
from app.modules.tender_kb.schemas import AnalyzeRequest, AskRequest, IndexRequest

router = APIRouter(tags=["Tender KB"])


@router.post("/index", dependencies=[Depends(RequirePermission("tender_kb.run"))])
async def index_path(body: IndexRequest, session: SessionDep):
    """Index a tender zip, a folder of zips, or an unpacked dossier directory."""
    p = Path(body.path)
    if not p.exists():
        raise HTTPException(404, f"path not found: {body.path}")

    if p.is_dir() and not sorted(p.glob("*.zip")):
        # No top-level archives — treat it as an unpacked dossier directory.
        stats = await service.index_dir(session, p, body.tender_ref)
        return {"indexed": 1, "results": [{"file": str(p), **stats}]}

    targets = [p] if p.is_file() else sorted(p.glob("*.zip"))
    if not targets:
        raise HTTPException(400, "no .zip archives at path")
    results = []
    for zp in targets:
        if zp.suffix.lower() != ".zip":
            results.append({"file": str(zp), "error": "not a zip"})
            continue
        stats = await service.index_zip(session, zp, body.tender_ref)
        results.append({"file": str(zp), **stats})
    return {"indexed": len(results), "results": results}


@router.post("/ask", dependencies=[Depends(RequirePermission("tender_kb.read"))])
async def ask(body: AskRequest, session: SessionDep, user_id: CurrentUserId):
    return await service.ask(session, body.question, user_id,
                             tender_ref=body.tender_ref, limit=body.limit)


@router.post("/analyze", dependencies=[Depends(RequirePermission("tender_kb.read"))])
async def analyze(body: AnalyzeRequest, session: SessionDep, user_id: CurrentUserId):
    return await service.analyze(session, body.tender_ref,
                                 user_id=user_id if body.digest else None)


@router.post("/search", dependencies=[Depends(RequirePermission("tender_kb.read"))])
async def search(body: AskRequest, session: SessionDep):
    return {"hits": await service.search(session, body.question,
                                         limit=body.limit,
                                         tender_ref=body.tender_ref)}


@router.get("/status", dependencies=[Depends(RequirePermission("tender_kb.read"))])
async def status(session: SessionDep):
    return await service.status(session)
