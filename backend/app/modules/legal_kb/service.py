# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Legal knowledge-base service: ingest → article → search → cited ask.

Evidence contract (domain-guardian): every answer is built from stored
article chunks carrying doc provenance (source URL, consolidation label,
retrieval time, content hash, parser version). Claim labels:

- citations returned by article/search/ask are ``authoritative_requirement``
  — they ARE the statute text, quoted with article + consolidation.
- LLM synthesis on top is ``professional_inference`` — labelled as such.
- anything not retrievable stays ``unknown_or_conflict``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.vector import (
    encode_texts,
    vector_count_collection,
    vector_index_collection,
    vector_search_collection,
)
from app.modules.legal_kb import lexbg
from app.modules.legal_kb.models import LegalChunk, LegalDoc

logger = logging.getLogger(__name__)

COLLECTION = "legal_kb"
_EMBED_BATCH = 32
_CLAIM_LABEL = "authoritative_requirement"


# ---------------------------------------------------------------------------
# ingest
# ---------------------------------------------------------------------------

async def ingest_url(session: AsyncSession, url: str, law_key: str,
                     title: str | None = None, jurisdiction: str = "BG",
                     document_type: str = "statute") -> dict[str, Any]:
    """Fetch a legal document, parse it into article chunks, store provenance.

    Re-ingesting the same law_key supersedes the previous doc row (status
    flips to 'superseded' — history is kept, never deleted) and inserts new
    chunks; identical article text dedupes on sha256.
    """
    raw, ctype = await lexbg.fetch(url)
    html = lexbg.decode_html(raw)
    records = lexbg.parse_lexbg_html(html)
    if not records:
        # Honest failure: store the attempt so the gap is visible, not silent.
        doc_id = uuid.uuid4()
        await session.execute(pg_insert(LegalDoc.__table__).values(
            id=doc_id, law_key=law_key,
            title=title or url.rsplit("/", 1)[-1],
            jurisdiction=jurisdiction, document_type=document_type,
            source_url=url, content_hash=lexbg.content_hash(raw),
            parser_version=lexbg.PARSER_VERSION, status="failed",
            detail=f"no article/annex markers parsed (ctype={ctype})",
            n_articles=0,
        ).on_conflict_do_nothing())
        await session.commit()
        return {"law_key": law_key, "status": "failed",
                "detail": "no article/annex markers parsed", "articles": 0}

    head = html[:200000]
    consolidation = lexbg.detect_consolidation_label(head)
    doc_id = uuid.uuid4()

    # Supersede previous versions of this law_key (keep rows — amendment
    # history is evidence).
    await session.execute(
        LegalDoc.__table__.update()
        .where(LegalDoc.law_key == law_key, LegalDoc.status == "indexed")
        .values(status="superseded"))

    await session.execute(pg_insert(LegalDoc.__table__).values(
        id=doc_id, law_key=law_key,
        title=title or _title_from_records(records) or url,
        jurisdiction=jurisdiction, document_type=document_type,
        source_url=url, consolidation_label=consolidation,
        content_hash=lexbg.content_hash(raw),
        parser_version=lexbg.PARSER_VERSION, status="indexed",
        detail=None, n_articles=len(records),
    ).on_conflict_do_nothing())

    chunk_rows = []
    for i, rec in enumerate(records):
        ident = rec["article_no"] or f"annex-{rec['annex_no']}"
        # doc_id is inside the hash on purpose: each consolidation is its own
        # evidence set. Re-ingesting after an amendment must re-chunk every
        # article under the NEW doc — otherwise unchanged articles would keep
        # vectors pointing at the superseded doc and silently drop out of
        # search (the sha256-unique dedupe trap).
        sha = hashlib.sha256(
            f"{doc_id}|{law_key}|{ident}|{rec['text']}".encode()).hexdigest()
        chunk_rows.append({
            "id": uuid.uuid4(), "doc_id": doc_id, "law_key": law_key,
            "kind": rec["kind"], "article_no": rec["article_no"],
            "annex_no": rec["annex_no"], "title": rec["title"],
            "part": rec["part"], "chapter": rec["chapter"],
            "section": rec["section"], "seq": i, "text": rec["text"],
            "sha256": sha,
        })
    await session.execute(pg_insert(LegalChunk.__table__).values(
        chunk_rows).on_conflict_do_nothing(index_elements=["sha256"]))

    vectors = await _embed_chunks(session, doc_id, law_key, chunk_rows)
    await session.commit()
    return {
        "law_key": law_key, "doc_id": str(doc_id), "status": "indexed",
        "articles": len([r for r in records if r["kind"] == "article"]),
        "annexes": len([r for r in records if r["kind"] == "annex"]),
        "chunks": len(chunk_rows), "vectors": vectors,
        "consolidation_label": consolidation,
        "content_hash": lexbg.content_hash(raw)[:16],
    }


