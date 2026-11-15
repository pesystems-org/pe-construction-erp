"""Locale-tolerant numeric handling in the core validation rules.

Covers the keystone i18n-data-layer fixes:

* ``_to_number`` parses de/fr/us number strings (E-I18N-004 / I18N-DATA-LAYER)
* numeric rules no longer crash the engine on locale-formatted strings
* ``_median`` is a true median for even lists (E-VAL-013)
* ``TotalMismatch`` uses a magnitude-aware tolerance (E-VAL-014)
"""

from __future__ import annotations

import pytest

from app.core.validation.engine import (
    ValidationContext,
    rule_registry,
    validation_engine,
)
from app.core.validation.project_context import with_project_context
from app.core.validation.rules import (
    _NOT_A_NUMBER,
    SectionWithoutItems,
    TotalMismatch,
    UnitRateInRange,
    _median,
    _num,
    _to_number,
    register_builtin_rules,
)


class TestToNumber:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1.234,56", 1234.56),  # German
            ("150,00", 150.0),  # German decimal
            ("185.184,00", 185184.0),  # German with thousands
            ("1 234,56", 1234.56),  # French (ASCII space)
            ("1 234,56", 1234.56),  # French (NBSP)
            ("1 234,56", 1234.56),  # French (narrow NBSP)
            ("0,24", 0.24),  # German thickness
            ("2,5", 2.5),
            ("3.0 m", 3.0),  # trailing unit
            ("150,00 EUR", 150.0),  # trailing currency
            ("1234.56", 1234.56),  # canonical
            ("185184.0", 185184.0),  # canonical, dot decimal kept
            ("1,234,567", 1234567.0),  # US thousands
            ("1.234.567", 1234567.0),  # German thousands
            ("-1.234,56", -1234.56),  # negative German
            (5, 5.0),
            (5.5, 5.5),
        ],
    )
    def test_parses(self, raw: object, expected: float) -> None:
        assert _to_number(raw) == pytest.approx(expected)

    def test_none_is_none(self) -> None:
        assert _to_number(None) is None

    @pytest.mark.parametrize("raw", ["", "abc", True, float("nan"), float("inf")])
    def test_unparseable_is_sentinel(self, raw: object) -> None:
        assert _to_number(raw) is _NOT_A_NUMBER

    def test_num_falls_back_to_default(self) -> None:
        assert _num(None) == 0.0
        assert _num("garbage") == 0.0
        assert _num("1.234,56") == pytest.approx(1234.56)
        assert _num(None, default=None) is None


class TestNumericRulesDoNotCrashOnLocaleStrings:
    """E-I18N-004: German-format strings must not become 8 fake ERRORs."""

    @pytest.mark.asyncio
    async def test_german_numbers_produce_no_engine_errors(self) -> None:
        if not rule_registry.get_rule("boq_quality.position_has_quantity"):
            register_builtin_rules()
        data = {
            "positions": [
                {
                    "id": "p1",
                    "ordinal": "01.01",
                    "description": "Stahlbetonwand",
                    "unit": "m2",
                    "quantity": "1.234,56",
                    "unit_rate": "150,00",
                    "total": "185.184,00",
                    "classification": {"din276": "330"},
                    "currency": "EUR",
                }
            ]
        }
        # Through the builder, as every product surface does. Without a
        # session it writes ``project_unit_system`` as null, which is the
        # honest "nobody could answer" that the rules read - and it keeps this
        # test measuring locale parsing rather than payload provenance.
        report = await validation_engine.validate(
            data=await with_project_context(None, None, data),
            rule_sets=["boq_quality"],
        )
        assert report.engine_errors == []
        # quantity/rate parse fine → those completeness rules pass.
        bad = {r.rule_id for r in report.results if not r.passed and not r.is_engine_error}
        assert "boq_quality.position_has_quantity" not in bad
        assert "boq_quality.position_has_unit_rate" not in bad
        assert "boq_quality.total_mismatch" not in bad
        assert "boq_quality.negative_values" not in bad


