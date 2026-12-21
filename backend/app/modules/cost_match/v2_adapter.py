"""V2 adapter - translates :class:`ProposalCard` into the shapes the old
service/eval surface consumes, so the new pipeline can be measured
line-for-line against the old one before cutover.

The adapter builds its own :class:`SignatureIndex` from the same candidate
set the old matcher saw, signs lazily (cached by text+unit+dict_hash), and
never writes anything - a card out, nothing in.

Service wiring: :func:`ensure_loaded` bootstraps the process-local index
once (pickle cache fast path, ``oe_costs_item`` fallback with the explicit
BGN->EUR x1.3 fold), :func:`card_to_scored` shapes a card into the scored
dict ``CostMatchService._score_line`` returns. ``reload`` rebuilds the index
so corpus refreshes do not need a server restart.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from decimal import Decimal, InvalidOperation
from typing import Any

_log = logging.getLogger(__name__)
from pathlib import Path

from app.modules.cost_match.bidders import bidder_census, resolve_bidder
from app.modules.cost_match.index import CorpusRow, SignatureIndex
from app.modules.cost_match.match import ProposalCard, match_line
from app.modules.cost_match.sign import Signature, sign

_BGN_CODES = {"BGN", "BG"}
from app.modules.costs.currency import LEGACY_BGN_TO_EUR as _BGN_FOLD  # noqa: E402 - one BGN rule (F25)

_INDEX_CACHE_ENV = "OE_V2_INDEX_CACHE"
_DEFAULT_CACHE = (
    Path(__file__).resolve().parents[3] / "scripts" / "_v2_index_cache.pkl"
)

# What every index seat reads from ``oe_costs_item`` - the full seat, the
# delta lane and the offline bake share it, so no lane can sign a row
# without the provenance fields its company is resolved from.
_ROW_COLUMNS = (
    "id, code, description, unit, rate, currency, source, "
    "catalog_id::text AS catalog_id, "
    "metadata->'source_record' AS source_record, "
    "metadata->>'origin_ref' AS origin_ref, "
    "metadata->>'origin_note' AS origin_note"
)

# Meta keys a staged row must carry to be seated. The tuple is part of the
# cache's validity stamp: seating a new fact on rows re-bakes the cache
# instead of leaving a pickle that looks fresh and lacks it.
# ``catalog_id`` (audit phase 3): a row from an account's own catalog must be
# told apart from a shared market row at vote time. Part of the index stamp,
# so a pickle baked without it is stale and re-bakes.
_REQUIRED_META = ("source", "text", "bidder", "catalog_id")


class ForeignCacheError(RuntimeError):
    """The staged pickle was baked from a DIFFERENT corpus.

    ``_apply_corpus_delta`` maps staged rows to live rows by
    ``oe_costs_item.id``. A pickle shipped from another environment carries
    foreign ids: the diff removes every staged row and re-adds only rows
    updated since the bake stamp - on a foreign corpus that is usually
    ZERO rows, gutting the index and then stamping the empty result fresh.
    Refusing here routes callers to the honest full DB seat instead.
    """


def index_stamp() -> str:
    """Validity key of a baked index: the vocabulary plus the row-meta schema."""
    from hashlib import sha256

    from app.modules.cost_match.vocab import dict_hash

    return sha256(f"{dict_hash()}|{'|'.join(_REQUIRED_META)}".encode()).hexdigest()


# The live index is one pointer swapped atomically: builders assemble a
# fresh SignatureIndex OFF the event loop and swap it in whole. A reader
# mid-rebuild keeps serving the complete old index - never watches a
# corpus fill row by row, and never starves behind a seat loop that does
# not yield (measured live: a dict-bump re-sign of 137k rows on the loop
# froze every endpoint, /api/health included).
_INDEX: SignatureIndex = SignatureIndex()


def _index() -> SignatureIndex:
    return _INDEX


def _swap_index(idx: SignatureIndex) -> None:
    global _INDEX, _census
    _INDEX = idx
    _census = None


def index() -> SignatureIndex:
    """The process-local v2 signature index (rebuilt on demand)."""
    return _index()


_census: list[dict] | None = None


def _census_path() -> Path:
    return _cache_path().with_suffix(".bidders.json")


def bidders() -> list[dict]:
    """Companies with offers on the index the matcher runs on -
    ``{key, name, rows}``, largest first.

    Pool workers match on the disk pickle, and the app process seats its own
    copy only when a drawer needs it - so the census is baked beside the
    pickle and read from there, never a reason to load 260k rows into the
    app. A seated in-process index answers for itself (counted once per seat).
    """
    global _census
    if len(_index()):
        if _census is None:
            _census = bidder_census(_index().rows())
        return _census
    try:
        return json.loads(_census_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def register(ref, text: str, unit, rate, meta=None) -> None:
    """Sign ``text`` and seat it in the v2 index. Idempotent by ref."""
    m = dict(meta or {})
    global _census
    m.setdefault("text", text)
    m.setdefault("bidder", None)
    m.setdefault("catalog_id", None)
    _index().add(CorpusRow(ref=ref, sig=sign(text, unit), rate=rate, meta=m))
    _census = None


def propose(text: str, unit=None, chapter=None, bidder=None, allowed_catalogs=None) -> ProposalCard:
    """The v2 proposal for one bill line; ``bidder`` pins it to one company.

    ``allowed_catalogs`` (frozenset of catalog ids as str, or ``None`` for no
    restriction) keeps other accounts' confirmed prices out of this line's
    cell: shared market rows (no catalog) always count, catalog rows only when
    the catalog belongs to the caller's account.
    """
    from app.modules.accounts.scope import voter_allowed_for

    return match_line(text, unit, _index(), chapter, bidder, voter_filter=voter_allowed_for(allowed_catalogs))


def reset() -> None:
    """Drop the index (between corpora / test cases)."""
    _swap_index(SignatureIndex())


def signature_of(text: str, unit=None, chapter=None) -> Signature:
    """Sign without matching - the re-sign lane's entry point."""
    return sign(text, unit, chapter)


