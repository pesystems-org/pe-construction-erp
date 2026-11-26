"""One BGN<->EUR rule for price evidence (BUGHUNT F25, 2026-11-24).

Bulgaria adopted the euro; a corpus or bill rate still quoted in BGN is a pre-euro price. As
EVIDENCE it converts by the operator ruling of 2026-10-27: ``EUR = BGN / 1.95583 * 1.3`` - the
statutory peg plus the ~30 % era uplift that separates an old lev figure from today's euro. The
plain peg is only a DISPLAY conversion (showing an EUR figure in a BGN project).

Before this module the same BGN row came out ~30 % apart per code path: the v2 matcher and the KCC
feed applied the uplift, the legacy candidate build, the price-spread check and the costs matcher's
``_rate_in_currency`` used the bare peg.
"""

from __future__ import annotations

from decimal import Decimal

BGN_PER_EUR = Decimal("1.95583")
LEGACY_BGN_UPLIFT = Decimal("1.3")
LEGACY_BGN_TO_EUR = LEGACY_BGN_UPLIFT / BGN_PER_EUR

_BGN = {"BGN", "BG"}


def is_bgn(currency: str | None) -> bool:
    return (currency or "").strip().upper() in _BGN


def legacy_bgn_to_eur(rate: Decimal) -> Decimal:
    """A BGN evidence rate restated in EUR (peg + era uplift)."""
    return rate / BGN_PER_EUR * LEGACY_BGN_UPLIFT


def evidence_rate_in_currency(rate: float, src: str | None, dst: str | None) -> float | None:
    """Evidence rate ``src`` -> ``dst``, or None for a pair that has no fixed rule.

    BGN -> EUR is the legacy-evidence rule (uplift); EUR -> BGN is the plain peg (an EUR price shown
    to a BGN project). Any other pair is refused - an unknown-denomination rate must never be
    averaged into a median.
    """
    s, d = (src or "").strip().upper(), (dst or "").strip().upper()
    if not s or not d:
        return None
    if s in _BGN:
        s = "BGN"
    if d in _BGN:
        d = "BGN"
    if s == d:
        return rate
    if (s, d) == ("BGN", "EUR"):
        return float(legacy_bgn_to_eur(Decimal(str(rate))))
    if (s, d) == ("EUR", "BGN"):
        return float(Decimal(str(rate)) * BGN_PER_EUR)
    return None
