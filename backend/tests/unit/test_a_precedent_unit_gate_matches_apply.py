# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""One rule, two consumers: ``precedent_unit_gate`` is what apply enforces
and what the picker-side ``unit_compatible`` flag reports. A precedent row
must never display compatible and then 422 - unknown units ('КСС' in the
unit column), same-dimension pairs with no declared scale (смяна), and
unwritten position units are all refused by the same gate. Only an empty
precedent unit is adopted at factor 1, and it is stamped ``unit_assumed``.
"""

from decimal import Decimal

from app.modules.norm_expansion.gaudi_analysis import precedent_unit_gate


def test_blank_precedent_unit_is_adopted_at_factor_one():
    g = precedent_unit_gate("", "м")
    assert g["factor"] == 1
    assert g["unit_factor_known"] is True
    assert g["unit_assumed"] is True


def test_an_unknown_unit_is_refused_for_automatic_application():
    # 'КСС' in the unit column is a spreadsheet artifact, not a measure.
    assert precedent_unit_gate("КСС", "м")["unit_factor_known"] is False


def test_same_dimension_without_a_declared_scale_is_refused():
    # смяна is machine-time with deliberately unpinned length - no honest
    # conversion onto an hour or a metre exists.
    assert precedent_unit_gate("смяна", "час")["unit_factor_known"] is False
    assert precedent_unit_gate("смяна", "машиночас")["unit_factor_known"] is False


def test_a_declared_conversion_carries_its_factor():
    # per-см rate -> per-м rate: a metre holds a hundred centimetres.
    g = precedent_unit_gate("см", "м")
    assert g["factor"] == Decimal("100")
    assert g["unit_factor_known"] is True
    assert g["unit_assumed"] is False
    assert precedent_unit_gate("м", "см")["factor"] == Decimal("0.01")


def test_a_spelled_out_metre_converts_onto_the_bill_unit():
    # 'метър'/'метра' once declared a dimension but no magnitude - the
    # picker passed them and apply 422'd. They are the base unit now.
    assert precedent_unit_gate("метър", "м.д.")["factor"] == 1
    assert precedent_unit_gate("метра", "м.д.")["factor"] == 1


def test_a_non_empty_precedent_on_an_unwritten_position_is_refused():
    # Apply cannot adopt or convert onto nothing.
    assert precedent_unit_gate("м", "")["unit_factor_known"] is False
    assert precedent_unit_gate("м", None)["unit_factor_known"] is False


def test_norm_candidates_flag_only_what_apply_can_scale():
    # norm_unit_compatible mirrors explode_norm's factor gate: a тона norm
    # on a м.д. line (and an unknown unit on anything) must not surface as
    # compatible - apply 422s on it. Blank units adopt at factor 1, and a
    # unit-less line never reaches the factor block at all.
    from app.modules.norm_expansion.gaudi_analysis import (
        norm_unit_compatible,
    )

    assert norm_unit_compatible("тона", "м.д.") is False
    assert norm_unit_compatible("1шаси", "чч") is False
    assert norm_unit_compatible("КСС", "бр.") is False
    assert norm_unit_compatible("м3", "м3") is True
    assert norm_unit_compatible("метър", "м.д.") is True
    assert norm_unit_compatible("", "м.д.") is True
    assert norm_unit_compatible("тона", "") is True


def test_a_koef_carrying_the_price_is_restored_to_one():
    # 'коef' slots in some imported анализи hold the row's money value, not
    # a coefficient - qty*koef*rate then mints price^2 (the 46,301.88 PVC
    # дограма). koef==rate is the signature byte-for-byte.
    from app.modules.norm_expansion.gaudi_analysis import precedent_row_koef

    k, flag = precedent_row_koef(Decimal("215"), Decimal("1"),
                               Decimal("215"), Decimal("215"))
    assert k == 1 and flag == "koef_carried_price"


def test_a_koef_carrying_qty_times_rate_is_restored_to_one():
    # The row amount landed in the coefficient slot (7*24.89=174.23).
    from app.modules.norm_expansion.gaudi_analysis import precedent_row_koef

    k, flag = precedent_row_koef(Decimal("174.23"), Decimal("7"),
                                 Decimal("24.89"), None)
    assert k == 1 and flag == "koef_carried_price"


def test_an_unreadable_big_koef_without_amount_is_flagged():
    # koef>10 matching no money signature and no stated amount - the slot
    # is untrusted, so the row's rate is withheld rather than minting a
    # fabricated eff*rate.
    from app.modules.norm_expansion.gaudi_analysis import precedent_row_koef

    k, flag = precedent_row_koef(Decimal("385.04"), Decimal("1"),
                                 Decimal("8"), None)
    assert k == 1 and flag == "koef_unreadable"


def test_a_normal_coefficient_is_untouched():
    from app.modules.norm_expansion.gaudi_analysis import precedent_row_koef

    assert precedent_row_koef(Decimal("1.2"), Decimal("5"),
                              Decimal("3"), None) == (Decimal("1.2"), None)
    assert precedent_row_koef(None, Decimal("5"), Decimal("3"),
                              None) == (Decimal("1"), None)
