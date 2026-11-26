"""V2 index - the signature store and cell recall.

Rows are bucketed by ``(object_family, unit_class)`` - the two fields a
cell key can pin without op-context. Op-class compatibility is cheap to
check at gate time and too branching for a bucket (``BOTH`` would need
triplicate indexing).

Recall is sized to the votable space, not the searchable space. The gate
vetoes (a) every familied row against an unfamilied query and (b) every
different-family row whose family the query never names - so widening a
familied query by bare root-overlap only enqueues rows that die at the
first gate step. Instead: familied queries recall their own family's
cells plus the cells of each family the query's words literally mention
(the mutual-mention escape's necessary condition); unfamilied queries
recall unfamilied rows sharing a root or the exact root-set - the only
rows that can survive ``family_unproven``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from app.modules.cost_match.gate import _CROSS_DIM_FAMILIES, admits_cell_key, gate
from app.modules.cost_match.sign import Signature


@dataclass
class CorpusRow:
    """One signed corpus row inside the index."""

    ref: Any
    sig: Signature
    rate: Any  # observed price (Decimal or None); the median reads this
    meta: dict


class SignatureIndex:
    """In-memory signature store: cell buckets + root-overlap widening."""

    def __init__(self) -> None:
        self._cells: dict[tuple, list[CorpusRow]] = defaultdict(list)
        self._unfamilied: list[CorpusRow] = []  # no object family resolved
        # Unfamilied-only postings: a familied row can never vote on an
        # unfamilied query (``family_unproven`` refuses it before the
        # roots-identity step), so widening an unfamilied query across the
        # familied corpus only enqueues dead candidates.
        self._unfamilied_posts: dict[str, list[CorpusRow]] = defaultdict(list)
        self._unfamilied_rootset: dict[frozenset, list[CorpusRow]] = defaultdict(list)
        # Identity map for the delta-seat lane: corpus drift (new inserts,
        # edits, deactivations) must be applyable without re-signing the
        # whole index. Rows key by their DB item id when meta carries it,
        # else by ref.
        self._by_item: dict[str, CorpusRow] = {}
        self._rows = 0

    def add(self, row: CorpusRow) -> None:
        key = (row.sig.object_family, row.sig.unit_class)
        if row.sig.object_family is None:
            self._unfamilied.append(row)
            for root in set(row.sig.word_roots):
                self._unfamilied_posts[root].append(row)
            rk = frozenset(
                set(row.sig.word_roots) - set(row.sig.locations or ())
            )
            if rk:
                self._unfamilied_rootset[rk].append(row)
        else:
            self._cells[key].append(row)
        self._by_item[str((row.meta or {}).get("item_id") or row.ref)] = row
        self._rows += 1

    def remove_by_item(self, item_id: str) -> bool:
        """Drop one seated row by item id - the delta seat's removal leg.

        ``oe_costs_item`` deactivates/updates rows continuously; a stale
        voter left seated keeps offering a dead price, so drift application
        removes before it re-adds.
        """
        row = self._by_item.pop(str(item_id), None)
        if row is None:
            return False
        if row.sig.object_family is None:
            try:
                self._unfamilied.remove(row)
            except ValueError:
                pass
            for root in set(row.sig.word_roots):
                bucket = self._unfamilied_posts.get(root)
                if bucket is not None:
                    try:
                        bucket.remove(row)
                    except ValueError:
                        pass
            rk = frozenset(
                set(row.sig.word_roots) - set(row.sig.locations or ())
            )
            bucket = self._unfamilied_rootset.get(rk)
            if bucket is not None:
                try:
                    bucket.remove(row)
                except ValueError:
                    pass
        else:
            bucket = self._cells.get(
                (row.sig.object_family, row.sig.unit_class)
            )
            if bucket is not None:
                try:
                    bucket.remove(row)
                except ValueError:
                    pass
        self._rows -= 1
        return True

    def __len__(self) -> int:
        return self._rows

    def rows(self) -> list[CorpusRow]:
        """Every seated row exactly once (cells + unfamilied; root postings are
        the same objects, so dedupe by id). Feeds the pickle re-bake lane -
        the on-disk cache must be writable from the live index, not only from
        the DB, or a dictionary bump can never heal the pool cache."""
        out: list[CorpusRow] = []
        seen: set[int] = set()
        for bucket in self._cells.values():
            for row in bucket:
                if id(row) not in seen:
                    seen.add(id(row))
                    out.append(row)
        for row in self._unfamilied:
            if id(row) not in seen:
                seen.add(id(row))
                out.append(row)
        return out

    def recall(self, q_sig: Signature, widen: bool = True) -> list[CorpusRow]:
        """Candidate rows for ``q_sig``, sized to the votable space.

        Familied query: its own family's cells (all unit-classes when the
        family is cross-dim - masonry/earthwork may vote across
        area<->volume; otherwise unit-compatible cells) plus the cells of
        each family the query's own words name - the mutual-mention escape
        can only fire when the row's family literally appears in the
        query's roots/residuals. Every other widened row dies at the
        ``family``/``family_unproven`` step, so it is never enqueued.

        Unfamilied query: only unfamilied rows can survive
        ``family_unproven``, so widening scans unfamilied postings (shared
        root) plus the exact root-set channel - not the whole corpus.
        """
        family, _op, unit = q_sig.cell_key()
        out: list[CorpusRow] = []
        seen: set[int] = set()

        def _push(rows: Iterable[CorpusRow]) -> None:
            for row in rows:
                if id(row) not in seen:
                    seen.add(id(row))
                    out.append(row)

        if family is not None:
            mentions = (
                set(q_sig.word_roots) | set(q_sig.residual_terms)
            ) - set(q_sig.locations or ())
            cross_dim = family in _CROSS_DIM_FAMILIES
            for (fam, uclass), rows in self._cells.items():
                if fam == family:
                    if (
                        uclass == unit
                        or uclass is None
                        or unit is None
                        or (widen and cross_dim)
                    ):
                        _push(rows)
                elif widen and fam in mentions:
                    _push(rows)
        elif widen:
            q_roots = set(q_sig.word_roots)
            for root in q_roots:
                _push(self._unfamilied_posts.get(root, ()))
            rk = frozenset(q_roots - set(q_sig.locations or ()))
            if rk:
                _push(self._unfamilied_rootset.get(rk, ()))
        return out


def voters_in(q_sig: Signature, rows: Iterable[CorpusRow]) -> list[CorpusRow]:
    """The rows that survive the gate - the voter cell.

    Same admission as ``gate(q_sig, row.sig).in_cell`` per row, computed cheaper
    (perf, 2026-11-23): a recall hands ~5,500 rows per line but only ~3,400
    distinct signatures, and gate() is a pure function of the two signatures -
    so each distinct signature is gated once. Before that, rows whose
    (family, op-class, unit-class) key already fails the key-only stages
    (gate.admits_cell_key) are dropped once per key, never per row. Order of
    the returned rows is the recall order, unchanged.
    """
    key_ok: dict[tuple, bool] = {}
    verdict: dict[Signature, bool] = {}
    out: list[CorpusRow] = []
    for row in rows:
        sig = row.sig
        key = (sig.object_family, sig.op_class, sig.unit_class)
        ok = key_ok.get(key)
        if ok is None:
            ok = key_ok[key] = admits_cell_key(q_sig, sig)
        if not ok:
            continue
        admitted = verdict.get(sig)
        if admitted is None:
            admitted = verdict[sig] = gate(q_sig, sig).in_cell
        if admitted:
            out.append(row)
    return out


def pricing_voters(voters: Iterable[CorpusRow], q_text: str | None = None) -> list[CorpusRow]:
    """The voter list the median prices over: every gate-admitted row.

    The verbatim-text narrowing that used to live here is retired:
    identical-SIGNATURE rows arbitrate inside :func:`book_median`, where
    the coherence gate sits - same-parsed-work rows price alone only when
    they agree on a price, and a diverged twin set yields to the whole
    cell's verdict. ``q_text`` is accepted for call-site compatibility
    and ignored.
    """
    return list(voters)


__all__ = ["CorpusRow", "SignatureIndex", "voters_in", "pricing_voters"]
