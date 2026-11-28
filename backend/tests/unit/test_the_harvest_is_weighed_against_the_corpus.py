"""The harvest is weighed against the corpus before anything is fed (2026-11-28).

`scripts/pairing/corpus_side.py` answers, read-only: which harvested bill lines the corpus
already holds as the same work, which are near, which are new, and what one observed median
per work would look like. These tests hold its rules: the euro restatement by tender year,
the median and its verdict (the same as the corpus's own median rows), and the order of the
match levels.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "pairing"))


@pytest.fixture
def cs():
    import corpus_side

    return corpus_side


def test_a_price_is_restated_in_euro_by_the_year_of_its_tender(cs):
    assert cs.to_eur(195.583, "100051") == pytest.approx(200.0)      # up to 2024: x2.0 / 1.95583
    assert cs.to_eur(195.583, "451934") == pytest.approx(200.0)      # the last number measured as 2024
    assert cs.to_eur(195.583, "451947") == pytest.approx(130.0)      # the first measured as 2025: x1.3 / 1.95583
    assert cs.to_eur(195.583, "537372") == pytest.approx(130.0)      # the last measured as 2025
    assert cs.to_eur(195.583, "561859") == 195.583                   # the first measured as 2026: as written
    assert (cs.year_of("100051"), cs.year_of("500000"), cs.year_of("600000")) == (2024, 2025, 2026)


def test_the_median_is_always_a_price_somebody_bid(cs):
    assert cs.observed_median([3.0, 1.0, 2.0]) == 2.0
    assert cs.observed_median([1.0, 2.0, 3.0, 4.0]) == 3.0           # even count: the upper middle, never a mean
    assert cs.observed_median([]) is None


def test_the_verdict_follows_the_rule_of_the_corpus_median_rows(cs):
    assert cs.verdict({"t1": [10.0]}) == ("thin", 10.0)                               # one tender
    assert cs.verdict({"t1": [10.0], "t2": [11.0]}) == ("thin", 11.0)                 # two tenders, fewer than three bids
    assert cs.verdict({"t1": [10.0, 10.5], "t2": [11.0], "t3": [12.0]})[0] == "consensus"
    assert cs.verdict({"t1": [10.0, 10.0], "t2": [40.0], "t3": [100.0]})[0] == "dispersed"
    # per tender first: five bids of one tender weigh as one voice
    assert cs.verdict({"t1": [1.0, 1.0, 1.0, 1.0, 1.0], "t2": [10.0], "t3": [11.0]})[1] == 10.0


class _NoSpecConflict:
    @staticmethod
    def specs_conflict(a, b):
        return bool(a and b and a != b)


def _row(fold, unit, roots, specs=(), action="BUILD", heads=(), rate=10.0, source="x"):
    return (fold, unit, frozenset(roots), frozenset(specs), action, frozenset(heads), rate, source)


def test_the_levels_same_text_then_same_roots_then_near_then_new(cs, monkeypatch):
    rows = [
        _row("изкоп с багер", "м3", {"a", "b"}, heads={"a"}),
        _row("нещо друго", "м3", {"c", "d", "e"}, specs={"diameter:110"}, heads={"c"}),
        _row("трето", "м2", {"f", "g", "h", "i", "j"}, heads={"f"}),
    ]
    monkeypatch.setattr(cs, "_IDX", cs.Index(rows))
    monkeypatch.setattr(cs, "_FOLD", (None, _NoSpecConflict))
    q = lambda fold, unit, roots, specs=(), action="BUILD", heads=(): (fold, unit, frozenset(roots), frozenset(specs), action, frozenset(heads))  # noqa: E731
    assert cs.match_one(q("изкоп с багер", "м3", {"zz"}))[:3] == (1, 1.0, [0])                       # the same text and unit
    assert cs.match_one(q("изкоп с багер", "м2", {"zz"}))[0] == 5                                    # the same text, another unit
    assert cs.match_one(q("изкоп с багер", "м2", {"zz"}))[3] is True                                 # ... and it says so
    assert cs.match_one(q("други думи", "м3", {"c", "d", "e"}, specs={"diameter:110"}))[:3] == (2, 1.0, [1])
    assert cs.match_one(q("други думи", "м3", {"c", "d", "e"}, specs={"diameter:50"}))[0] == 5       # the same roots, another size
    assert cs.match_one(q("почти", "м2", {"f", "g", "h", "i"}, heads={"f"}))[0] == 3                 # 4 of 5 roots: 89%
    assert cs.match_one(q("наполовина", "м2", {"f", "g", "h"}, heads={"f"}))[0] == 4                 # 3 of 5 roots: 75%
    assert cs.match_one(q("демонтаж", "м2", {"f", "g", "h", "i"}, action="DEMOLISH", heads={"f"}))[0] == 5
    assert cs.match_one(q("друга глава", "м2", {"f", "g", "h", "i"}, heads={"i"}))[0] == 5           # no shared head root
    assert cs.match_one(q("ново", "м2", {"x", "y"}))[0] == 5
