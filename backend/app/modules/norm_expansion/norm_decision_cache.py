"""Persistent signature-keyed norm-decision cache.

The batch 'Авто-нормирай и приведи КСС' pays two corpus searches plus an
apply for every un-normed line, and its request-scoped memo only dedupes
literal (description, unit, section) triples - the same work spelled
differently, on this bill or the next, pays full price again.

This module remembers the *decision* keyed on the line's semantic
signature (the same work-identity the cost matcher signs): object
family, op class, unit class, specs, materials, word roots, chapter and
the dictionary hash that produced them. A gate-verified verdict computed
once is then reused wherever the same line reappears - same text, unit, section and
min_score - on any bill, in any process (exact key since 2026-11-24, see decision_key).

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


def _write(entries: dict[str, dict[str, Any]]) -> None:
    p = _path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _flush() -> None:
    if _entries is None:
        return
    _write(_entries)


async def flush_async() -> None:
    """Persist once, off the event loop (perf 2026-11-23): the batch used to rewrite the whole
    4 MB file synchronously per stored decision - ~270 x 45 ms = a 12-13 s freeze of EVERY
    request at the end of each auto-norm chunk. The dict is copied on the loop (so a concurrent
    store cannot mutate it mid-dump), then serialised and written in a worker thread."""
    import asyncio

    if _entries is None:
        return
    snapshot = dict(_entries)
    await asyncio.to_thread(_write, snapshot)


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


def _exact(text_: str | None) -> str:
    return " ".join((text_ or "").split()).casefold()


def decision_key(
    description: str,
    unit: str | None,
    section_context: str | None,
    min_score: float | None = None,
) -> str:
    """Exact decision key: the line's own normalized text, unit, section text and min_score,
    plus the signature fields and dict_hash.

    Batch A W2 (2026-11-24): the key used to be the signature alone, so paraphrases shared one
    entry and a hit replayed a verdict decided for ANOTHER line - measured 12 of 2,787 lines
    different from a fresh search, and 4 lines different between two identical runs, because
    entry validity also depends on when a mid-run heal moves the corpus stamp. With the exact
    inputs in the key a hit replays what a fresh search of THIS line would decide under the same
    corpus (searches are deterministic: cache-off runs are identical). Identical lines on a re-run
    or another bill still hit; different phrasings no longer share a verdict.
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
    exact = (
        _exact(description),
        _exact(unit),
        _exact(section_context),
        "" if min_score is None else f"{float(min_score):.4f}",
    )
    raw = repr(fields) + "##" + ctx + "##" + repr(exact) + "##" + DECISION_LOGIC
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# The rules that made a stored verdict. Bumped whenever Авто-нормирай's choice
# changes, so a verdict decided under the old rules is a miss, never a replay.
# mech-v1 (2026-12-03): the analyses search starts from the line's own words,
# and a machine-carrying candidate wins over a machine-less one when the
# line's work needs a machine.
# conflict-v2 (2026-12-03): analyses are nudged for size and material conflicts
# before the top-N cut, Ø/∅ read as a bore, and a size-conflicted analysis is
# never auto-applied.
# identity-v3 (2026-12-03): inch sizes / bore brackets / ⌀ / Di read where texts
# are compared, and a norm or analysis naming another work or object than the
# line (``work_conflicts``) is never auto-applied.
# material-v4 (2026-12-03): norm_candidates adopts the rival material law and
# refuses floor-lift on material conflicts; Авто-нормирай refuses material_conflicts.
DECISION_LOGIC = "kind-v5"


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
    flush: bool = True,
) -> None:
    """Record a gate-verified applied decision. Never called for skips. Batch callers pass
    ``flush=False`` and call :func:`flush_async` once."""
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
    if flush:
        _flush()