_loaded = False
_load_lock: asyncio.Lock | None = None


def _cache_path() -> Path:
    return Path(os.environ.get(_INDEX_CACHE_ENV) or _DEFAULT_CACHE)


def _load_pickle(path: Path) -> SignatureIndex | None:
    """Validate the staged rows and return them as a fresh index, or None.

    The pickle bakes signatures under the dictionary that wrote it. After a
    dictionary bump those signatures are wrong silently - word_roots,
    families, residuals all carry yesterday's vocabulary - so a staged row
    whose dict_hash disagrees with the runtime invalidates the WHOLE cache:
    seating a subset would under-recall without any visible error. The DB
    lane re-signs every row live and is the honest fallback.

    Uses a strict allowlist ``Unpickler`` (no dynamic imports, only
    ``CorpusRow``, ``Signature``, and ``Decimal``) so a tampered cache file
    cannot execute arbitrary code during deserialization.
    """
    import copyreg
    import pickle

    from app.modules.cost_match.sign import Signature as _Sig

    _ALLOWED_GLOBALS: dict[tuple[str, str], object] = {
        ("app.modules.cost_match.index", "CorpusRow"): CorpusRow,
        ("app.modules.cost_match.sign", "Signature"): _Sig,
        ("decimal", "Decimal"): Decimal,
    }

    class _SafeIndexUnpickler(pickle.Unpickler):
        def find_class(self, module: str, name: str) -> object:
            obj = _ALLOWED_GLOBALS.get((module, name))
            if obj is None:
                raise pickle.UnpicklingError(f"Disallowed pickle global: {module!r}.{name!r}")
            return obj

    copyreg.clear_extension_cache()
    _snap_row = dict(CorpusRow.__dict__)
    _snap_sig = dict(_Sig.__dict__)
    _slot_attrs = ("__name__", "__qualname__", "__module__")
    _snap_row_slots = {a: getattr(CorpusRow, a) for a in _slot_attrs}
    _snap_sig_slots = {a: getattr(_Sig, a) for a in _slot_attrs}
    try:
        with path.open("rb") as f:
            staged = _SafeIndexUnpickler(f).load()
    finally:
        # Defeat class-level BUILD opcode mutation of heap types (dict + type slots).
        for cls_obj, snap, slot_snap in (
            (CorpusRow, _snap_row, _snap_row_slots),
            (_Sig, _snap_sig, _snap_sig_slots),
        ):
            for attr, val in slot_snap.items():
                if getattr(cls_obj, attr) != val:
                    try:
                        setattr(cls_obj, attr, val)
                    except (AttributeError, TypeError):
                        pass
            for attr, val in snap.items():
                if attr in ("__dict__", "__weakref__"):
                    continue
                if cls_obj.__dict__.get(attr) is not val:
                    try:
                        setattr(cls_obj, attr, val)
                    except (AttributeError, TypeError):
                        pass
            for attr in list(cls_obj.__dict__.keys()):
                if attr not in snap:
                    try:
                        delattr(cls_obj, attr)
                    except (AttributeError, TypeError):
                        pass
    if not isinstance(staged, list):
        raise pickle.UnpicklingError("Index cache root must be a list")
    from app.modules.cost_match.vocab import dict_hash

    current = dict_hash()
    for row in staged:
        if (
            type(row) is not CorpusRow
            or type(row.sig) is not _Sig
            or type(row.meta) is not dict
            or (row.rate is not None and type(row.rate) is not Decimal)
        ):
            raise pickle.UnpicklingError("Index cache row failed type validation")
        if row.sig.dict_hash != current:
            return None
        # Meta-schema bumps invalidate the same way: a staged row written
        # before ``source``/``text``/``bidder`` was seated cannot prove its
        # provenance, its verbatim claim or whose offer it is, so the whole
        # cache is stale even when every signature is current.
        meta = row.meta
        if any(key not in meta for key in _REQUIRED_META):
            return None
    idx = SignatureIndex()
    for row in staged:
        idx.add(row)
    return idx


