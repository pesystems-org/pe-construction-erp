"""The operator's web check (range -> midpoint) weighed against both prices of a median row (2026-11-29).

`scripts/pairing/web_check.py` only reads: a sample of rows and the ranges found for them.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "pairing"))


def test_a_range_with_vat_is_brought_to_the_corpus_footing():
    import web_check as wc

    assert wc.market(120.0, 240.0, "1") == (100.0, 200.0, 150.0)
    assert wc.market(100.0, 200.0, "0") == (100.0, 200.0, 150.0)
    assert wc.market(100.0, 200.0, "?") == (100.0, 200.0, 150.0)      # not said = taken as written


def test_answers_without_a_range_are_not_counted(tmp_path):
    import web_check as wc

    f = tmp_path / "a.txt"
    f.write_text("0|10|20|0\n1|-\n2|x\n3|30|20|0\n4|5|9|1\n", encoding="utf-8")
    a = wc.read_answers(f)
    assert a[0] == (10.0, 20.0, "0") and a[1] is None and a[2] is None and a[3] is None and a[4] == (5.0, 9.0, "1")


def test_which_price_stands_nearer_to_the_market_midpoint():
    import web_check as wc

    rows = [{"today": 10.0, "rebuilt": 30.0}, {"today": 10.0, "rebuilt": 30.0}, {"today": 14.0, "rebuilt": 16.0},
            {"today": 1.0, "rebuilt": 2.0}]
    s = wc.weigh(rows, {0: (8.0, 12.0, "0"), 1: (24.0, 36.0, "0"), 2: (10.0, 20.0, "0"), 3: (900.0, 1100.0, "0")})
    assert (s["nearer_today"], s["nearer_rebuilt"], s["tie"]) == (1, 1, 1)
    assert s["with_range"] == 3                                   # the fourth answer is about something else
    assert s["today_over_2x"] == 1 and s["rebuilt_over_2x"] == 1


def test_the_web_check_never_opens_the_database():
    src = (Path(__file__).resolve().parents[2] / "scripts" / "pairing" / "web_check.py").read_text(encoding="utf-8")
    assert "psycopg" not in src and "sqlalchemy" not in src