class TestMedian:
    def test_even_list_is_mean_of_two_central(self) -> None:
        assert _median([10, 20, 30, 40]) == 25.0  # not 30 (upper-middle)

    def test_odd_list(self) -> None:
        assert _median([10, 20, 30]) == 20

    def test_empty(self) -> None:
        assert _median([]) == 0.0

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_uses_true_median(self) -> None:
        ctx = ValidationContext(
            data={
                "positions": [{"id": str(i), "ordinal": str(i), "unit_rate": v} for i, v in enumerate([10, 20, 30, 40])]
            }
        )
        results = await UnitRateInRange().validate(ctx)
        assert results
        # Unitless lines pool together; the flag bar is 20x the pool median.
        assert results[0].details["median"] == 25.0
        assert results[0].details["threshold"] == 500.0

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_ignores_zero_rates_in_median(self) -> None:
        # Unpriced rows (string "0.0000" is truthy, unlike numeric 0) must not
        # enter the median pool: on a partially-priced bill they crush the
        # threshold toward 0 and flag every real rate (report 3bc1b79f).
        positions = [{"id": f"z{i}", "ordinal": str(i), "unit_rate": "0.0000"} for i in range(6)]
        positions += [{"id": f"p{i}", "ordinal": str(10 + i), "unit_rate": v} for i, v in enumerate([10, 20, 30, 40])]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        assert results
        assert results[0].details["median"] == 25.0
        assert results[0].details["threshold"] == 500.0
        assert all(r.passed for r in results)

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_pools_per_unit(self) -> None:
        # Report ba5e8224: a bill whose median was dragged down by cheap м2
        # finishes flagged every legit бр/м3 equipment line (20 warnings per
        # KCC, all noise). Median must be per unit group; a бр line is judged
        # against бр peers only.
        positions = [
            {"id": f"m{i}", "ordinal": str(i), "unit": "м2", "unit_rate": v}
            for i, v in enumerate([28.0, 30.0, 32.0, 26.0])
        ] + [
            {"id": f"b{i}", "ordinal": str(10 + i), "unit": "бр", "unit_rate": v}
            for i, v in enumerate([606.30, 634.46, 998.25, 757.85])
        ] + [
            {"id": "big", "ordinal": "99", "unit": "бр.", "unit_rate": 7139.0},
        ]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        assert results
        assert all(r.passed for r in results), [r.message for r in results if not r.passed]
        # The бр group folds 'бр.' onto 'бр' and includes the flagged line.
        by_id = {r.element_ref: r for r in results}
        assert by_id["big"].details["unit_group"] == "бр"
        assert by_id["big"].details["median"] == pytest.approx(757.85)

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_still_catches_real_corruption(self) -> None:
        # The koef-leak mint (46,301/m2 PVC дограма) must still flag - that is
        # the corruption class this rule exists for.
        positions = [
            {"id": f"m{i}", "ordinal": str(i), "unit": "м2", "unit_rate": v}
            for i, v in enumerate([28.0, 30.0, 32.0, 26.0])
        ] + [{"id": "leak", "ordinal": "61", "unit": "м2", "unit_rate": 46301.88}]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        by_id = {r.element_ref: r for r in results}
        assert by_id["leak"].passed is False
        assert by_id["m0"].passed is True

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_singleton_unit_has_no_opinion(self) -> None:
        # One бр line among м2 lines: no same-unit peers -> no finding.
        positions = [
            {"id": f"m{i}", "ordinal": str(i), "unit": "м2", "unit_rate": v}
            for i, v in enumerate([28.0, 30.0, 32.0, 26.0])
        ] + [{"id": "solo", "ordinal": "50", "unit": "бр", "unit_rate": 99000.0}]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        assert "solo" not in {r.element_ref for r in results}

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_skips_rates_the_analysis_explains(self) -> None:
        # Bill ba5e8224 line 004: a 7,139 site-setup lump against a ~95
        # бр-median is a real deviation - but its own applied analysis
        # derives exactly that figure, so the deviation is documented
        # evidence, not corruption. Unexplained twins still flag.
        positions = [
            {"id": f"b{i}", "ordinal": str(i), "unit": "бр", "unit_rate": v}
            for i, v in enumerate([90.0, 95.0, 100.0, 105.0, 92.0])
        ] + [
            {"id": "unexplained", "ordinal": "50", "unit": "бр", "unit_rate": 7139.0},
            {
                "id": "explained",
                "ordinal": "51",
                "unit": "бр",
                "unit_rate": 7139.0,
                "metadata": {"norm_analysis": {"derived_unit_rate": "7139.000"}},
            },
        ]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        by_id = {r.element_ref: r for r in results}
        assert by_id["unexplained"].passed is False
        assert "explained" not in by_id

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_dispersed_group_has_no_baseline(self) -> None:
        # kcc9-1: an equipment bill where бр. legitimately spans 0.35 (гайка)
        # to 6,000 (програматор/помпа). Every stratum is populated - each
        # rate has peers within 20x - so the median-vs-rate check alone would
        # flag the whole long tail (42 warnings on that bill, all real
        # prices). The isolation ring only lets a rate flag when nothing
        # sits near it: populated strata are price strata, not anomalies.
        cheap = [0.35, 0.5, 0.8, 1.2, 2.0, 3.0, 5.0, 8.0, 12.0, 15.0]
        mid = [20.0, 25.0, 44.0, 100.0, 150.0, 220.0, 285.0, 300.0]
        gear = [412.0, 500.0, 800.0, 1000.0, 1278.0, 2100.0, 4000.0, 6000.0]
        positions = [
            {"id": f"c{i}", "ordinal": str(i), "unit": "бр.", "unit_rate": v}
            for i, v in enumerate(cheap + mid + gear)
        ]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        assert all(r.passed for r in results), [
            (r.element_ref, r.message) for r in results if not r.passed
        ]

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_coherent_group_still_flags(self) -> None:
        # Coherent kg group (Q3/Q1 ~1): a 40x mint still flags. The gate must
        # only disarm incoherent groups, never quiet a real outlier.
        positions = [
            {"id": f"k{i}", "ordinal": str(i), "unit": "kg", "unit_rate": v}
            for i, v in enumerate([1.9, 2.0, 2.0, 2.1, 2.2])
        ] + [{"id": "mint", "ordinal": "20", "unit": "kg", "unit_rate": 80.0}]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        by_id = {r.element_ref: r for r in results}
        assert by_id["mint"].passed is False

    @pytest.mark.asyncio
    async def test_unit_rate_in_range_minted_twin_cannot_alibi_itself(self) -> None:
        # A koef^2 mint often lands as a same-value pair. The ring excludes
        # exact-duplicate values, so two identical 7139s do not count as each
        # other's peers - both still flag.
        positions = [
            {"id": f"b{i}", "ordinal": str(i), "unit": "бр", "unit_rate": v}
            for i, v in enumerate([90.0, 95.0, 100.0, 105.0, 92.0])
        ] + [
            {"id": "mint_a", "ordinal": "60", "unit": "бр", "unit_rate": 7139.0},
            {"id": "mint_b", "ordinal": "61", "unit": "бр", "unit_rate": 7139.0},
        ]
        ctx = ValidationContext(data={"positions": positions})
        results = await UnitRateInRange().validate(ctx)
        by_id = {r.element_ref: r for r in results}
        assert by_id["mint_a"].passed is False
        assert by_id["mint_b"].passed is False


