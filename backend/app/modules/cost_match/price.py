"""V2 price - THE observed-median die. The only place a middle price is
picked anywhere in the pipeline. Three forked implementations died with
the old matcher; this one is the survivor and the only law:

- no voters -> ``None`` (unresolved stays unresolved; never fabricate)
- odd n -> the observed middle
- even n -> an OBSERVED middle chosen by a deterministic die, because a
  mean nobody bid has no tender to point at
- n >= 5 -> drop min/max first (outlier trim, observed-only)
"""

from __future__ import annotations

from decimal import Decimal
from hashlib import sha256


def observed_median(rates, seed: str = "") -> Decimal | None:
    """The market-valid middle of observed ``rates`` for ``seed``.

    ``seed`` is the line identity (``normalized_text|sorted(codes)``): the
    die is deterministic per line so replays produce the same number.
    """
    pool = sorted(Decimal(r) for r in rates)
    if not pool:
        return None
    if len(pool) >= 5:
        pool = pool[1:-1]
    mid = len(pool) // 2
    if len(pool) % 2:
        return pool[mid]
    die = int(sha256(seed.encode("utf-8")).hexdigest(), 16) % 2
    return pool[mid - 1 + die]


# Coherence band: two rates within +-30% of each other anchor one market
# price. Divergence ratio: beyond this spread with no coherent pair the
# cell's rates disagree so hard the honest answer is no median at all.
COHERENCE_BAND = Decimal("0.30")
DIVERGENCE_RATIO = Decimal("3")


def _has_coherent_pair(rates: list[Decimal]) -> bool:
    return any(
        abs(r1 - r2) <= max(r1, r2) * COHERENCE_BAND
        for i, r1 in enumerate(rates)
        for r2 in rates[i + 1:]
    )


def pool_verdict(rates, seed: str = "") -> dict:
    """``{median, diverged, disagreeing}`` over one voter cell's rates.

    - coherent pool -> observed median, no flags.
    - no coherent pair and max/min > ``DIVERGENCE_RATIO`` -> ``diverged``:
      median cleared, the pool needs a human, not a number.
    - no coherent pair but ratio inside the band -> ``disagreeing``:
      median stands (observed middle) but the card flags the disagreement
      for arbitration - a verbatim-text pool at 1.6x is still a clash.
    """
    pool = sorted(Decimal(r) for r in rates)
    if len(pool) < 2:
        return {
            "median": pool[0] if pool else None,
            "diverged": False,
            "disagreeing": False,
        }
    coherent = _has_coherent_pair(pool)
    ratio = pool[-1] / pool[0] if pool[0] > 0 else Decimal("inf")
    diverged = not coherent and ratio > DIVERGENCE_RATIO
    return {
        "median": None if diverged else observed_median(pool, seed),
        "diverged": diverged,
        "disagreeing": not coherent and not diverged and ratio > 1,
    }


def book_median(voters, q_sig=None, *, q_unit=None) -> tuple[Decimal | None, tuple, str, bool, bool, bool]:
    """``(median, voter_refs, seed, diverged, disagreeing, arbitrated)``.

    Voter rows are any objects exposing ``rate`` and ``ref`` attributes (or
    mapping keys of the same name) - the cell supplies them post-gate.

    The identical-signature subset prices FIRST when it agrees: signature-
    identical rows are the same parsed work, so a coherent twin set's own
    median is the most defensible reading (``arbitrated`` = ``"twin"``).
    Twin agreement is judged on DISTINCT observed rates - an echoed figure
    is one bid observed twice, not two agreeing bids. When the query names
    an object-type location (adjectival "покривни"/"подови" qualifiers -
    the object is a roof/floor variant, not merely located there), the
    location-matched subset arbitrates next on the same terms
    (``arbitrated`` = ``"object_location"``): rows qualify on adjectival
    object-locations OR a plain location mention of the same value, need
    at least three members, and must reach a non-diverged verdict - else
    the whole gate-admitted cell's verdict stands. When the twins
    themselves diverge they cannot arbitrate; the whole gate-admitted
    cell's verdict stands instead, and when that also diverges the honest
    answer is no median at all - never a die between rival bids. Still
    never a mean - every emitted median is an observed rate.

    ``q_unit`` is the priced line's own unit. Voter rates are normalized
    into it through :func:`unit_rate_factor` before pooling: a row priced
    per "100 м2" votes its per-1 figure against per-"м2" voters, so
    bulk-scale and piece-scale bids compare like-for-like and the median
    lands already expressed in the line's unit - which is the unit the
    apply path writes it under (``suggested_unit = position unit``). A
    rate observed per hundred IS the same observation per one; only the
    scale shifts - nothing is invented. Rows whose unit cannot honestly
    convert vote their stored figure as before.
    """
    def _rate(v):
        r = v.get("rate") if isinstance(v, dict) else getattr(v, "rate", None)
        return r

    def _ref(v):
        return v.get("ref") if isinstance(v, dict) else getattr(v, "ref", None)

    def _sig(v):
        return v.get("sig") if isinstance(v, dict) else getattr(v, "sig", None)

    def _meta(v):
        return v.get("meta") if isinstance(v, dict) else getattr(v, "meta", None)

    if q_unit:
        from app.modules.cost_match.vocab.units_bg import unit_rate_factor

        def _pool_rate(v):
            r = _rate(v)
            if r is None:
                return None
            u = (_meta(v) or {}).get("unit")
            f = unit_rate_factor(u, q_unit) if u else None
            return Decimal(r) * f if f is not None else Decimal(r)
    else:
        def _pool_rate(v):
            return _rate(v)

    rates = [_pool_rate(v) for v in voters if _rate(v) is not None]
    refs = tuple(sorted(_ref(v) for v in voters if _ref(v) is not None))
    seed = "|".join(refs)
    if q_sig is not None:
        twins = [v for v in voters if _sig(v) is not None and _sig(v) == q_sig]
        t_rates = sorted(
            {_pool_rate(v) for v in twins if _rate(v) is not None}
        )
        if t_rates:
            t_refs = tuple(sorted(_ref(v) for v in twins if _ref(v) is not None))
            t_verdict = pool_verdict(t_rates, "|".join(t_refs))
            if t_verdict["median"] is not None:
                return (
                    t_verdict["median"],
                    t_refs,
                    "|".join(t_refs),
                    t_verdict["diverged"],
                    t_verdict["disagreeing"],
                    "twin",
                )
    if q_sig is not None:
        q_objloc = set(getattr(q_sig, "object_locations", ()) or ())
        if q_objloc:
            subset = [
                v for v in voters
                if (set(getattr(_sig(v), "object_locations", ()) or ())
                    | set(getattr(_sig(v), "locations", ()) or ()))
                & q_objloc
            ]
            if len(subset) >= 3:
                s_rates = sorted(
                    {_pool_rate(v) for v in subset if _rate(v) is not None}
                )
                if s_rates:
                    s_refs = tuple(sorted(
                        _ref(v) for v in subset if _ref(v) is not None))
                    s_verdict = pool_verdict(s_rates, "|".join(s_refs))
                    if s_verdict["median"] is not None:
                        return (
                            s_verdict["median"],
                            s_refs,
                            "|".join(s_refs),
                            s_verdict["diverged"],
                            s_verdict["disagreeing"],
                            "object_location",
                        )
    verdict = pool_verdict(rates, seed)
    return (
        verdict["median"],
        refs,
        seed,
        verdict["diverged"],
        verdict["disagreeing"],
        None,
    )


__all__ = ["observed_median", "book_median", "pool_verdict",
           "COHERENCE_BAND", "DIVERGENCE_RATIO"]
