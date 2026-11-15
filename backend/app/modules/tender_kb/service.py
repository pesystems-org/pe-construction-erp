# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Tender knowledge-base service: index → retrieve → answer with citations."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.vector import (
    encode_texts,
    vector_count_collection,
    vector_search_collection,
)
from app.modules.tender_kb.harvest import (
    CHUNK_CHARS,
    chunk_records,
    classify_member,
    extract_member,
    iter_dir_members,
    iter_zip_members,
)
from app.modules.tender_kb.models import KBChunk, KBDoc

logger = logging.getLogger(__name__)

COLLECTION = "tender_kb"
_EMBED_BATCH = 32

# Deterministic tender-trap rulebook (kind=regex → finding). These are checkable
# signals, not vibes - every hit cites the chunk it fired on.
TRAP_RULES: list[tuple[str, str]] = [
    ("deadline", r"(краен срок|срок за подаване|дата на отваряне|deadline)"),
    ("participation_guarantee", r"(гаранция за участие|гаранция за изпълнение|гаранция за качество)"),
    ("price_trap", r"(включително всички разходи|с включени всички|всички необходими|пълен обхват|комплексна цена|паушална цена)"),
    ("validity", r"(срок на валидност|валидност на офертата)"),
    ("penalties", r"(неустойк|санкци|глоб)"),
    ("vat", r"(ДДС|без ДДС|с ДДС|дължим ДДС)"),
    ("warranty_period", r"(гаранционен срок|гаранция \d+|гаранцията е)"),
    ("advance_payment", r"(аванс|авансово плащане)"),
    ("tech_requirement", r"(задължително|изисква се|трябва да|не се допуска|забранено е)"),
    ("criteria", r"(критери|оценява се|оценка на офертата|икономически най-изгодн)"),
]
_TRAP_RE = [(label, re.compile(pat, re.I)) for label, pat in TRAP_RULES]


def _embed(texts: list[str]) -> list[list[float]]:
    return encode_texts(texts)


async def _index_one(session: AsyncSession, tref: str, name: str, ext: str,
                     size: int, data: bytes, source: str) -> dict[str, int]:
    """Index one file's bytes; returns {"status", "chunks", "vectors"}."""
    sha = hashlib.sha256(data).hexdigest()
    kind = classify_member(name)

    dup = await session.execute(
        select(KBDoc.id).where(KBDoc.sha256 == sha, KBDoc.tender_ref == tref))
    if dup.scalar() is not None:
        return {"status": "skipped", "chunks": 0, "vectors": 0}

    records, reason = extract_member(name, ext, data)
    status = "parsed" if records else ("skipped" if reason else "failed")
    doc_id = uuid.uuid4()
    chunks = chunk_records(records, tref, name, kind, str(doc_id)) if records else []

    await session.execute(pg_insert(KBDoc.__table__).values(
        id=doc_id, tender_ref=tref, source_zip=source, member=name,
        ext=ext, kind=kind, status=status, detail=reason, sha256=sha,
        size_bytes=size, n_chunks=len(chunks)).on_conflict_do_nothing())

    vectors = 0
    if chunks:
        await session.execute(pg_insert(KBChunk.__table__).values(
            [{**{k: v for k, v in c.items() if k != "doc_id"},
              "doc_id": doc_id, "id": uuid.uuid4()} for c in chunks]
        ).on_conflict_do_nothing(index_elements=["sha256"]))
        vectors = await _embed_chunks(session, tref, chunks)
    return {"status": status, "chunks": len(chunks), "vectors": vectors}


async def index_zip(session: AsyncSession, zip_path: Path,
                    tender_ref: str | None = None) -> dict[str, Any]:
    """Parse every member of a tender zip into oe_kb_doc + oe_kb_chunk + vectors."""
    tref = tender_ref or zip_path.stem
    stats = {"tender_ref": tref, "mode": "zip", "files": 0, "parsed": 0,
             "skipped": 0, "failed": 0, "chunks": 0, "vectors": 0}

    for name, ext, size, zf, info in iter_zip_members(zip_path):
        stats["files"] += 1
        r = await _index_one(session, tref, name, ext, size,
                             zf.read(info), str(zip_path))
        stats[r["status"]] += 1
        stats["chunks"] += r["chunks"]
        stats["vectors"] += r["vectors"]

    await session.commit()
    return stats