def _title_from_records(records: list[dict]) -> str | None:
    for r in records:
        if r.get("chapter"):
            # "Глава първа. ПРЕДМЕТ..." -> keep the whole label; the doc title
            # itself is passed explicitly by the caller anyway.
            return None
    return None


async def _embed_chunks(session: AsyncSession, doc_id: uuid.UUID,
                        law_key: str, rows: list[dict]) -> int:
    """Embed chunks of the fresh doc into the legal_kb collection."""
    ids = [r["id"] for r in rows]
    persisted = (await session.execute(
        select(LegalChunk.id, LegalChunk.text, LegalChunk.article_no,
               LegalChunk.annex_no, LegalChunk.chapter)
        .where(LegalChunk.doc_id == doc_id,
               LegalChunk.id.in_(ids)))).all()
    total = 0
    for i in range(0, len(persisted), _EMBED_BATCH):
        batch = persisted[i:i + _EMBED_BATCH]
        vecs = encode_texts([r.text[:2000] for r in batch])
        items = [{
            "id": str(r.id), "vector": v, "text": r.text[:2000],
            "tenant_id": "", "project_id": "", "module": "oe_legal_kb",
            "payload": json.dumps({
                "law_key": law_key, "doc_id": str(doc_id),
                "article_no": r.article_no, "annex_no": r.annex_no,
                "chapter": r.chapter, "status": "indexed",
            }, ensure_ascii=False),
        } for r, v in zip(batch, vecs)]
        total += vector_index_collection(COLLECTION, items)
    return total


# ---------------------------------------------------------------------------
# read paths
# ---------------------------------------------------------------------------

def _norm_article_no(article_no: str) -> str:
    """'Чл. 56', 'член 56', '56.' all normalize to '56'."""
    s = article_no.strip().rstrip(".")
    s = re.sub(r"^(?i:чл\.?|член)\s*", "", s).strip()
    return s


async def _current_doc(session: AsyncSession, law_key: str,
                       doc_id: str | None = None) -> LegalDoc | None:
    q = select(LegalDoc).where(LegalDoc.law_key == law_key)
    if doc_id:
        q = q.where(LegalDoc.id == uuid.UUID(doc_id))
    else:
        q = q.where(LegalDoc.status == "indexed")
    q = q.order_by(LegalDoc.retrieved_at.desc()).limit(1)
    return (await session.execute(q)).scalar_one_or_none()


def _doc_meta(doc: LegalDoc) -> dict[str, Any]:
    return {
        "doc_id": str(doc.id), "law_key": doc.law_key, "title": doc.title,
        "jurisdiction": doc.jurisdiction, "document_type": doc.document_type,
        "source_url": doc.source_url,
        "consolidation_label": doc.consolidation_label,
        "retrieved_at": doc.retrieved_at.isoformat() if doc.retrieved_at else None,
        "content_hash": doc.content_hash,
        "parser_version": doc.parser_version,
        "status": doc.status,
    }