def _row_to_corpus_row(r) -> CorpusRow:
    """One fetched ``oe_costs_item`` row -> signed CorpusRow (BGN fold +
    signature + provenance meta). Shared by the full seat and the delta
    lane so both mint identical signatures."""
    try:
        rate = Decimal(str(r["rate"])) if r["rate"] else None
    except (InvalidOperation, ValueError):
        rate = None
    if rate is not None and (r["currency"] or "").upper() in _BGN_CODES:
        rate = rate * _BGN_FOLD
    return CorpusRow(
        ref=r["code"] or str(r["id"]),
        sig=sign(r["description"], r["unit"]),
        rate=rate,
        meta={
            "unit": r["unit"],
            "text": r["description"],
            "item_id": str(r["id"]),
            "currency": r["currency"],
            "source": r["source"],
            "catalog_id": (r.get("catalog_id") or None) if hasattr(r, "get") else None,
            "bidder": resolve_bidder({
                "source_record": r.get("source_record"),
                "origin_ref": r.get("origin_ref"),
                "origin_note": r.get("origin_note"),
            }),
        },
    )


def _sign_row_chunk(chunk: list[dict[str, Any]]) -> list[CorpusRow]:
    """Worker entry point: sign a chunk of plain row dicts into CorpusRows."""
    return [_row_to_corpus_row(r) for r in chunk]


def _build_index(
    rows,
    *,
    workers: int | None = None,
    min_parallel_rows: int = 5000,
) -> SignatureIndex:
    """Sign+seat fetched ``oe_costs_item`` rows into a FRESH index.

    Runs in a worker thread (or across ``ProcessPoolExecutor`` workers for
    large offline bakes): 276k x sign() is ~8 minutes single-core. Parallel
    chunks preserve exact original row order and fall back cleanly to the
    single-process loop if spawning workers is unavailable.
    """
    if workers is None:
        try:
            workers = int(os.environ.get("OE_BAKE_WORKERS") or 1)
        except ValueError:
            workers = 1

    total = len(rows)
    if workers > 1 and total >= min_parallel_rows:
        from concurrent.futures import ProcessPoolExecutor

        plain_rows = [r if isinstance(r, dict) else dict(r) for r in rows]
        n_chunks = min(total, max(workers, workers * 4))
        chunk_size = (total + n_chunks - 1) // n_chunks
        chunks = [
            plain_rows[i : i + chunk_size] for i in range(0, total, chunk_size)
        ]
        try:
            idx = SignatureIndex()
            seated = 0
            with ProcessPoolExecutor(max_workers=workers) as pool:
                for signed_chunk in pool.map(_sign_row_chunk, chunks):
                    for crow in signed_chunk:
                        idx.add(crow)
                    seated += len(signed_chunk)
                    if seated % 25000 < len(signed_chunk) or seated == total:
                        _log.info("v2 re-sign (%dw): %d/%d rows", workers, seated, total)
            return idx
        except Exception:
            _log.warning(
                "v2 parallel bake (%dw) failed; falling back to single-process",
                workers,
                exc_info=True,
            )

    idx = SignatureIndex()
    for n, r in enumerate(rows, 1):
        idx.add(_row_to_corpus_row(r))
        if n % 25000 == 0:
            _log.info("v2 re-sign: %d/%d rows", n, total)
    return idx