async def index_dir(session: AsyncSession, dir_path: Path,
                    tender_ref: str | None = None) -> dict[str, Any]:
    """Index every file in an unpacked dossier directory (recursive).

    Same per-file contract as index_zip: every file lands an oe_kb_doc
    verdict row (parsed/skipped/failed + reason) — nothing is silently
    dropped. Nested archives get an honest 'unhandled extension' verdict;
    index them directly if they matter.
    """
    tref = tender_ref or dir_path.name
    stats = {"tender_ref": tref, "mode": "directory", "files": 0,
             "parsed": 0, "skipped": 0, "failed": 0, "chunks": 0,
             "vectors": 0}

    for name, ext, size, path in iter_dir_members(dir_path):
        stats["files"] += 1
        try:
            data = path.read_bytes()
        except OSError as exc:
            await session.execute(pg_insert(KBDoc.__table__).values(
                id=uuid.uuid4(), tender_ref=tref, source_zip=str(dir_path),
                member=name, ext=ext, kind=classify_member(name),
                status="failed", detail=f"read failed: {exc}",
                sha256="", size_bytes=size, n_chunks=0
            ).on_conflict_do_nothing())
            stats["failed"] += 1
            continue
        r = await _index_one(session, tref, name, ext, size, data,
                             str(dir_path))
        stats[r["status"]] += 1
        stats["chunks"] += r["chunks"]
        stats["vectors"] += r["vectors"]

    await session.commit()
    return stats


async def _embed_chunks(session: AsyncSession, tref: str,
                        chunks: list[dict]) -> int:
    """Embed new chunks (those that landed) into the tender_kb collection."""
    rows = (await session.execute(
        select(KBChunk.id, KBChunk.text, KBChunk.member, KBChunk.kind,
               KBChunk.page, KBChunk.sheet, KBChunk.row_lo)
        .where(KBChunk.tender_ref == tref,
               KBChunk.sha256.in_([c["sha256"] for c in chunks])))).all()
    total = 0
    for i in range(0, len(rows), _EMBED_BATCH):
        batch = rows[i:i + _EMBED_BATCH]
        vecs = _embed([r.text[:2000] for r in batch])
        items = [{
            "id": str(r.id), "vector": v, "text": r.text[:2000],
            "tenant_id": "", "project_id": "", "module": "oe_tender_kb",
            "payload": json.dumps({
                "tender_ref": tref, "member": r.member, "kind": r.kind,
                "page": r.page, "sheet": r.sheet, "row_lo": r.row_lo,
            }, ensure_ascii=False),
        } for r, v in zip(batch, vecs)]
        from app.core.vector import vector_index_collection
        total += vector_index_collection(COLLECTION, items)
    return total


async def search(session: AsyncSession, query: str, limit: int = 8,
                 tender_ref: str | None = None) -> list[dict]:
    qv = _embed([query])[0]
    hits = vector_search_collection(COLLECTION, qv, limit=limit * 3)
    out = []
    for h in hits:
        try:
            payload = json.loads(h.get("payload") or "{}")
        except Exception:
            payload = {}
        if tender_ref and payload.get("tender_ref") != tender_ref:
            continue
        out.append({**h, "payload": payload})
        if len(out) >= limit:
            break
    return out


_SYSTEM = (
    "Ти си експерт по български обществени поръчки (ЗОП) и строителни "
    "тръжни документации. Отговаряй САМО на база дадените източници — всяко "
    "твърдение цитирай като [n]. Ако източниците не отговарят на въпроса, "
    "кажи го честно. Отговаряй на български, кратко и точно.")


async def ask(session: AsyncSession, question: str, user_id: uuid.UUID,
              tender_ref: str | None = None, limit: int = 8) -> dict[str, Any]:
    from app.modules.ai.ai_client import (
        call_ai, resolve_provider_key_model)
    from app.modules.ai.repository import AISettingsRepository

    hits = await search(session, question, limit=limit, tender_ref=tender_ref)
    citations = [{
        "n": i + 1, "chunk_id": h["id"], "score": h.get("score"),
        "member": h["payload"].get("member"), "kind": h["payload"].get("kind"),
        "page": h["payload"].get("page"), "sheet": h["payload"].get("sheet"),
        "row_lo": h["payload"].get("row_lo"),
        "tender_ref": h["payload"].get("tender_ref"),
        "excerpt": (h.get("text") or "")[:400],
    } for i, h in enumerate(hits)]

    if not hits:
        return {"answer": None, "grounded": False, "citations": [],
                "detail": "No chunks retrieved — index the tender first."}

    settings = await AISettingsRepository(session).get_by_user_id(user_id)
    try:
        provider, api_key, model = resolve_provider_key_model(settings)
    except Exception:
        return {"answer": None, "grounded": False, "citations": citations,
                "detail": "AI provider not configured — retrieved sources returned without synthesis."}

    context = "\n\n".join(
        f"[{c['n']}] {c['member']}" +
        (f" стр.{c['page']}" if c['page'] else "") +
        (f" лист '{c['sheet']}' ред {c['row_lo']}+" if c['sheet'] else "") +
        f"\n{h.get('text', '')[:CHUNK_CHARS]}"
        for c, h in zip(citations, hits))
    prompt = f"ИЗТОЧНИЦИ:\n{context}\n\nВЪПРОС: {question}"
    try:
        text, tokens = await call_ai(provider, api_key, _SYSTEM, prompt, model=model)
    except Exception as exc:
        return {"answer": None, "grounded": False, "citations": citations,
                "detail": f"AI call failed: {type(exc).__name__}: {exc}"}
    return {"answer": text, "grounded": True, "citations": citations,
            "tokens": tokens, "provider": provider}


