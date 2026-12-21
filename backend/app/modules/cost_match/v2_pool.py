"""Process pool for the v2 matcher lane.

``match_line`` is pure-Python CPU: inside the app process it is GIL-bound,
so ``asyncio.to_thread`` never scales past one core and the whole run pays
~30-150ms per line single-threaded. This pool keeps N worker processes,
each loading the corpus signature index ONCE from the pickle cache
(``OE_V2_INDEX_CACHE``), then answers per-line proposals truly in
parallel. Workers never touch the database - the pickle is their whole
world - so a worker holds no sessions and the DB sees nothing new.

The lane is advisory infrastructure only: any boot/submission failure
flips a breaker and the caller falls back to the in-process propose, so
the pool can never take a match run down with it.

Workers: ``OE_V2_POOL`` (default min(4, cpu-1)). Memory: each worker owns
a resident copy of the index (~0.5-1.5GB by pickle size; the operator's
priority call this week was speed).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from typing import Any

log = logging.getLogger(__name__)

_pool: ProcessPoolExecutor | None = None
_pool_lock: asyncio.Lock | None = None
# Breaker with backoff (BUGHUNT F21, 2026-11-24). It used to be a bool that stayed True for the
# process lifetime: one crash (measured 2026-11-23 04:41) left every later match on the in-process
# fallback until someone restarted the app. Now a failure opens the breaker for a backoff window
# (60 s, doubling to 10 min) and the next line after it retries a fresh pool.
_BACKOFF_FIRST_S = 60.0
_BACKOFF_MAX_S = 600.0
_broken_until = 0.0
_backoff_s = 0.0
_failures = 0
_last_error = ""
_up_since: float | None = None


def _breaker_open() -> bool:
    return time.monotonic() < _broken_until


def _trip(reason: str, failed: ProcessPoolExecutor | None = None) -> None:
    """Open the breaker for the next backoff window and drop the pool object.

    ``failed`` is the pool the failing call ran on: the lines in flight when a pool dies all fail
    together, and only the first of them may count - the rest find the pool already replaced."""
    global _broken_until, _backoff_s, _failures, _last_error, _pool, _up_since
    if failed is not None and failed is not _pool:
        return
    _failures += 1
    _backoff_s = _BACKOFF_FIRST_S if _backoff_s <= 0 else min(_backoff_s * 2, _BACKOFF_MAX_S)
    _broken_until = time.monotonic() + _backoff_s
    _last_error = reason[:300]
    p, _pool = _pool, None
    _up_since = None
    if p is not None:
        try:
            p.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
    log.warning("v2 pool breaker open for %.0fs after failure #%d: %s", _backoff_s, _failures, _last_error)


def pool_state() -> dict[str, Any]:
    """Pool health for telemetry: up / broken (with retry time) / idle."""
    now = time.monotonic()
    return {
        "state": "up" if _pool is not None else ("broken" if now < _broken_until else "idle"),
        "workers": _size(),
        "up_for_s": round(now - _up_since, 1) if _up_since is not None else None,
        "retry_in_s": round(_broken_until - now, 1) if now < _broken_until else 0.0,
        "failures": _failures,
        "last_error": _last_error or None,
    }


def _pickle_path():
    from pathlib import Path

    from app.modules.cost_match import v2_adapter

    return Path(
        os.environ.get("OE_V2_INDEX_CACHE")
        or (Path(v2_adapter.__file__).resolve().parents[3] / "scripts" / "_v2_index_cache.pkl")
    )


def _worker_init(parent_dict_hash: str | None = None) -> None:
    """One-time per worker process: seat the index from the pickle.

    Workers import the matcher code from DISK. When that code was edited but the app was not
    restarted, a worker's dictionary hash differs from the parent's and it used to re-sign the whole
    corpus alone (memory exhaustion, 2026-11-23). Refuse instead - the app keeps matching on the
    in-process fallback and the breaker retries after its backoff (BUGHUNT F21)."""
    from app.modules.cost_match import v2_adapter

    if parent_dict_hash:
        from app.modules.cost_match.vocab import dict_hash

        mine = dict_hash()
        if mine != parent_dict_hash:
            raise RuntimeError(
                f"v2 pool worker: matcher code changed on disk (dict_hash {mine[:12]} != app "
                f"{parent_dict_hash[:12]}) - restart :7200 to load it"
            )
    cache = _pickle_path()
    if not cache.exists():
        raise RuntimeError(
            f"v2 pool worker: index pickle missing at {cache}; "
            "run scripts/_rebuild_pickle.py first"
        )
    v2_adapter.reset()
    idx = v2_adapter._load_pickle(cache)
    if idx is None or len(idx) <= 0:
        # _load_pickle returns None (not an exception) when the staged rows fail
        # the dict_hash/meta guard - honouring that silently is what let a
        # stale pickle empty-seat every worker while the ping blamed the pool.
        raise RuntimeError(
            f"v2 pool worker: pickle at {cache} seated 0 rows - stale "
            "dict_hash or missing meta.source; rebuild via "
            "scripts/_rebuild_pickle.py or POST /cost-match/_v2-reindex"
        )
    # _load_pickle only returns the index; without the seat the ping reads
    # an empty _index() and every worker still counts as dead.
    v2_adapter._swap_index(idx)


def _worker_ping() -> int:
    from app.modules.cost_match import v2_adapter

    return len(v2_adapter._index())


def _worker_propose(
    description: str,
    unit: str | None,
    bidder: str | None = None,
    allowed_catalogs: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Match one line inside the worker; returns the plain scored dict
    (``card_to_scored`` output travels the boundary - Decimal/str/list
    only, pickle-safe). ``allowed_catalogs`` is a frozenset of str (or
    None) so it crosses the boundary unchanged."""
    from app.modules.cost_match import v2_adapter

    card = v2_adapter.propose(description, unit, bidder=bidder, allowed_catalogs=allowed_catalogs)
    return v2_adapter.card_to_scored(card)