async def _apply_corpus_delta(
    idx: SignatureIndex, baked_max_ts: str
) -> tuple[int, int]:
    """Apply corpus drift onto a seated pickle index.

    The fingerprint gate fires on ANY row change; on a continuously fed
    corpus that means permanent full re-signs for a handful of landed
    rows. This lane pays only the delta: rows deactivated since the bake
    are removed (dead prices may not keep voting), rows inserted or
    updated since the bake's ``max(updated_at)`` are removed-then-re-signed
    in place. ``(added, removed)`` counts are returned for the log.
    """
    import asyncpg

    from app.config import get_settings

    # The live-id diff is only safe when staged rows carry their DB item id
    # (the removal leg matches by it). A pickle baked before item_id was
    # seated keys _by_item on display refs instead - diffing those against
    # live ids would gut the index. Refuse the delta; the DB seat is honest.
    if any("item_id" not in (r.meta or {}) for r in idx.rows()):
        raise RuntimeError(
            "v2 delta-seat refused: staged rows lack meta.item_id"
        )

    dsn = get_settings().database_url.replace(
        "postgresql+asyncpg://", "postgresql://"
    )
    from datetime import datetime

    conn = await asyncpg.connect(dsn)
    try:
        live_ids = {
            str(r["id"])
            for r in await conn.fetch(
                "SELECT id FROM oe_costs_item "
                "WHERE is_active AND description IS NOT NULL"
            )
        }
        changed = await conn.fetch(
            f"SELECT {_ROW_COLUMNS} "
            "FROM oe_costs_item WHERE is_active AND description IS NOT NULL "
            "AND updated_at > $1",
            datetime.fromisoformat(baked_max_ts),
        )
    finally:
        await conn.close()

    staged_ids = set(idx._by_item)
    if staged_ids and (
        staged_ids.isdisjoint(live_ids)
        or (len(staged_ids) >= 100 and len(staged_ids & live_ids) < int(0.8 * len(staged_ids)))
    ):
        raise ForeignCacheError(
            "staged index does not match the live corpus item_id set "
            f"(overlap {len(staged_ids & live_ids)}/{len(staged_ids)}) - "
            "pickle was baked from a different database"
        )
    removed = sum(
        1
        for item_id in list(idx._by_item)
        if item_id not in live_ids and idx.remove_by_item(item_id)
    )
    added = 0
    for r in changed:
        idx.remove_by_item(str(r["id"]))
        idx.add(_row_to_corpus_row(r))
        added += 1
    return added, removed


async def _corpus_fingerprint() -> str | None:
    """Cheap corpus-content stamp: ``<row_count> <max(updated_at)>``.

    The pickle's validity key is the vocabulary ``dict_hash`` - corpus
    writes (feeds, deactivations, edits) leave it untouched, so a baked
    index can silently under-recall every row minted after the bake
    (measured 2026-11-03: 5,484 verbatim-feed rows invisible post-restart
    because the 05:09 pickle still read "fresh"). The sidecar now carries
    this stamp alongside the dict_hash; a mismatch invalidates the cache
    the same way a dictionary bump does - the DB lane is the honest seat.
    """
    import asyncpg

    from app.config import get_settings

    dsn = get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        n, mx = await conn.fetchrow(
            "SELECT count(*), coalesce(max(updated_at)::text,'') "
            "FROM oe_costs_item WHERE is_active AND description IS NOT NULL"
        )
    finally:
        await conn.close()
    return f"{n} {mx}"


async def _load_db(dsn: str) -> SignatureIndex:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            f"SELECT {_ROW_COLUMNS} "
            "FROM oe_costs_item WHERE is_active AND description IS NOT NULL"
        )
    finally:
        await conn.close()
    return await asyncio.to_thread(_build_index, rows)


