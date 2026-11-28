"""Rebuilding a median row changes a price people already use - so it is counted first (2026-11-28).

`scripts/pairing/refresh_preflight.py` is read-only. These tests hold its three decisions for one
median row: it stays when the harvest holds nothing for its work, when the harvest knows fewer
tenders than the row was built from, and when the harvest's tenders disagree; otherwise the new
price is the observed median of the tender medians.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "pairing"))


def test_what_happens_to_one_median_row():
    import refresh_preflight as rp

    assert rp.decide(3, {}) == ("the harvest holds no bid for this work", None)
    assert rp.decide(5, {"a": 10.0, "b": 11.0}) == ("the harvest knows fewer tenders than the row", None)
    assert rp.decide(1, {"a": 10.0}) == ("the harvest knows fewer tenders than the row", None)      # one tender confirms nothing
    assert rp.decide(2, {"a": 19.0, "b": 61.0}) == ("the harvest's tenders disagree", None)
    assert rp.decide(2, {"a": 10.0, "b": 11.0, "c": 12.0}) == ("rebuilt", 11.0)                    # a price somebody bid


def test_how_far_a_new_price_lands_is_counted_the_same_up_and_down():
    import refresh_preflight as rp

    assert rp.band(1.005) == rp.band(1 / 1.005) == "the same (within 1%)"
    assert rp.band(1.08) == "within 10%" and rp.band(1 / 1.25) == "10% to 30%"
    assert rp.band(1.54) == rp.band(0.65) == "30% to 2x"
    assert rp.band(3.0) == rp.band(0.2) == "over 2x"


def test_the_preflight_opens_the_database_read_only():
    src = (Path(__file__).resolve().parents[2] / "scripts" / "pairing" / "refresh_preflight.py").read_text(encoding="utf-8")
    assert "set_session(readonly=True)" in src
    assert not any(w in src.lower() for w in ("insert into", "update oe_", "delete from", "corpus_write"))
