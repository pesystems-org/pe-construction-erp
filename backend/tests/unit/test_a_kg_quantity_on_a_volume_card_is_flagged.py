# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""The kg-vs-м3 export defect: ResRec carries no per-row unit, so a recipe
keyed in kilograms inherits the resource card's м3 - 'пясък 645 м3' in a
per-м3 concrete norm. ``_qty_suspect`` flags the row: the rate may still
be real evidence but qty x rate is fiction and must never enter the sum.

Two signatures only: same-dimension overflow (>10x the norm unit's own
magnitude) and the kg-recipe pattern on unit-less norms (a volume card
over 20 while a mass sibling reads >50 - the recipe was keyed in kg
throughout). Count units stay silent - 154 parts in a piece-work norm is
an assembly, not a defect."""

from decimal import Decimal

from app.modules.cost_match.matcher import _unit_key
from app.modules.norm_expansion.gaudi_analysis import _qty_suspect


def test_a_kg_quantity_on_a_volume_card_is_flagged():
    # пясък 645 "м3" inside a per-м3 norm (G00001793 shape).
    assert _qty_suspect(Decimal("645"), "м3", _unit_key("м3"), False)


def test_a_real_volume_consumption_is_not_flagged():
    # 1.2 м3 камък per 1 м3 настилка is physically fine.
    assert not _qty_suspect(Decimal("1.2"), "м3", _unit_key("м3"), False)


def test_bulk_norm_magnitude_scales_the_bound():
    # 2350 м3 камък per 100 м3 (23.5/m3) is impossible; 120 is not.
    assert _qty_suspect(Decimal("2350"), "м3", _unit_key("100 м3"), False)
    assert not _qty_suspect(Decimal("120"), "м3", _unit_key("100 м3"), False)


def test_cross_dimension_rows_are_not_judged():
    # 1900 м3 вода in a 'бр.' reservoir-disinfection norm: the dimensions
    # differ so nothing can be proven - the row stays unflagged.
    assert not _qty_suspect(Decimal("1900"), "м3", _unit_key("бр."), False)


def test_unitless_norm_flags_the_kg_signature_only_with_a_mass_sibling():
    # B20 recipe on a unit-less norm: kg-keyed siblings present -> flag.
    assert _qty_suspect(Decimal("645"), "м3", None, True)
    # The same qty with no mass sibling could be a real bulk norm.
    assert not _qty_suspect(Decimal("645"), "м3", None, False)


def test_mass_and_small_quantities_stay_silent():
    assert not _qty_suspect(Decimal("370"), "кг", None, True)
    assert not _qty_suspect(Decimal("0.2"), "м3", None, True)


def test_count_units_are_never_flagged():
    # 154 бр. parts in a бр. norm - assemblies legitimately do this.
    assert not _qty_suspect(Decimal("154"), "бр.", _unit_key("бр."), False)
