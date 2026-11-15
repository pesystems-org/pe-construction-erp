# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Legal-kb router — ingest, article, toc, search, ask, status."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.dependencies import CurrentUserId, RequirePermission, SessionDep
from app.modules.legal_kb import service
from app.modules.legal_kb.schemas import (
    ArticleRequest, AskRequest, IngestRequest, TocRequest,
)

router = APIRouter(tags=["Legal KB"])


@router.post("/ingest", dependencies=[Depends(RequirePermission("legal_kb.ingest"))])
async def ingest(body: IngestRequest, session: SessionDep):
    """Fetch + parse a legal document into citeable article chunks."""
    try:
        return await service.ingest_url(
            session, body.url, body.law_key, title=body.title,
            jurisdiction=body.jurisdiction, document_type=body.document_type)
    except Exception as exc:
        raise HTTPException(502, f"ingest failed: {type(exc).__name__}: {exc}")


@router.post("/article", dependencies=[Depends(RequirePermission("legal_kb.read"))])
async def get_article(body: ArticleRequest, session: SessionDep):
    """Exact article lookup — the deterministic citation path."""
    return await service.article(session, body.law_key, body.article_no,
                                 doc_id=body.doc_id)


@router.post("/toc", dependencies=[Depends(RequirePermission("legal_kb.read"))])
async def get_toc(body: TocRequest, session: SessionDep):
    """Structural index: parts/chapters/articles of the current consolidation."""
    return await service.toc(session, body.law_key)


@router.post("/search", dependencies=[Depends(RequirePermission("legal_kb.read"))])
async def search(body: AskRequest, session: SessionDep):
    return {"hits": await service.search(session, body.question,
                                         limit=body.limit,
                                         law_key=body.law_key)}


@router.post("/ask", dependencies=[Depends(RequirePermission("legal_kb.read"))])
async def ask(body: AskRequest, session: SessionDep, user_id: CurrentUserId):
    return await service.ask(session, body.question, user_id=user_id,
                             law_key=body.law_key, limit=body.limit)


@router.get("/status", dependencies=[Depends(RequirePermission("legal_kb.read"))])
async def status(session: SessionDep):
    return await service.status(session)