async def article(session: AsyncSession, law_key: str, article_no: str,
                  doc_id: str | None = None) -> dict[str, Any]:
    """Exact article lookup — deterministic, no LLM. The citation unit."""
    doc = await _current_doc(session, law_key, doc_id)
    if doc is None:
        return {"found": False, "law_key": law_key, "article_no": article_no,
                "claim_label": "unknown_or_conflict",
                "detail": "no indexed document for law_key"}
    wanted = _norm_article_no(article_no)
    row = (await session.execute(
        select(LegalChunk).where(
            LegalChunk.doc_id == doc.id,
            LegalChunk.article_no == wanted)
        .order_by(LegalChunk.seq))).scalars().first()
    if row is None:
        return {"found": False, "law_key": law_key, "article_no": article_no,
                "claim_label": "unknown_or_conflict",
                "doc": _doc_meta(doc),
                "detail": f"article {article_no} not present in this consolidation"}
    return {
        "found": True, "claim_label": _CLAIM_LABEL,
        "article_no": row.article_no, "title": row.title,
        "part": row.part, "chapter": row.chapter, "section": row.section,
        "text": row.text, "doc": _doc_meta(doc),
        "note": ("Statute text as consolidated at retrieval time. Verify the "
                 "consolidation_label against lex.bg before relying on it — "
                 "the law is amended frequently."),
    }


async def toc(session: AsyncSession, law_key: str) -> dict[str, Any]:
    """Structural index of the current consolidation: parts/chapters/articles."""
    doc = await _current_doc(session, law_key)
    if doc is None:
        return {"found": False, "law_key": law_key,
                "detail": "no indexed document for law_key"}
    rows = (await session.execute(
        select(LegalChunk.article_no, LegalChunk.annex_no, LegalChunk.title,
               LegalChunk.part, LegalChunk.chapter, LegalChunk.section,
               LegalChunk.kind)
        .where(LegalChunk.doc_id == doc.id)
        .order_by(LegalChunk.seq))).all()
    return {
        "found": True, "law_key": law_key, "doc": _doc_meta(doc),
        "n_records": len(rows),
        "records": [{
            "kind": r.kind, "article_no": r.article_no, "annex_no": r.annex_no,
            "title": r.title, "part": r.part, "chapter": r.chapter,
            "section": r.section,
        } for r in rows],
    }


async def search(session: AsyncSession, query: str, limit: int = 8,
                 law_key: str | None = None,
                 include_history: bool = False) -> list[dict]:
    """Vector recall over article chunks; post-filters to current docs."""
    qv = encode_texts([query])[0]
    hits = vector_search_collection(COLLECTION, qv, limit=limit * 4)
    out: list[dict] = []
    for h in hits:
        try:
            payload = json.loads(h.get("payload") or "{}")
        except Exception:
            payload = {}
        if law_key and payload.get("law_key") != law_key:
            continue
        try:
            cid = uuid.UUID(h["id"])
        except Exception:
            continue
        chunk = (await session.execute(
            select(LegalChunk, LegalDoc)
            .join(LegalDoc, LegalDoc.id == LegalChunk.doc_id)
            .where(LegalChunk.id == cid))).first()
        if chunk is None:
            continue
        c, d = chunk
        if not include_history and d.status != "indexed":
            continue  # superseded consolidation — history stays queryable only on request
        out.append({
            **h, "payload": payload,
            "article_no": c.article_no, "annex_no": c.annex_no,
            "chapter": c.chapter, "part": c.part, "section": c.section,
            "title": c.title, "claim_label": _CLAIM_LABEL,
            "doc": _doc_meta(d),
        })
        if len(out) >= limit:
            break
    return out


_SYSTEM = (
    "Ти си юридически експерт по българско право за обществени поръчки. "
    "Отговаряй САМО на база дадените законови текстове — всяко твърдение "
    "за нормативно изискване цитирай със статията [n]. Отделяй: (а) какво "
    "законът РАЗРЕШАВА/ЗАДЪЛЖАВА (authoritative), (б) какво конкретната "
    "поръчка изисква (tender-specific — не го приписвай на закона), (в) "
    "твоите изводи (inference). Ако текстовете не отговарят — кажи го "
    "честно (unknown). Не измисляй номера на членове. Отговаряй на "
    "български, кратко и точно.")


