"""One BGN -> EUR evidence rule across lanes (BUGHUNT F25, 2026-11-24).

The same BGN row used to come out ~30 % apart per code path: v2 matcher and KCC feed applied the
operator's era uplift (EUR = BGN / 1.95583 * 1.3), the costs matcher's _rate_in_currency and the
legacy candidate build used the bare peg.
"""

from __future__ import annotations

from decimal import Decimal

from app.modules.cost_match import v2_adapter
from app.modules.costs import kcc_import
from app.modules.costs.currency import evidence_rate_in_currency, legacy_bgn_to_eur
from app.modules.costs.matcher import _rate_in_currency

RULE = Decimal("100") / Decimal("1.95583") * Decimal("1.3")


def test_every_lane_restates_bgn_evidence_the_same_way() -> None:
    assert legacy_bgn_to_eur(Decimal("100")) == RULE
    assert Decimal("100") * v2_adapter._BGN_FOLD == RULE
    rate, converted = kcc_import._eur_rate(Decimal("100"), "BGN")
    assert converted and Decimal(rate) == Decimal(kcc_import._rate_str(RULE))
    assert abs(_rate_in_currency(100.0, "BGN", "EUR") - float(RULE)) < 1e-9


def test_display_direction_is_the_plain_peg_and_other_pairs_are_refused() -> None:
    assert abs(evidence_rate_in_currency(10.0, "EUR", "BGN") - 19.5583) < 1e-9
    assert evidence_rate_in_currency(10.0, "EUR", "EUR") == 10.0
    assert evidence_rate_in_currency(10.0, "USD", "EUR") is None
    assert evidence_rate_in_currency(10.0, "", "EUR") is None
