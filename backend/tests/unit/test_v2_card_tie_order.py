"""v2 drawer order is a pure function of the rows (BUGHUNT F26, 2026-11-24).

Equal relevance scores kept the recall order, which shifts with hash seeds and index build paths:
4 of 600 probe lines showed a different alternatives tail between two runs. Ties now break on code,
item id, then rate.
"""

from __future__ import annotations

import random
from decimal import Decimal

from app.modules.cost_match.index import CorpusRow
from app.modules.cost_match.match import _card
from app.modules.cost_match.sign import sign

TEXT = "Изкоп с багер в земни почви"


def _rows() -> list[CorpusRow]:
    s = sign(TEXT, "м3")
    return [
        CorpusRow(ref=f"C{i:03d}", sig=s, rate=Decimal("6.50"), meta={"item_id": f"id{i}", "text": TEXT, "unit": "м3"})
        for i in range(12)
    ]


def test_equal_score_rows_come_out_in_one_order_whatever_the_recall_order() -> None:
    q = sign(TEXT, "м3")
    base = _rows()
    orders = set()
    for seed in range(5):
        rows = list(base)
        random.Random(seed).shuffle(rows)
        card = _card(q, rows, provenance="test", score=1.0, q_text=TEXT, q_unit="м3")
        orders.add(tuple(r.ref for r in card.voters))
    assert len(orders) == 1
    assert next(iter(orders)) == tuple(f"C{i:03d}" for i in range(12))
