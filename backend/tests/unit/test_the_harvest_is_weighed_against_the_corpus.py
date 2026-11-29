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
    assert cs.to_eur(195.583, "100051") == pytest.approx(130.0)      # every lev year: x1.3 / 1.95583 (2026-11-29)
    assert cs.to_eur(195.583, "451934") == pytest.approx(130.0)      # the last number measured as 2024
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


def _cluster(tenders, median, unit="м2", roots=("a", "b"), verdict="consensus"):
    votes = {str(100000 + i): v for i, v in enumerate(tenders)}
    return {"text": "Доставка и полагане на нещо ново", "raw_unit": unit, "votes": votes, "n_texts": 1, "bids": len(tenders) + 1,
            "tenders": len(tenders), "verdict": verdict, "median": median, "low": min(tenders), "high": max(tenders),
            "q": ("доставка и полагане на нещо ново", unit, frozenset(roots), frozenset(), "BUILD", frozenset())}


def test_only_new_work_confirmed_by_two_tenders_and_not_under_one_euro_is_written(cs, tmp_path):
    clusters = [
        _cluster([10.0, 12.0, 11.0], 11.0),                      # goes
        _cluster([10.0], 10.0, roots=("c",)),                    # one tender: waits
        _cluster([0.4, 0.6], 0.6, roots=("d",)),                 # under 1 euro: stays out
        _cluster([10.0, 12.0], 12.0, unit="", roots=("e",)),     # no unit written: stays out
    ]
    out = cs.write_seed(clusters, tmp_path / "seed.json", "2026-11-28")
    assert out["rows"] == 1 and out["distinct_codes"] == 1
    assert out["held_outside"] == {"one tender only - waits for a second": 1, "median under 1 euro": 1, "no unit written": 1}
    import json

    row = json.loads((tmp_path / "seed.json").read_text(encoding="utf-8"))[0]
    assert row["money"] == {"amount": 11.0, "currency": "EUR", "vatIncluded": False, "asOf": "2026-11-28"}
    assert row["origin"]["ref"] == "eop:100002"                  # the tender whose median IS the price
    votes = row["source_record"]["median_of"]["votes"]
    assert votes == {"100000": 10.0, "100001": 12.0, "100002": 11.0}
    assert cs.observed_median(votes.values()) == row["money"]["amount"]      # the median can be counted again from the row


def test_the_same_work_keeps_its_code_so_a_later_run_updates_the_row(cs):
    a = _cluster([10.0, 12.0], 12.0)
    b = _cluster([10.0, 12.0, 14.0, 9.0], 12.0)                  # more tenders later, the same work
    other = _cluster([10.0, 12.0], 12.0, roots=("a", "z"))
    assert cs.seed_code(a["q"]) == cs.seed_code(b["q"]) != cs.seed_code(other["q"])
    assert cs.seed_code(a["q"]).startswith("MED-") and len(cs.seed_code(a["q"])) == 16


def test_two_tenders_that_disagree_are_not_a_confirmation(cs, tmp_path):
    assert cs.tenders_agree({"a": 10.0, "b": 12.0}, 12.0) is True          # 10 is within 30% of 12
    assert cs.tenders_agree({"a": 19.0, "b": 61.0}, 61.0) is False         # two tenders, two prices
    assert cs.tenders_agree({"a": 10.0, "b": 11.0, "c": 12.0, "d": 60.0}, 12.0) is True   # 3 of 4 agree
    clusters = [_cluster([19.0, 61.0], 61.0, roots=("p",), verdict="thin"), _cluster([10.0, 12.0], 12.0, roots=("q",), verdict="thin")]
    out = cs.write_seed(clusters, tmp_path / "seed.json", "2026-11-28")
    assert out["rows"] == 1 and out["held_outside"] == {"2+ tenders that disagree (no confirmation)": 1}


def test_a_fragment_is_not_a_work(cs, tmp_path):
    frag = _cluster([10.0, 11.0], 11.0, roots=("r",))
    frag["text"] = "Също – ф40 мм"
    out = cs.write_seed([frag], tmp_path / "seed.json", "2026-11-28")
    assert out["rows"] == 0 and out["held_outside"] == {"text is a fragment (fewer than two words)": 1}


def test_the_unit_goes_in_as_a_measure_and_sums_and_price_labels_stay_out(cs, tmp_path):
    import json

    per_lev = _cluster([10.0, 11.0], 11.0, unit="лв/м2", roots=("s",))
    lump = _cluster([400000.0, 430000.0], 430000.0, unit="глб. сума", roots=("t",))
    label = _cluster([10.0, 11.0], 11.0, roots=("u",))
    label["text"] = "Цена за изпълнение на строително-монтажни работи"
    out = cs.write_seed([per_lev, lump, label], tmp_path / "seed.json", "2026-11-28")
    assert out["rows"] == 1
    assert out["held_outside"] == {"the unit is a lump sum": 1, "the text names a price, not a work": 1}
    assert json.loads((tmp_path / "seed.json").read_text(encoding="utf-8"))[0]["unit"] == "м2"
    assert cs.written_unit("лв./бр.") == "бр." and cs.written_unit("м3") == "м3"


def test_a_currency_is_not_a_unit_of_measure(cs, tmp_path):
    out = cs.write_seed([_cluster([10.0, 11.0], 11.0, unit="лв.", roots=("v",)), _cluster([10.0, 11.0], 11.0, unit="час/лв", roots=("w",))],
                        tmp_path / "seed.json", "2026-11-28")
    assert out["rows"] == 0 and out["held_outside"] == {"the unit is a lump sum": 2}


def test_one_lev_factor_for_every_year_in_the_seed_builder_and_in_the_feed_lane(cs):
    """Operator ruling 2026-11-29: x1.3 everywhere. A 2024 tender and a 2025 tender that wrote the
    same lev price give the same euro price - before, the 2024 one stood 1.54x above."""
    import importlib
    import sys
    from pathlib import Path

    assert cs.to_eur(100.0, "100051") == cs.to_eur(100.0, "500000") == pytest.approx(100.0 * 1.3 / 1.95583)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    lane = importlib.import_module("feed_tender_prices")
    assert lane.BGN_UPLIFT == 1.3 == cs.UPLIFT[2024] == cs.UPLIFT[2025]
    src = Path(lane.__file__).read_text(encoding="utf-8")
    assert "2.0 if" not in src                                       # no year-aware x2.0 left in the lane


def test_the_seed_builder_does_not_weigh_the_harvest_against_its_own_rows():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "scripts" / "pairing" / "corpus_side.py").read_text(encoding="utf-8")
    assert "coalesce(metadata->>'learned_from', '') <> %s" in src and "(OWN_LANE,)" in src


def test_only_the_rows_of_a_lane_its_seed_no_longer_states_are_retired():
    import importlib
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    lane = importlib.import_module("feed_tender_prices")
    rows = [("MED-A", "median_lane"), ("MED-B", "median_lane"), ("T-1", "eop_won_tender_harvest"), ("X-9", "")]
    assert lane.absent_from_statement(rows, {"median_lane": {"MED-A", "MED-C"}}) == ["MED-B"]
    assert lane.absent_from_statement(rows, {}) == []                # a seed with no lane tag retires nothing