async def ensure_loaded() -> SignatureIndex:
    """Seat the corpus once: pickle cache first, ``oe_costs_item`` else."""
    global _loaded, _load_lock
    if _load_lock is None:
        _load_lock = asyncio.Lock()
    async with _load_lock:
        if _loaded or len(_index()):
            _loaded = True
            return _index()
        cache = _cache_path()
        idx: SignatureIndex | None = None
        if cache.exists():
            # Corpus-content gate before unpickling: the baked row set must
            # equal today's active corpus, not just today's vocabulary. A
            # stale/missing sidecar stamps "unknown" and fails closed into
            # the DB lane - never a silently smaller index.
            staged_fp = (cache.with_suffix(".dh").read_text(
                encoding="utf-8").split() or []) if cache.with_suffix(".dh").exists() else []
            try:
                live_fp = await _corpus_fingerprint()
            except Exception:
                live_fp = None
            cache_fresh = (
                live_fp is not None
                and len(staged_fp) >= 4
                and staged_fp[2:] == live_fp.split()
            )
            if cache_fresh:
                try:
                    idx = await asyncio.to_thread(_load_pickle, cache)
                except Exception as exc:
                    _log.warning("v2 ensure_loaded: corrupt/rejected cache (%s) - rebuilding from DB", type(exc).__name__)
                    idx = None
            elif live_fp is not None and len(staged_fp) >= 4:
                # Corpus drifted since the bake, but the signatures under the
                # pickle are still current (dict_hash validates per row inside
                # _load_pickle). Drift is bounded - a feeder lands a handful of
                # rows between bakes - so seat the staged index and apply only
                # the delta: deactivate missing items, re-sign updated/inserted
                # ones. Never re-sign 259k rows because 5 landed.
                _log.info(
                    "v2 ensure_loaded: corpus fingerprint drift "
                    "(staged=%s live=%s) - pickle seat + delta apply",
                    " ".join(staged_fp[2:]) or "none", live_fp,
                )
                try:
                    idx = await asyncio.to_thread(_load_pickle, cache)
                except Exception as exc:
                    _log.warning("v2 ensure_loaded: corrupt/rejected cache (%s) - rebuilding from DB", type(exc).__name__)
                    idx = None
                if idx is not None:
                    baked_ts = " ".join(staged_fp[3:])
                    try:
                        added, removed = await _apply_corpus_delta(idx, baked_ts)
                        _log.info(
                            "v2 ensure_loaded: delta applied "
                            "(+%d -%d rows)", added, removed,
                        )
                        if added or removed:
                            # Disk must reflect the seated truth - otherwise
                            # the .dh claims a fingerprint the pickle lacks
                            # and the next boot silently loses the delta.
                            baked = await asyncio.to_thread(
                                _bake_pickle, idx, live_fp
                            )
                            _log.info(
                                "v2 ensure_loaded: delta re-baked disk cache (%d rows)",
                                baked,
                            )
                    except Exception:
                        _log.exception(
                            "v2 ensure_loaded: delta apply failed - DB seat"
                        )
                        idx = None
            else:
                _log.info(
                    "v2 ensure_loaded: corpus fingerprint mismatch "
                    "(staged=%s live=%s) - DB seat",
                    " ".join(staged_fp[2:]) or "none", live_fp,
                )
        if idx is None:
            from app.config import get_settings

            dsn = get_settings().database_url
            dsn = dsn.replace("postgresql+asyncpg://", "postgresql://")
            _log.info(
                "v2 ensure_loaded: pickle missing/stale - re-signing corpus in worker thread"
            )
            idx = await _load_db(dsn)
            # The DB seat happened BECAUSE the disk cache was missing or
            # stale - and pool workers read ONLY the disk. Leaving the stale
            # file un-baked means every worker boot re-invalidates it and
            # dies (BrokenProcessPool), which parks all matching in-process:
            # GIL-bound match_line then starves every HTTP request, exports
            # included (measured: pool death -> 40-66s export stalls).
            # Disk must follow RAM here exactly as it does in reload().
            try:
                fp = await _corpus_fingerprint()
                baked = await asyncio.to_thread(_bake_pickle, idx, fp)
                _log.info("v2 ensure_loaded: DB seat re-baked disk cache (%d rows)", baked)
            except Exception:
                _log.exception("v2 ensure_loaded: could not re-bake disk cache - pool workers will keep failing to boot")
        _swap_index(idx)
        _loaded = True
        return _index()


def _bake_pickle(idx: SignatureIndex, corpus_fp: str | None = None) -> int:
    """Write the live index back to the disk cache, atomically.

    Without this lane the RAM index and the disk pickle drift forever:
    ``reload()`` re-signed the process but workers read only the pickle, so
    every dictionary bump left the pool seating a stale (rejected) index -
    measured live: all 137,372 staged rows invalidated, pool dead. Disk must
    follow RAM.
    """
    import pickle

    rows = idx.rows()
    dest = _cache_path()
    tmp = dest.with_suffix(".pkl.new")
    tmp.write_bytes(pickle.dumps(rows))
    tmp.replace(dest)
    # Sidecar freshness marker: the lifecycle probes one line instead of
    # unpickling 137k rows to answer "is this cache under today's dict?".
    # Fields: <dict_hash> <rows> <corpus fingerprint: count + max updated_at>.
    # The corpus half is what makes the pickle self-invalidating across
    # feeds/deactivations - vocabulary alone cannot see a row-set change.
    # A missing fingerprint stamps "unknown" and fails closed (cache read
    # as stale, DB seat) - never a silently stale index.
    dest.with_suffix(".dh").write_text(
        "%s %d %s" % (index_stamp(), len(rows), corpus_fp or ""), encoding="utf-8"
    )
    # The company census rides the same bake: it describes exactly the rows
    # the workers will seat, so the picker can never offer a company the
    # matcher cannot find.
    _census_path().write_text(
        json.dumps(bidder_census(rows), ensure_ascii=False), encoding="utf-8"
    )
    return len(rows)