_FINDING_CAP_PER_RULE = 8

# Claim contract (domain-guardian runtime-expertise reference): every finding
# is labelled by what kind of evidence it is. Regex hits are tender-specific
# *signals* — the phrase exists in the document — not verified requirements.
_CLAIM_LABEL = "tender_specific_requirement"
_EVIDENCE_GRADE = "deterministic_signal"


def _scan_rows(rows) -> tuple[list[dict], dict[str, dict]]:
    """Deterministic trap scan over chunk rows -> (findings, by_rule).

    ``rows`` are chunk records exposing ``id, member, kind, page, sheet,
    row_lo, row_hi, text``. One finding per (rule, chunk) — the first regex
    hit, same semantics as the original per-chunk ``search``. ``by_rule``
    counts every hit so a capped list never hides volume.
    """
    hits_by_rule: dict[str, list[dict]] = {}
    for r in rows:
        text = getattr(r, "text", "") or ""
        for label, rx in _TRAP_RE:
            m = rx.search(text)
            if not m:
                continue
            s = max(0, m.start() - 160)
            hits_by_rule.setdefault(label, []).append({
                "rule": label,
                "claim_label": _CLAIM_LABEL,
                "evidence_grade": _EVIDENCE_GRADE,
                "matched_text": m.group(0),
                "source": {
                    "chunk_id": str(getattr(r, "id", "")),
                    "member": getattr(r, "member", None),
                    "kind": getattr(r, "kind", None),
                    "page": getattr(r, "page", None),
                    "sheet": getattr(r, "sheet", None),
                    "row_lo": getattr(r, "row_lo", None),
                    "row_hi": getattr(r, "row_hi", None),
                },
                "excerpt": text[s:m.end() + 160].strip()[:400],
            })

    findings: list[dict] = []
    by_rule: dict[str, dict] = {}
    for label, hits in hits_by_rule.items():
        shown = hits[:_FINDING_CAP_PER_RULE]
        findings.extend(shown)
        by_rule[label] = {"hits": len(hits), "shown": len(shown)}
    return findings, by_rule


async def analyze(session: AsyncSession, tender_ref: str,
                  user_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Deterministic labeled trap scan over the tender's chunks + optional LLM digest."""
    rows = (await session.execute(
        select(KBChunk.id, KBChunk.member, KBChunk.kind, KBChunk.page,
               KBChunk.sheet, KBChunk.row_lo, KBChunk.row_hi, KBChunk.text)
        .where(KBChunk.tender_ref == tender_ref))).all()

    findings, by_rule = _scan_rows(rows)

    files = (await session.execute(
        select(KBDoc.member, KBDoc.ext, KBDoc.kind, KBDoc.status, KBDoc.detail)
        .where(KBDoc.tender_ref == tender_ref))).all()

    out: dict[str, Any] = {
        "tender_ref": tender_ref,
        "files": [{"member": f.member, "ext": f.ext, "kind": f.kind,
                   "status": f.status, "detail": f.detail} for f in files],
        "n_chunks": len(rows),
        "findings": findings,
        "findings_by_rule": by_rule,
        "note": (
            "findings are deterministic regex signals over indexed chunks — "
            "claim_label=tender_specific_requirement, "
            "evidence_grade=deterministic_signal. Verify against the source "
            "document before relying on any of them."
        ),
    }

    if user_id is not None and rows:
        digest_q = (
            "Обобщи тази обществена поръчка: обект на поръчката, възложител, "
            "краен срок, гаранции, критерии за оценка, основни изисквания и "
            "скрити условия/рискове за участника. Структурирай по точки.")
        ans = await ask(session, digest_q, user_id, tender_ref=tender_ref, limit=10)
        out["digest"] = ans
    return out


async def status(session: AsyncSession) -> dict[str, Any]:
    docs = await session.execute(
        select(KBDoc.status, func.count()).group_by(KBDoc.status))
    chunks = await session.execute(select(func.count(KBChunk.id)))
    tenders = await session.execute(
        select(KBDoc.tender_ref, func.count())
        .group_by(KBDoc.tender_ref))
    return {
        "docs_by_status": dict(docs.all()),
        "chunks": chunks.scalar() or 0,
        "tenders": {t: n for t, n in tenders.all()},
        "vectors": vector_count_collection(COLLECTION),
    }