def _size() -> int:
    raw = os.environ.get("OE_V2_POOL") or ""
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n <= 0:
        n = min(4, (os.cpu_count() or 4) - 1)
    return max(1, n)


async def _reconcile_disk_cache() -> None:
    """Guarantee the on-disk pickle the workers are about to seat matches
    the live corpus.

    The app's in-process index seat is lazy (pool-break fallback only),
    so nothing else reconciles corpus drift into the disk cache - and
    workers seat whatever is on disk with no freshness check of their own
    ("the pickle is their whole world"). Cheap path: fingerprints equal ->
    one COUNT+MAX query (~50ms), zero index load, zero RAM. Drift path:
    load pickle, apply the delta, re-bake, DISCARD - the reconcile index
    is transient by construction, never retained by the app process.
    """
    from app.modules.cost_match import v2_adapter

    cache = _pickle_path()
    sidecar = cache.with_suffix(".dh")
    if not cache.exists() or not sidecar.exists():
        return  # missing: worker init already fails loud on this - unchanged
    staged = sidecar.read_text(encoding="utf-8").split()
    try:
        live_fp = await v2_adapter._corpus_fingerprint()
    except Exception:
        return  # DB unreachable: workers seat the staged truth, same as today
    if live_fp is None or len(staged) < 4 or staged[2:] == live_fp.split():
        return
    try:
        idx = await asyncio.to_thread(v2_adapter._load_pickle, cache)
    except Exception as exc:
        log.warning("v2 pool boot reconcile: corrupt/rejected cache (%s) - skipping", type(exc).__name__)
        return
    if idx is None:
        return  # staged rows failed the staged-row guards; workers fail loud
    try:
        added, removed = await v2_adapter._apply_corpus_delta(
            idx, " ".join(staged[3:])
        )
        if added or removed:
            baked = await asyncio.to_thread(v2_adapter._bake_pickle, idx, live_fp)
            log.info(
                "v2 pool boot reconcile: +%d -%d rows, re-baked %d",
                added, removed, baked,
            )
    except v2_adapter.ForeignCacheError:
        # The staged pickle was baked from a different corpus (e.g. a deploy
        # shipped another environment's cache): the id-diff cannot map it,
        # and applying it would gut the index then stamp the empty result
        # fresh. Rebuild honestly from the live DB - the same seat
        # ensure_loaded falls back to.
        from app.config import get_settings

        dsn = get_settings().database_url.replace(
            "postgresql+asyncpg://", "postgresql://"
        )
        fresh = await v2_adapter._load_db(dsn)
        baked = await asyncio.to_thread(
            v2_adapter._bake_pickle, fresh, live_fp
        )
        log.info(
            "v2 pool boot reconcile: foreign pickle - rebuilt %d rows "
            "from live corpus", baked,
        )
    except Exception:
        log.exception(
            "v2 pool boot reconcile failed - workers will seat the staged pickle"
        )


