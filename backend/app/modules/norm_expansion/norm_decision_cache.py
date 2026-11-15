"""Persistent signature-keyed norm-decision cache.

The batch 'Авто-нормирай и приведи КСС' pays two corpus searches plus an
apply for every un-normed line, and its request-scoped memo only dedupes
literal (description, unit, section) triples - the same work spelled
differently, on this bill or the next, pays full price again.

This module remembers the *decision* keyed on the line's semantic
signature (the same work-identity the cost matcher signs): object
family, op class, unit class, specs, materials, word roots, chapter and
the dictionary hash that produced them. A gate-verified verdict computed
once is then reused wherever the same work reappears - any phrasing,
any bill, any process.

Honesty rules:
- Only decisions that were actually APPLIED are stored (a chosen УСН
  norm or precedent анализ). Skips, misses and the in-house fallback are
  never cached - new corpus rows must get their chance.
- Entries carry the corpus stamp (count + max(updated_at) of both norm
  tables). Any library write changes the stamp and old entries simply
  stop matching - never wrong, just missed.
- The dictionary hash rides inside the key: a vocabulary bump produces
  new signatures, stale entries orphan silently.
- A verdict is reused only while its stored score still meets the
  caller's min_score; otherwise the line takes the normal search path.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_FILE_NAME = "norm_decision_cache.json"
_STAMP_TTL_S = 30.0
_MAX_ENTRIES = 50_000

_entries: dict[str, dict[str, Any]] | None = None
_stamp: tuple[int, str, int, str] | None = None
_stamp_at = 0.0


def _path() -> Path:
    base = os.environ.get("OE_DATA_DIR")
    if base:
        return Path(base) / _FILE_NAME
    # rel1/erp-data-fresh - the sandbox data root (parents[5] = rel1)
    return Path(__file__).resolve().parents[5] / "erp-data-fresh" / _FILE_NAME


def _load() -> dict[str, dict[str, Any]]:
    global _entries
    if _entries is None:
        try:
            _entries = json.loads(_path().read_text(encoding="utf-8"))
            if not isinstance(_entries, dict):
                _entries = {}
        except Exception:
            _entries = {}
    return _entries


def _flush() -> None:
    if _entries is None:
        return
    p = _path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(_entries, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


async def _corpus_stamp(session: AsyncSession) -> tuple[int, str, int, str] | None:
    """(norm count, norm max updated, precedent count, precedent max updated).

    Returns None on any error - callers treat that as a miss, never as a
    reason to trust stale entries.
    """
    global _stamp, _stamp_at
    now = time.monotonic()
    if _stamp is not None and now - _stamp_at < _STAMP_TTL_S:
        return _stamp
    try:
        norm = (
            await session.execute(
                text("SELECT count(*), coalesce(max(updated_at)::text,'') FROM oe_norm_task")
            )
        ).one()
        prec = (
            await session.execute(
                text("SELECT count(*), coalesce(max(updated_at)::text,'') FROM oe_norm_precedent")
            )
        ).one()
    except Exception:
        return None
    _stamp = (int(norm[0]), str(norm[1]), int(prec[0]), str(prec[1]))
    _stamp_at = now
    return _stamp


def decision_key(description: str, unit: str | None, section_context: str | None) -> str:
    """Work-identity key: signature fields + section signature + dict_hash.

    Paraphrases of the same work collapse to one key; a different spec or
    object produces a different one - a stricter-but-honest partition.
    """
    from app.modules.cost_match.sign import sign

    ds = sign(description or "", unit)
    fields = (
        ds.dict_hash,
        ds.object_family,
        ds.op_class,
        ds.unit_class,
        repr(ds.specs),
        repr(ds.materials),
        repr(sorted(ds.word_roots)),
        ds.chapter,
        repr(ds.locations),
    )
    ctx = ""
    if section_context:
        ss = sign(section_context, None)
        ctx = "|".join(
            (ss.object_family or "", repr(ss.specs), repr(sorted(ss.word_roots)))
        )
    raw = repr(fields) + "##" + ctx
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def lookup(
    session: AsyncSession, key: str, min_score: float
) -> dict[str, Any] | None:
    """Stored verdict or None. A hit is only honored while the corpus
    stamp is unchanged and the stored score still meets min_score."""
    e = _load().get(key)
    if e is None:
        return None
    if float(e.get("score") or 0) < float(min_score):
        return None
    stamp = await _corpus_stamp(session)
    if stamp is None or tuple(e.get("stamp") or ()) != stamp:
        return None
    return e


async def store(
    session: AsyncSession,
    key: str,
    *,
    kind: str,
    jifwr: str | None,
    precedent_id: str | None,
    score: float,
    name: str,
) -> None:
    """Record a gate-verified applied decision. Never called for skips."""
    stamp = await _corpus_stamp(session)
    if stamp is None:
        return
    e = _load()
    e[key] = {
        "kind": kind,
        "jifwr": jifwr,
        "precedent_id": precedent_id,
        "score": float(score),
        "name": name[:200],
        "stamp": list(stamp),
        "at": time.time(),
    }
    if len(e) > _MAX_ENTRIES:
        oldest = sorted(e, key=lambda k: e[k].get("at", 0))[: len(e) - _MAX_ENTRIES]
        for k in oldest:
            e.pop(k, None)
    _flush()