class TestSectionWithoutItems:
    @pytest.mark.asyncio
    async def test_flat_bill_wrapper_headers_pass(self) -> None:
        # kcc9-1 shape: sections are root-level siblings, items link to leaf
        # sections, and "Част" headers wrap the following subsections - they
        # can never appear in parent_ids, so a child-only check flags every
        # wrapper by construction.
        positions = [
            {"id": "part", "ordinal": "1", "type": "section"},
            {"id": "sub", "ordinal": "2", "type": "section"},
            {"id": "i1", "ordinal": "3", "type": "position", "parent_id": "sub"},
            {"id": "i2", "ordinal": "4", "type": "position", "parent_id": "sub"},
        ]
        ctx = ValidationContext(data={"positions": positions})
        results = await SectionWithoutItems().validate(ctx)
        assert all(r.passed for r in results)

    @pytest.mark.asyncio
    async def test_flat_bill_trailing_empty_section_flags(self) -> None:
        positions = [
            {"id": "s1", "ordinal": "1", "type": "section"},
            {"id": "i1", "ordinal": "2", "type": "position", "parent_id": "s1"},
            {"id": "tail", "ordinal": "3", "type": "section"},
        ]
        ctx = ValidationContext(data={"positions": positions})
        results = await SectionWithoutItems().validate(ctx)
        by_id = {r.element_ref: r for r in results}
        assert by_id["tail"].passed is False
        assert by_id["s1"].passed is True

    @pytest.mark.asyncio
    async def test_nested_bill_mid_document_empty_section_flags(self) -> None:
        # When sections carry parent_id the model knows its children - a
        # childless mid-document section is provably empty and still flags.
        positions = [
            {"id": "part", "ordinal": "1", "type": "section"},
            {"id": "sub1", "ordinal": "2", "type": "section", "parent_id": "part"},
            {"id": "empty", "ordinal": "3", "type": "section", "parent_id": "part"},
            {"id": "i1", "ordinal": "4", "type": "position", "parent_id": "sub1"},
        ]
        ctx = ValidationContext(data={"positions": positions})
        results = await SectionWithoutItems().validate(ctx)
        by_id = {r.element_ref: r for r in results}
        assert by_id["empty"].passed is False
        assert by_id["sub1"].passed is True
        assert by_id["part"].passed is True


class TestTotalMismatchTolerance:
    @pytest.mark.asyncio
    async def test_float_noise_within_absolute_floor_passes(self) -> None:
        ctx = ValidationContext(
            data={"positions": [{"id": "p", "ordinal": "1", "quantity": 0.1, "unit_rate": 0.2, "total": 0.02}]}
        )
        r = await TotalMismatch().validate(ctx)
        assert r[0].passed is True

    @pytest.mark.asyncio
    async def test_large_value_systematic_drift_is_flagged(self) -> None:
        # 2,000,000 stored, off by 5.0 — absolute 0.01 would have missed it,
        # the magnitude-aware tolerance (~2.0) catches it (E-VAL-014).
        ctx = ValidationContext(
            data={
                "positions": [{"id": "p", "ordinal": "1", "quantity": 1000.0, "unit_rate": 2000.0, "total": 2000005.0}]
            }
        )
        r = await TotalMismatch().validate(ctx)
        assert r[0].passed is False
        assert r[0].details["tolerance"] > 0.01

    @pytest.mark.asyncio
    async def test_locale_string_total_does_not_crash(self) -> None:
        ctx = ValidationContext(
            data={
                "positions": [
                    {"id": "p", "ordinal": "1", "quantity": "1.234,56", "unit_rate": "150,00", "total": "185.184,00"}
                ]
            }
        )
        r = await TotalMismatch().validate(ctx)
        assert r[0].passed is True  # 1234.56 * 150 == 185184.0