async def get_pool() -> ProcessPoolExecutor | None:
    """Boot the pool (initializer-seated indexes), or None while the breaker is open."""
    global _pool, _pool_lock, _backoff_s, _up_since
    if _breaker_open():
        return None
    if _pool is not None:
        return _pool
    if _pool_lock is None:
        _pool_lock = asyncio.Lock()
    async with _pool_lock:
        if _breaker_open():
            # Recheck INSIDE the lock: callers that queued while the first boot
            # failed would otherwise each pay a full spawn+pickle-load attempt -
            # measured as 3 failed boots in 2.3s under concurrent first lines.
            return None
        if _pool is not None:
            return _pool
        p: ProcessPoolExecutor | None = None
        try:
            await _reconcile_disk_cache()
            if sys.platform == "win32":
                # Console-window leak: the ERP runs consoleless (hidden
                # launcher), so multiprocessing's spawn of sys.executable
                # gives every parked worker its own black console window
                # (the C:\Python312\python.exe window operators saw the
                # moment a match ran). pythonw.exe is the same interpreter
                # minus the console subsystem - spawn it instead and the
                # workers can never show a window at all.
                import multiprocessing

                pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
                if os.path.exists(pythonw):
                    multiprocessing.set_executable(pythonw)
            from app.modules.cost_match.vocab import dict_hash

            p = ProcessPoolExecutor(
                max_workers=_size(), initializer=_worker_init, initargs=(dict_hash(),)
            )
            loop = asyncio.get_running_loop()
            # One ping per worker: forces every process through its
            # initializer now (a late boot error mid-run would look like a
            # line failure) and proves the index seated everywhere.
            counts = await asyncio.gather(
                *(loop.run_in_executor(p, _worker_ping) for _ in range(_size()))
            )
            if any(c <= 0 for c in counts):
                raise RuntimeError(f"v2 pool worker seated empty index: {counts}")
            log.info("v2 pool up: %d workers, index rows %s", _size(), counts)
            _pool = p
            _up_since = time.monotonic()
            _backoff_s = 0.0  # a healthy boot resets the backoff ladder
        except Exception as exc:
            log.exception(
                "v2 process pool failed to boot; match falls back to in-process propose"
            )
            # A half-built pool kept its spawned workers alive (hunt 2026-11-23) - shut it down.
            if p is not None:
                try:
                    p.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
            _trip(f"boot: {type(exc).__name__}: {exc}")
            return None
    return _pool


async def propose_pooled(
    description: str,
    unit: str | None,
    bidder: str | None = None,
    allowed_catalogs: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """One line's scored dict via the pool; None = take the fallback path."""
    if _breaker_open():
        return None
    pool = await get_pool()
    if pool is None:
        return None
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(pool, _worker_propose, description, unit, bidder, allowed_catalogs)
    except RuntimeError:
        # An intentional bounce (corpus mints drop the pool so workers
        # re-seat the fresh disk pickle) makes this submission land on a
        # shutting-down executor - "cannot schedule new futures". That is a
        # planned refresh, not a dead lane: retry once on the rebuilt pool
        # instead of poisoning _pool_broken for the process lifetime. A
        # genuine worker crash (BrokenProcessPool is a RuntimeError too)
        # retries onto the still-dead pool object and falls through to the
        # poison path exactly as before.
        pool = await get_pool()
        if pool is None:
            return None
        try:
            return await loop.run_in_executor(pool, _worker_propose, description, unit, bidder, allowed_catalogs)
        except Exception as exc:
            err: BaseException = exc
    except Exception as exc:
        err = exc
    log.exception("v2 pool proposal failed; breaker opens, in-process fallback until retry")
    _trip(f"propose: {type(err).__name__}: {err}", failed=pool)
    return None


def shutdown_pool() -> None:
    """Drop the pool (used by the app shutdown hook; Ctrl-C must not leave
    python subprocesses parked on the pickle)."""
    global _pool
    p, _pool = _pool, None
    if p is not None:
        try:
            p.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