async def reload() -> int:
    """Re-sign the live corpus into a fresh index (no server restart), then
    re-bake the disk cache so pool workers seat the SAME index."""
    global _loaded
    reset()
    _loaded = False
    idx = await ensure_loaded()
    try:
        fp = await _corpus_fingerprint()
        baked = await asyncio.to_thread(_bake_pickle, idx, fp)
        _log.info("v2 reindex: %d rows seated, disk cache re-baked", baked)
    except Exception:
        _log.exception("v2 reindex: index seated but pickle re-bake failed")
    return len(idx)


_RUNG_TIER = {
    "cell_median": "high_confidence",
    "single_voter": "needs_review",
    "diverged": "unmatched",
    "unresolved": "unmatched",
}
_RUNG_CONFIDENCE = {
    "cell_median": Decimal("0.9"),
    "single_voter": Decimal("0.55"),
    "diverged": Decimal("0"),
    "unresolved": Decimal("0"),
}
_PLACES = Decimal("0.0001")


def card_to_scored(card: ProposalCard) -> dict:
    """Shape a v2 :class:`ProposalCard` into the ``_score_line`` result dict.

    Rungs map to display tiers: a gate-verified pool median is
    ``high_confidence`` (or ``exact`` when a voter is a verbatim twin), a
    lone voter is ``needs_review``, diverged/unresolved offer nothing.
    """
    tier = _RUNG_TIER.get(card.rung, "unmatched")
    reasons = list(card.reasons)
    if card.rung == "cell_median" and "exact_text" in reasons:
        tier = "exact"
    conf = _RUNG_CONFIDENCE.get(card.rung, Decimal("0"))
    voters = list(card.voters)
    median_voter = next(
        (r for r in voters if r.rate is not None and r.rate == card.median_rate),
        voters[0] if voters else None,
    )
    alternatives = []
    for row in voters[:10]:
        meta = row.meta or {}
        alternatives.append(
            {
                "cost_item_id": meta.get("item_id") or row.ref,
                "code": str(row.ref if meta.get("item_id") else ""),
                "description": str(meta.get("text") or ""),
                "unit": str(meta.get("unit") or ""),
                "rate": None if row.rate is None else format(row.rate, "f"),
                "currency": "EUR",
                "quotation_rate": None,
                "quotation_currency": "",
                "confidence": format(conf, "f"),
                "band": "high" if tier in ("exact", "high_confidence") else "low",
                "reason_codes": reasons,
                "matched_tokens": [],
                "unmatched_tokens": [],
                "in_pool": True,
                "canonical_work": None,
                "evidence_description": str(meta.get("text") or ""),
                "work_context": [],
                "price_as_of": "",
                "reference": False,
            }
        )
    return {
        "tier": tier,
        "confidence": conf.quantize(_PLACES),
        "tie": False,
        "hint_code": card.rung,
        "reason_codes": reasons + [f"v2_{card.rung}", f"v2_{card.provenance}"],
        "factors": {f"v2_{card.rung}": 1.0},
        "alternatives": alternatives,
        "suggested_cost_item_id": (
            (median_voter.meta or {}).get("item_id") if median_voter else None
        ),
        "suggested_code": str(median_voter.ref) if median_voter else "",
        "suggested_description": (
            str((median_voter.meta or {}).get("text") or "") if median_voter else ""
        ),
        "suggested_unit": (
            str((median_voter.meta or {}).get("unit") or "") if median_voter else ""
        ),
        "suggested_rate": card.median_rate,
        "suggested_currency": "EUR" if card.median_rate is not None else "",
    }


__all__ = ["register", "propose", "reset", "signature_of", "index", "bidders",
           "index_stamp", "ensure_loaded", "reload", "card_to_scored", "ProposalCard"]