async def ask(session: AsyncSession, question: str, user_id: uuid.UUID | None,
              law_key: str | None = None, limit: int = 8) -> dict[str, Any]:
    """Cited legal Q&A. Without user_id returns retrieved sources only."""
    hits = await search(session, question, limit=limit, law_key=law_key)
    citations = [{
        "n": i + 1, "chunk_id": h["id"], "score": h.get("score"),
        "article_no": h.get("article_no"), "annex_no": h.get("annex_no"),
        "chapter": h.get("chapter"), "part": h.get("part"),
        "title": h.get("title"),
        "law_key": (h.get("payload") or {}).get("law_key"),
        "consolidation_label": (h.get("doc") or {}).get("consolidation_label"),
        "source_url": (h.get("doc") or {}).get("source_url"),
        "claim_label": _CLAIM_LABEL,
        "excerpt": (h.get("text") or "")[:400],
    } for i, h in enumerate(hits)]

    out: dict[str, Any] = {
        "question": question, "citations": citations,
        "n_sources": len(hits),
        "note": ("Citations are statute text (authoritative_requirement). "
                 "Any synthesized answer is professional_inference over "
                 "those texts — verify against the cited article before "
                 "relying on it. Not legal advice."),
    }
    if not hits:
        out.update({"answer": None, "grounded": False,
                    "claim_label": "unknown_or_conflict",
                    "detail": "no legal chunks retrieved — ingest the law first"})
        return out
    if user_id is None:
        out.update({"answer": None, "grounded": False,
                    "detail": "sources retrieved; pass an authenticated user for LLM synthesis"})
        return out

    from app.modules.ai.ai_client import call_ai, resolve_provider_key_model
    from app.modules.ai.repository import AISettingsRepository

    settings = await AISettingsRepository(session).get_by_user_id(user_id)
    try:
        provider, api_key, model = resolve_provider_key_model(settings)
    except Exception:
        out.update({"answer": None, "grounded": False,
                    "detail": "AI provider not configured — sources returned without synthesis"})
        return out

    context = "\n\n".join(
        f"[{c['n']}] {c.get('chapter') or ''} {('Чл. ' + c['article_no']) if c.get('article_no') else ''}\n"
        f"{h.get('text', '')[:3000]}"
        for c, h in zip(citations, hits))
    try:
        text, tokens = await call_ai(
            provider, api_key, _SYSTEM,
            f"ЗАКОНОВИ ТЕКСТОВЕ:\n{context}\n\nВЪПРОС: {question}",
            model=model)
    except Exception as exc:
        out.update({"answer": None, "grounded": False,
                    "detail": f"AI call failed: {type(exc).__name__}: {exc}"})
        return out
    out.update({"answer": text, "grounded": True,
                "answer_claim_label": "professional_inference",
                "tokens": tokens, "provider": provider})
    return out


async def status(session: AsyncSession) -> dict[str, Any]:
    docs = await session.execute(
        select(LegalDoc.status, func.count()).group_by(LegalDoc.status))
    chunks = await session.execute(select(func.count(LegalChunk.id)))
    laws = await session.execute(
        select(LegalDoc.law_key, LegalDoc.title, LegalDoc.status,
               LegalDoc.consolidation_label, func.count(LegalDoc.id))
        .group_by(LegalDoc.law_key, LegalDoc.title, LegalDoc.status,
                  LegalDoc.consolidation_label))
    return {
        "docs_by_status": dict(docs.all()),
        "chunks": chunks.scalar() or 0,
        "laws": [{"law_key": k, "title": t, "status": s,
                  "consolidation_label": c, "docs": n}
                 for k, t, s, c, n in laws.all()],
        "vectors": vector_count_collection(COLLECTION),
    }
