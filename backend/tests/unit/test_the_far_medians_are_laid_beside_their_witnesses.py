"""When a rebuilt median lands far from today's price, the witnesses are laid side by side (2026-11-29).

`scripts/pairing/refresh_sample.py` is read-only. These tests hold its three small judgements: which
price a third witness stands nearer to, where the rebuilt price falls against the row's own band, and
that restating the lev years with another uplift changes only the lev years.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "pairing"))


def test_a_third_price_is_nearer_by_ratio_not_by_difference():
    import refresh_sample as rs

    assert rs.nearer(11.0, 10.0, 40.0) == "today's price"
    assert rs.nearer(35.0, 10.0, 40.0) == "the rebuilt price"
    assert rs.nearer(20.0, 10.0, 40.0) == "between the two"          # 2x from each
    assert rs.nearer(None, 10.0, 40.0) == "no witness"


def test_the_rebuilt_price_against_the_rows_own_band():
    import refresh_sample as rs

    assert rs.inside(12.0, 10, 20) == "inside the row's own band"
    assert rs.inside(5.0, 10, 20) == "below the band" and rs.inside(25.0, 10, 20) == "above the band"
    assert rs.inside(12.0, None, 20) == "the row has no band"


def test_another_uplift_moves_only_the_lev_years():
    import corpus_side as cs
    import refresh_sample as rs

    t24, t25, t26 = str(cs.FIRST_2025 - 10), str(cs.FIRST_2025 + 10), str(cs.FIRST_2026 + 10)
    out = rs.refoot({t24: 130.0, t25: 130.0, t26: 50.0}, {2024: 2.0, 2025: 1.3})   # the store is on x1.3
    assert round(out[t24], 6) == 200.0 and out[t25] == 130.0 and out[t26] == 50.0


def test_the_sampler_opens_the_database_read_only():
    src = (Path(__file__).resolve().parents[2] / "scripts" / "pairing" / "refresh_sample.py").read_text(encoding="utf-8")
    assert "set_session(readonly=True)" in src
    assert not any(w in src.lower() for w in ("insert into", "update oe_", "delete from", "corpus_write"))
