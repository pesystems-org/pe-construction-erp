"""Phase 3: the v2 engine never lets another account's confirmed price vote.

Builds a tiny SignatureIndex with one shared market row and one row from a
foreign catalog for the same work, then matches once with and once without
the voter filter. Without it both vote; with it the foreign row is gone from
voters AND alternatives.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from app.modules.accounts.scope import voter_allowed_for
from app.modules.cost_match.index import CorpusRow, SignatureIndex
from app.modules.cost_match.match import match_line
from app.modules.cost_match.sign import sign


def _row(ref: str, text: str, unit: str, rate: str, catalog_id: str | None) -> CorpusRow:
    return CorpusRow(
        ref=ref,
        sig=sign(text, unit),
        rate=Decimal(rate),
        meta={"text": text, "unit": unit, "item_id": ref, "source": "t", "bidder": None, "catalog_id": catalog_id},
    )


def _all_refs(card) -> set[str]:
    return {r.ref for r in card.voters} | {r.ref for r in card.alternatives}


def test_foreign_catalog_rows_cannot_vote_or_appear():
    text, unit = "Изкоп в земни почви, вкл. товарене и депониране", "м3"
    foreign = str(uuid.uuid4())
    idx = SignatureIndex()
    idx.add(_row("shared-1", text, unit, "8.84", None))
    idx.add(_row("shared-2", text, unit, "9.10", None))
    idx.add(_row("foreign-1", text, unit, "99.00", foreign))

    unfiltered = match_line(text, unit, idx)
    assert "foreign-1" in _all_refs(unfiltered)

    filtered = match_line(text, unit, idx, voter_filter=voter_allowed_for(frozenset()))
    refs = _all_refs(filtered)
    assert "foreign-1" not in refs
    assert {"shared-1", "shared-2"} <= refs or filtered.rung != "unresolved"

    own = match_line(text, unit, idx, voter_filter=voter_allowed_for(frozenset({foreign})))
    assert "foreign-1" in _all_refs(own)
