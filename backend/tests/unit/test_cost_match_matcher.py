"""Database-free unit tests for the international cost_match matcher.

Covers accent folding, multilingual synonym matching, metric/imperial unit
normalisation, the explainable confidence score, and the edge-case guards
(empty query, no candidates, ties, unit mismatch, regex-metacharacter input).
Everything here is pure-function and needs no database or network.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.cost_match.matcher import (
    HIGH_CONFIDENCE,
    REVIEW_CONFIDENCE,
    Candidate,
    best_match,
    canonical_tokens,
    comma_heads_match,
    explain,
    extract_specs,
    fold_accents,
    no_match_hint,
    normalize_text,
    normalize_unit,
    score_match,
    spec_conflicts,
    suggestion_rate,
    unit_rate_factor,
    units_compatible,
)

# ── Accent folding + normalisation ──────────────────────────────────────────


class TestNormalisation:
    def test_folds_common_diacritics(self) -> None:
        assert fold_accents("béton") == "beton"
        assert fold_accents("Dämmung") == "Dammung"
        assert fold_accents("hormigón") == "hormigon"

    def test_folds_german_sharp_s_and_nordic(self) -> None:
        assert fold_accents("straße") == "strasse"
        assert fold_accents("Ø") == "o"

    def test_leaves_cyrillic_intact(self) -> None:
        assert fold_accents("бетон") == "бетон"

    def test_normalize_text_lowercases_and_collapses(self) -> None:
        assert normalize_text("  Béton   Armé ") == "beton arme"

    def test_normalize_text_handles_none_and_empty(self) -> None:
        assert normalize_text(None) == ""
        assert normalize_text("   ") == ""

    def test_regex_metacharacters_are_safe(self) -> None:
        # Must not raise and must strip metachars to separators.
        assert normalize_text("C30/37 [*+](}") == "c30 37"


# ── Multilingual synonym matching ───────────────────────────────────────────


class TestSynonyms:
    def test_concrete_across_languages_shares_a_concept(self) -> None:
        for word in ("concrete", "Beton", "hormigón", "calcestruzzo", "бетон"):
            assert "concrete" in canonical_tokens(word), word

    def test_reinforced_concrete_wall_matches_across_languages(self) -> None:
        english = "reinforced concrete wall"
        for other in (
            "Stahlbetonwand",  # de (compound: steel-concrete-wall)
            "mur en béton armé",  # fr
            "muro de hormigón armado",  # es
            "железобетонная стена",  # ru is a single compound word, weaker
        ):
            score = score_match(other, english)
            assert score.confidence > 0.0, other

    def test_de_es_fr_reinforced_concrete_are_confident(self) -> None:
        english = "reinforced concrete"
        for other in ("Beton bewehrung", "hormigón armadura", "béton armature"):
            score = score_match(other, english)
            assert score.confidence >= HIGH_CONFIDENCE, (other, score.confidence)

    def test_stopwords_do_not_dilute(self) -> None:
        # "of the" style glue words are dropped, so coverage stays high.
        score = score_match("insulation of the wall", "wall insulation")
        assert score.confidence >= HIGH_CONFIDENCE


# ── Unit normalisation (metric + imperial) ──────────────────────────────────


class TestUnits:
    @pytest.mark.parametrize(
        ("unit", "dimension"),
        [
            ("m2", "area"),
            ("m²", "area"),
            ("SQM", "area"),
            ("sq ft", "area"),
            ("m3", "volume"),
            ("cu yd", "volume"),
            ("m", "length"),
            ("ft", "length"),
            ("kg", "mass"),
            ("lb", "mass"),
            ("pcs", "count"),
            ("Stück", "count"),
        ],
    )
    def test_unit_dimension_metric_and_imperial(self, unit: str, dimension: str) -> None:
        assert normalize_unit(unit) == dimension

    def test_unknown_unit_is_none(self) -> None:
        assert normalize_unit("wibble") is None
        assert normalize_unit(None) is None

    def test_bulgarian_linear_metre_aliases(self) -> None:
        # Bills write the linear metre as мл / м.л. / п.м. / лин.м - all fold
        # onto the same key and must resolve to length, not stay unknown.
        for unit in ("мл", "м.л.", "МЛ", "п.м.", "пм", "лин.м", "пог.м"):
            assert normalize_unit(unit) == "length", unit
            assert units_compatible(unit, "m") is True, unit
            assert unit_rate_factor(unit, "m") == 1, unit

    def test_bulgarian_digit_suffixed_metre_aliases(self) -> None:
        # Bulgarian tenders also write the linear metre as м1 / м.1 - the
        # superscript-1 convention mirroring м²/м³. It is a length, not an
        # unknown unit, and converts 1:1 onto plain м.
        for unit in ("м1", "м.1", "М1", "m1"):
            assert normalize_unit(unit) == "length", unit
            assert units_compatible(unit, "м") is True, unit
            assert unit_rate_factor(unit, "м") == 1, unit
        assert units_compatible("м1", "м2") is False
        assert units_compatible("м1", "м3") is False

    def test_folded_cyrillic_unit_keys_resolve(self) -> None:
        # fold_accents decomposes й -> и, so a table keyed on raw "брой" could
        # never be reached by input "Брой". Keys fold through the same path.
        assert normalize_unit("Брой") == "count"
        assert units_compatible("Брой", "бр") is True
        assert unit_rate_factor("Брой", "бр") == 1

    def test_bulgarian_per_occurrence_units_are_count(self) -> None:
        # Per-възел / per-станция catalogue rates price one occurrence - same
        # dimension as a per-бр bill line, convertible 1:1.
        for unit in ("единица", "Възел", "станция", "шкаф", "к-т", "к-кт", "чифт", "пара", "Комплектен"):
            assert normalize_unit(unit) == "count", unit
            assert units_compatible(unit, "бр") is True, unit

    def test_bulgarian_time_and_lumpsum_units(self) -> None:
        # чч = човеко-час: labour-only dimension, machine hours excluded.
        for unit in ("ч", "час", "чч"):
            assert normalize_unit(unit) == "labor_time", unit
        assert normalize_unit("машиночас") == "time"
        for unit in ("LSUM", "строеж", "обект"):
            assert normalize_unit(unit) == "sum", unit

    def test_qualified_units_resolve_leading_unit(self) -> None:
        # Catalogue units qualified by context lead with the physical unit:
        # "км тръби" is a per-kilometre price, "м сечение" per metre.
        assert normalize_unit("км тръби") == "length"
        assert unit_rate_factor("км тръби", "m") == pytest.approx(Decimal(1) / 1000)
        assert normalize_unit("10 m3 строителен обем") == "volume"
        assert unit_rate_factor("10 m3 строителен обем", "m3") == pytest.approx(Decimal(1) / 10)

    def test_glued_bulk_multiplier(self) -> None:
        # "10m"/"100kg" price ten metres / a hundred kilos per unit.
        assert unit_rate_factor("10m", "m") == pytest.approx(Decimal(1) / 10)
        assert unit_rate_factor("100kg", "kg") == pytest.approx(Decimal(1) / 100)

    def test_metric_imperial_same_dimension_is_compatible(self) -> None:
        assert units_compatible("m2", "sq ft") is True

    def test_area_vs_volume_incompatible(self) -> None:
        assert units_compatible("m2", "m3") is False

    def test_unknown_unit_is_no_signal(self) -> None:
        assert units_compatible("m2", "wibble") is None

    def test_spelled_out_metric_units_have_an_honest_scale(self) -> None:
        # 'метър'/'кубометър' declared a dimension but carried no
        # magnitude - compatible on paper, unconvertible at apply (422).
        # The spelled-out word IS the base unit: factor 1 onto м/м3.
        assert unit_rate_factor("метър", "м") == 1
        assert unit_rate_factor("метра", "м") == 1
        assert unit_rate_factor("кубометър", "м3") == 1
        assert unit_rate_factor("метър", "м2") is None

    def test_same_dimension_without_magnitude_is_not_convertible(self) -> None:
        # смяна and машиночас share the machine-time dimension but no
        # declared shift length exists - compatible for display, never a
        # priced factor.
        assert units_compatible("смяна", "машиночас") is True
        assert unit_rate_factor("смяна", "машиночас") is None
        assert unit_rate_factor("смяна", "ден") is None


# ── Confidence scoring + explainability ─────────────────────────────────────


class TestScoring:
    def test_exact_normalized_match_is_perfect(self) -> None:
        score = score_match("Concrete C30/37", "concrete c30 37")
        assert score.confidence == pytest.approx(1.0)
        assert score.factors["exact"] == 1.0
        assert "exact_match" in score.reasons

    def test_score_is_bounded(self) -> None:
        score = score_match("concrete wall", "reinforced concrete masonry wall plaster")
        assert 0.0 <= score.confidence <= 1.0

    def test_factors_are_exposed_for_audit(self) -> None:
        score = score_match("concrete wall", "concrete slab")
        assert {
            "query_coverage",
            "term_overlap",
            "unit_factor",
            "action_factor",
            "exact",
            "matched_tokens",
            "candidate_coverage",
        } <= set(score.factors)
        assert 0.0 < score.factors["query_coverage"] < 1.0

    def test_unit_mismatch_lowers_confidence(self) -> None:
        with_ok = score_match("concrete", "concrete", query_unit="m3", candidate_unit="cbm")
        with_bad = score_match("concrete", "concrete", query_unit="m3", candidate_unit="m2")
        assert with_bad.confidence < with_ok.confidence
        assert "unit_mismatch" in with_bad.reasons
        assert "unit_match" in with_ok.reasons

    def test_no_token_overlap_scores_zero(self) -> None:
        score = score_match("window", "concrete")
        assert score.confidence == 0.0

    def test_explain_is_localized(self) -> None:
        score = score_match("concrete", "concrete", query_unit="m3", candidate_unit="m2")
        en = explain(score, locale="en")
        de = explain(score, locale="de")
        assert en and de
        assert en != de
        # No raw reason keys leak through.
        assert "match.reason" not in en


# ── best_match orchestration + edge cases ───────────────────────────────────


def _candidates() -> list[Candidate]:
    return [
        Candidate(ref="c1", text="reinforced concrete wall", unit="m3"),
        Candidate(ref="c2", text="brick masonry wall", unit="m2"),
        Candidate(ref="c3", text="interior wall painting", unit="m2"),
    ]


class TestBestMatch:
    def test_picks_best_candidate(self) -> None:
        # German closed compound: steel + concrete + wall glued into one word.
        result = best_match("Stahlbetonwand", _candidates(), query_unit="m3")
        assert result.candidate is not None
        assert result.candidate.ref == "c1"
        assert result.score is not None
        assert result.score.confidence >= REVIEW_CONFIDENCE

    def test_english_query_is_confident(self) -> None:
        result = best_match("reinforced concrete wall", _candidates(), query_unit="m3")
        assert result.candidate is not None
        assert result.candidate.ref == "c1"
        assert result.is_confident is True
        assert result.hint is None

    def test_empty_query_returns_hint_not_crash(self) -> None:
        result = best_match("   ", _candidates())
        assert result.candidate is None
        assert result.score is None
        assert result.hint == no_match_hint("empty_query")

    def test_no_candidates_returns_hint(self) -> None:
        result = best_match("concrete wall", [])
        assert result.candidate is None
        assert result.hint == no_match_hint("no_candidates")

    def test_low_confidence_returns_hint_but_still_offers_context(self) -> None:
        result = best_match("photovoltaic inverter firmware", _candidates())
        assert result.is_confident is False
        assert result.hint == no_match_hint("no_good_match")
        assert result.score is not None
        assert result.score.confidence < REVIEW_CONFIDENCE

    def test_ties_are_flagged_and_resolved_by_order(self) -> None:
        cands = [
            Candidate(ref="a", text="concrete wall"),
            Candidate(ref="b", text="concrete wall"),
        ]
        result = best_match("concrete wall", cands)
        assert result.tie is True
        assert result.candidate is not None
        assert result.candidate.ref == "a"  # input order breaks the tie

    def test_regex_metacharacter_query_is_handled(self) -> None:
        cands = [Candidate(ref="c1", text="concrete C30/37", unit="m3")]
        result = best_match("concrete C30/37 [*+]", cands, query_unit="m3")
        assert result.candidate is not None
        assert result.candidate.ref == "c1"

    def test_alternatives_are_ranked(self) -> None:
        result = best_match("wall", _candidates(), top_n=3)
        confidences = [score.confidence for _, score in result.alternatives]
        assert confidences == sorted(confidences, reverse=True)

    def test_exact_twin_outranks_a_confidence_saturated_partial(self) -> None:
        """A verbatim corpus row must beat a partial that also reached 1.0.

        Two shared content tokens already saturate the confidence cap, so a
        generic "demolish old X" row ties at 1.0 with the line's own verbatim
        twin. The tiebreak compares candidate_coverage and matched_tokens -
        factors the exact-match path must populate, or the twin sinks below
        every weaker row in the pool.
        """
        cands = [
            Candidate(ref="partial", text="ДЕМОНТАЖ НА СТАРА ХИДРОИЗОЛАЦИЯ", unit="м2"),
            Candidate(ref="exact", text="ДЕМОНТАЖ НА СТАРА ЧЕРНА ХАРТИЯ", unit="м2"),
        ]
        result = best_match("ДЕМОНТАЖ НА СТАРА ЧЕРНА ХАРТИЯ", cands, query_unit="м2")
        assert result.candidate is not None
        assert result.candidate.ref == "exact"
        assert result.score is not None
        assert "exact_match" in result.score.reasons
        assert result.score.factors["candidate_coverage"] == 1.0
        assert result.score.factors["matched_tokens"] == 4.0

    def test_exact_twin_in_a_foreign_unit_still_wins_but_is_flagged(self) -> None:
        """A verbatim twin is always the pick - the unit penalty stays honest.

        The twin is real evidence and must surface as the suggestion, but
        its confidence keeps the unit-mismatch penalty so it lands in review
        rather than silently applying a per-m3 rate to a per-m2 line.
        """
        cands = [
            Candidate(ref="partial_right_unit", text="ДЕМОНТАЖ НА СТАРА ХИДРОИЗОЛАЦИЯ", unit="м2"),
            Candidate(ref="exact_wrong_unit", text="ДЕМОНТАЖ НА СТАРА ЧЕРНА ХАРТИЯ", unit="м3"),
        ]
        result = best_match(
            "ДЕМОНТАЖ НА СТАРА ЧЕРНА ХАРТИЯ", cands, query_unit="м2"
        )
        assert result.candidate is not None
        assert result.candidate.ref == "exact_wrong_unit"
        assert result.score is not None
        assert "unit_mismatch" in result.score.reasons
        assert result.is_confident is False

    def test_exact_twin_is_not_overridden_by_the_median_pool(self) -> None:
        """A verbatim row must keep its own rate on composite-scope lines.

        "Доставка и монтаж" opens the pooled-median path, where every
        same-scope same-unit candidate is treated as one product's price
        observation. When the winner is a word-for-word twin the pool is
        not evidence - the twin's own rate is.
        """
        cands = [
            Candidate(
                ref="twin",
                text="ДОСТАВКА И МОНТАЖ НА ВОДОСТОЧНИ КАЗАНЧЕТА",
                unit="бр",
                payload={"unit_rate": Decimal("45")},
            ),
            Candidate(
                ref="pool_a",
                text="ДОСТАВКА И МОНТАЖ НА ВОДОСТОЧНИ ТРЪБИ",
                unit="бр",
                payload={"unit_rate": Decimal("180")},
            ),
            Candidate(
                ref="pool_b",
                text="ДОСТАВКА И МОНТАЖ НА ВОДОСТОЧНИ КОЛЯНА",
                unit="бр",
                payload={"unit_rate": Decimal("8")},
            ),
        ]
        result = best_match(
            "ДОСТАВКА И МОНТАЖ НА ВОДОСТОЧНИ КАЗАНЧЕТА", cands, query_unit="бр"
        )
        assert result.candidate is not None
        assert result.candidate.ref == "twin"
        # The pool must not run: no foreign median may pin itself onto the twin.
        assert result.median_rate is None
        assert result.median_candidate is None
        assert result.pool_size == 0


# ── Declared-spec conflicts ─────────────────────────────────────────────────


class TestSpecConflicts:
    def test_typed_specs_extract(self) -> None:
        specs = extract_specs("Тръба PE100 Ф75 PN10")
        assert specs["diameter"] == {"75"}
        assert specs["pressure"] == {"10"}

    def test_cm_and_decimal_metre_are_one_value(self) -> None:
        # 10 cm and 0,10 m are the same dimension; a comma decimal must not
        # read as two separate numbers.
        assert extract_specs("Настилка 10 cm") == extract_specs("Замазка 0,10 м")
        assert spec_conflicts("Настилка 10 cm", "Замазка 0,10 м") == []

    def test_every_diameter_glyph_reads_as_a_diameter(self) -> None:
        # 2026-12-03: the shared extractor folded Ø to Latin "o" and never
        # folded ∅ (U+2205), so a spaced "Ø 110" and every "∅50" read as
        # size-silent - 678 awarded analyses never conflicted on bore and
        # "PVC ф 25" was priced as "PVC тръби Ø 110".
        for text in ("PVC тръби Ø 110", "PVC тръби Ø110", "тръби ø 110 мм",
                     "СПИРАТЕЛНИ КРАНОВЕ ∅110", "тапа ∅ 110", "Тръба ф 110"):
            assert extract_specs(text)["diameter"] == {"110"}, text
        assert extract_specs("Тройник ∅110/∅63 PN10")["diameter"] == {"110", "63"}
        assert spec_conflicts("PVC ф 25 с фасонни части", "PVC тръби Ø 110") == ["diameter"]
        assert spec_conflicts("Тръба ф 50", "СПИРАТЕЛНИ КРАНОВЕ ∅50") == []

    def test_inch_sizes_compare_as_sizes(self) -> None:
        # 2026-12-03: 'ф 3/4"' read as a 3 mm bore plus a 3x4 pair, so a
        # 3/4" valve conflicted with '∅20' (its own DN) and agreed with 1".
        from app.modules.cost_match.matcher import comparable_specs

        three_q = comparable_specs('спирателни кранове ф 3/4"')
        assert three_q["inch_connection"] == {"0.75"} and "diameter" not in three_q
        assert "dim_pair" not in three_q
        # bills write 1 1/2" as 11/2" - never eleven halves
        assert comparable_specs('тротоарен ск 11/2"')["inch_connection"] == {"1.5"}
        assert spec_conflicts('спирателни кранове ф 3/4"', "СПИРАТЕЛНИ КРАНОВЕ ∅20") == []
        assert spec_conflicts('спирателни кранове ф 3/4"', "СК DN25") == ["diameter"]
        assert spec_conflicts('спирателни кранове ф 3/4"', 'СК 1" с изпразнител') == ["inch_connection"]
        assert spec_conflicts("преход от ф 3/4''/25", 'РР преход ф25/ 3/4"') == []
        assert spec_conflicts('Обратна клапа 11/4"', 'Обратна клапа 1 1/4"') == []

    def test_a_bore_ceiling_is_a_bracket(self) -> None:
        from app.modules.cost_match.matcher import comparable_specs

        assert comparable_specs("Топлоизолация по тръби до ф25")["diameter"] == {"<=25"}
        assert spec_conflicts("ТОПЛОИЗОЛАЦИЯ НА ТРЪБИ ф 20", "Топлоизолация по тръби до ф25") == []
        assert spec_conflicts("ТОПЛОИЗОЛАЦИЯ НА ТРЪБИ ф 63", "Топлоизолация по тръби до ф25") == ["diameter"]
        assert spec_conflicts("Тръби от ф20 до ф40", "тръба ф32") == []
        assert spec_conflicts("Тръби от ф20 до ф40", "тръба ф63") == ["diameter"]
        # two brackets are one product only when they are the same bracket
        assert spec_conflicts("изпитване тръбопроводи до ф100", "ИЗПИТВАНЕ ДО Ф150") == ["diameter"]
        assert spec_conflicts("изпитване тръбопроводи до ф100", "ИЗПИТВАНЕ ТРЪБОПРОВОДИ ДО ф100") == []

    def test_diameter_sign_and_inner_bore_read_as_a_bore(self) -> None:
        from app.modules.cost_match.matcher import comparable_specs

        assert comparable_specs("тапа ⌀100")["diameter"] == {"100"}
        assert comparable_specs("топлоизолация за тръбите Di40")["diameter"] == {"40"}
        assert comparable_specs("гофрирани тръби DN ID300 SN8")["diameter"] == {"300"}
        assert spec_conflicts("тапа ⌀100", "Тапа DN 50") == ["diameter"]

    def test_the_stored_identity_reading_does_not_move(self) -> None:
        # ``extract_specs`` feeds the signature stored on 293k corpus rows
        # (``hash_lane.spec_set``) and the corpus price matcher. No lane
        # re-mints ``hash_lane``, so the comparison readings above stay out
        # of it: moving them in would leave 8,668 stored signatures stale.
        assert extract_specs('спирателни кранове ф 3/4"') == {"diameter": {"3"}, "dim_pair": {"3x4"}}
        assert extract_specs("Топлоизолация по тръби до ф25") == {"diameter": {"25"}}
        assert extract_specs("тапа ⌀100") == {}

    def test_disjoint_declared_values_conflict(self) -> None:
        assert spec_conflicts("Тръба Ф75 PN10", "Тръба Ф110 PN10") == ["diameter"]
        assert spec_conflicts("Настилка 10 cm", "Замазка 15 cm") == ["dim_len"]
        assert spec_conflicts("Бетон C30/37", "Beton C25/30") == ["concrete"]

    def test_silence_is_never_a_conflict(self) -> None:
        # A row that declares no diameter may still be the right generic
        # price - only two declared, disjoint sets disagree.
        assert spec_conflicts("Тръба Ф75 PN10", "Тръба PN10 за вода") == []
        assert spec_conflicts("Тръба за вода", "Тръба Ф110 PN10") == []

    def test_spec_conflict_halves_confidence(self) -> None:
        good = score_match("тръба полиетиленова ф75 pn10", "тръба полиетиленова ф75 pn10")
        bad = score_match("тръба полиетиленова ф75 pn10", "тръба полиетиленова ф110 pn10")
        assert bad.confidence < good.confidence
        assert "spec_conflict" in bad.reasons
        assert bad.factors["spec_conflict"] == 1.0
        # A declared Ф75 vs Ф110 disagreement must drop a verbatim-looking
        # row out of the confident band even when the prose is identical.
        assert bad.confidence < HIGH_CONFIDENCE

    def test_bracket_ceiling_covers_a_point_inside_it(self) -> None:
        # "up to 0,5 m" is a declared coverage ceiling: a 12 cm slab sits
        # inside it, so the row is evidence - not agreement proof, but not
        # a conflict either. A point past the ceiling is the real conflict.
        assert spec_conflicts("плочници 12 cm", "събаряне при дебелина до 0,5 м") == []
        assert spec_conflicts("плочници 60 cm", "събаряне при дебелина до 0,5 м") == ["dim_len"]
        # Coverage stays review-grade: a bound answer is corroboration, and
        # a mid-band score still lands in the queue for a person.
        score = score_match("събаряне на плочници 12 cm", "събаряне при дебелина до 0,5 м")
        assert "spec_conflict" not in score.reasons
        assert score.confidence < HIGH_CONFIDENCE

    def test_wattage_range_mints_bounds(self) -> None:
        # "10-29W" is a declared interval, not the point 29: it mints the
        # two bounds so a point inside (18W) fits and a point outside
        # (40W) provably disagrees.
        assert extract_specs("уличен LED осветител 10-29W")["wattage"] == {
            ">=10", "<=29"}
        assert extract_specs("40 W LED Панел")["wattage"] == {"40"}
        assert spec_conflicts(
            "уличен LED осветител 10-29W", "18 W LED Панел") == []
        assert spec_conflicts(
            "уличен LED осветител 10-29W", "40 W LED Панел") == ["wattage"]

    def test_wattage_bound_forms(self) -> None:
        # "до 40W" is a ceiling; a fixture under it never conflicts.
        assert extract_specs("парков LED осветител до 40W")["wattage"] == {"<=40"}
        assert spec_conflicts(
            "парков LED осветител до 40W", "40 W LED Панел") == []
        assert spec_conflicts(
            "парков LED осветител до 40W", "LED прожектор 100W") == ["wattage"]

    def test_protection_ip_is_a_spec_class(self) -> None:
        assert extract_specs("осветително тяло IP65")["protection_ip"] == {"65"}
        assert spec_conflicts(
            "аплик IP44", "аплик IP65") == ["protection_ip"]
        # A camera model tail is not an IP rating.
        assert "protection_ip" not in extract_specs("камера IP-310 4G")

    def test_razbivane_maps_to_demolition_concept(self) -> None:
        assert "demolition" in canonical_tokens("разбиване")
        assert "demolition" in canonical_tokens("разбивка")

    def test_candidate_extra_vocabulary_refines_a_fully_answered_ask(self) -> None:
        # The row answers every word the bill asks and adds spec-sheet
        # detail of its own ("tiling"/mortar classifiers, крепеж). Same
        # direction rule as spec classes: candidate-extra refines, it can
        # never leave the pair parked at review.
        score = score_match(
            "Иззиждане на 25 см. тухлен зид",
            "Доставка и изграждане на тухлена зидария с дебелина 25см, с керамични тухли",
            query_unit="м³", candidate_unit="м³",
        )
        assert "work_incomplete" not in score.factors
        assert any(r.startswith("unexplained_extra:") for r in score.reasons)
        assert score.confidence >= HIGH_CONFIDENCE

    def test_query_side_vocabulary_still_blocks(self) -> None:
        # "вент. решетка тип СВР ... с регулиране" asks for a ventilation
        # grille the row never answers - a cast-iron drain cover is not
        # the counterpart, however much of its own prose it adds.
        score = score_match(
            "Доставка и монтаж на вент. решетка тип СВР 325х125 с регулиране",
            "Доставка и монтаж на чугунен капак с решетка и кофа за тиня (листоуловител)",
            query_unit="бр.", candidate_unit="бр.",
        )
        assert score.factors["work_incomplete"] == 1.0
        assert score.confidence < HIGH_CONFIDENCE

    def test_included_terms_count_as_answered(self) -> None:
        # "вкл.страници и чела" declares the fronts inside the row's scope:
        # a bill asking for чела is covered by that inclusion clause, not
        # left as unexplained vocabulary.
        score = score_match(
            "Доставка и монтаж на чела стълби, гранит",
            "Настилка от гранитогрес по стълби, вкл.страници и чела",
        )
        assert "unexplained:чела" not in score.reasons

    def test_count_separator_fragment_is_not_vocabulary(self) -> None:
        # "5 бр.x1.35м" tokenizes the 'x' separator with the leading digit;
        # the lengths already land in dim_len, so 'x1' is not an ask.
        score = score_match(
            "Доставка и монтаж на чела стълби 10 бр.x1.35м. и 5 бр.x1.90м",
            "Настилка от гранитогрес по стълби, вкл.страници и чела",
        )
        assert not any(r == "unexplained:x1" for r in score.reasons)


# ── Decimal-exact money pass-through ────────────────────────────────────────


class TestMoneyPassThrough:
    def test_decimal_rate_is_preserved_exactly(self) -> None:
        cand = Candidate(ref="c1", text="concrete", payload={"unit_rate": Decimal("123.45")})
        assert suggestion_rate(cand) == Decimal("123.45")

    def test_string_rate_parsed_without_float_error(self) -> None:
        cand = Candidate(ref="c1", text="concrete", payload={"unit_rate": "0.10"})
        rate = suggestion_rate(cand)
        assert rate == Decimal("0.10")
        # Decimal preserves the exact value that a float would corrupt.
        assert rate + Decimal("0.20") == Decimal("0.30")

    def test_missing_or_unparseable_rate_is_none(self) -> None:
        assert suggestion_rate(Candidate(ref="c1", text="concrete")) is None
        assert suggestion_rate(Candidate(ref="c1", text="x", payload={"unit_rate": "n/a"})) is None


class TestActionFamily:
    """Work-type verb polarity: demolition vs installation must not match."""

    def test_demolition_line_against_install_row_conflicts(self) -> None:
        score = score_match(
            "Демонтаж на теракот под- санитарни помещения",
            "Доставка и направа на облицовка по стени от фаянс в кухня",
            query_unit="м2", candidate_unit="м2",
        )
        assert "action_conflict" in score.reasons
        assert score.factors["action_factor"] == pytest.approx(0.5)
        assert score.confidence < REVIEW_CONFIDENCE

    def test_install_line_against_demolition_row_conflicts(self) -> None:
        score = score_match(
            "Доставка и монтаж на керемиди",
            "ДЕМОНТАЖ НА КЕРЕМИДИ ВКЛ. СВАЛЯНЕ",
            query_unit="м2", candidate_unit="м2",
        )
        assert "action_conflict" in score.reasons
        assert score.confidence < REVIEW_CONFIDENCE

    def test_same_family_marks_action_match(self) -> None:
        score = score_match(
            "Разваляне на тухлена зидария",
            "РАЗВАЛЯНЕ НА ТУХЛЕНА ЗИДАРИЯ 250 ММ",
            query_unit="м3", candidate_unit="м3",
        )
        assert "action_match" in score.reasons
        assert "action_conflict" not in score.reasons

    def test_undeclared_candidate_family_stays_neutral(self) -> None:
        # A catalogue row with no work verb declares no family, so nothing
        # is certain enough to penalise - it stays reviewable on its nouns.
        score = score_match(
            "Къртене на мазилка",
            "ВЪТРЕШНА ВАРОВА МАЗИЛКА ПО СТЕНИ",
            query_unit="м2", candidate_unit="м2",
        )
        assert "action_conflict" not in score.reasons
        assert score.factors["action_factor"] == 1.0

    def test_delivery_is_not_an_action_family(self) -> None:
        # Nearly every Bulgarian line says "доставка"; it must never seed
        # a family on its own, or everything would conflict with everything.
        score = score_match(
            "Доставка на керемиди",
            "ПОЛАГАНЕ НА КЕРЕМИДИ",
            query_unit="м2", candidate_unit="м2",
        )
        assert "action_conflict" not in score.reasons

    def test_izzizhdane_is_construction_not_demolition(self) -> None:
        # "Иззиждане" = erecting masonry (bricking an opening shut) - the
        # process, not the teardown. It must share the installation concept
        # and never collide with the demolition family.
        assert "installation" in canonical_tokens("Иззиждане")
        assert "demolition" not in canonical_tokens("Иззиждане")

    def test_kurtene_maps_to_demolition_concept(self) -> None:
        assert "demolition" in canonical_tokens("Къртене")
        assert "demolition" in canonical_tokens("разкъртване")


class TestBoilerplateTailCut:
    """"вкл…" / ". крайна цена" / "съгласно …" tails declare price scope, not
    product identity: the match head ends at the first such marker."""

    def test_vkl_tail_twin_is_exact(self) -> None:
        score = score_match(
            "Доставка и полагане на геотекстил, включително всички свързани "
            "с това разходи, съгласно изискванията на ТС",
            "Доставка и полагане на геотекстил. крайна цена",
            query_unit="м2", candidate_unit="м2",
        )
        assert score.factors["exact"] == 1.0
        assert score.confidence == pytest.approx(1.0)
        assert "exact_match" in score.reasons

    def test_vkl_abbreviation_keeps_included_work(self) -> None:
        score = score_match(
            "ДЕМОНТАЖ НА КЕРЕМИДИ ВКЛ. СВАЛЯНЕ",
            "Демонтаж на керемиди",
            query_unit="м2", candidate_unit="м2",
        )
        assert score.factors["exact"] == 0.0
        assert score.confidence < HIGH_CONFIDENCE

    def test_head_twin_beats_pooled_partial(self) -> None:
        # The lamination row shares the "включително всички…" boilerplate but
        # is a different product: head truncation must keep it out of the
        # exact race AND out of the median pool.
        result = best_match(
            "Доставка и полагане на геотекстил, включително всички свързани "
            "с това разходи, съгласно изискванията на ТС",
            [
                Candidate(
                    ref="lam",
                    text="Доставка и монтаж на поли и обшивки от поцинкована "
                    "ламарина около комини, капандури, табакери, включително "
                    "крепежи всички необходими дейности за монтажа",
                    unit="м2",
                    payload={"unit_rate": "8.95", "currency": "EUR", "code": "OPR2-000052"},
                ),
                Candidate(
                    ref="twin",
                    text="Доставка и полагане на геотекстил. крайна цена",
                    unit="м2",
                    payload={"unit_rate": "4.99", "currency": "EUR", "code": "OPR3-001043"},
                ),
            ],
            query_unit="м2",
        )
        assert result.candidate is not None and result.candidate.ref == "twin"
        assert result.score is not None and result.score.factors["exact"] == 1.0
        assert result.median_rate is None

    def test_krayna_tsena_alone_cuts(self) -> None:
        score = score_match(
            "Монтаж на спирателен кран ф32",
            "Монтаж на спирателен кран ф32. крайна цена",
            query_unit="бр", candidate_unit="бр",
        )
        assert score.factors["exact"] == 1.0

    def test_head_difference_still_matters(self) -> None:
        # Same boilerplate, different heads: must NOT be a twin.
        score = score_match(
            "Доставка и полагане на геотекстил, вкл. разходи",
            "Доставка и полагане на геомрежа. крайна цена",
            query_unit="м2", candidate_unit="м2",
        )
        assert score.factors["exact"] == 0.0

    def test_pool_excludes_foreign_currency(self) -> None:
        # A median across mixed denominations is not a price: the pool only
        # admits rows sharing the winning candidate's currency.
        result = best_match(
            "Доставка и монтаж на тръби ф50",
            [
                Candidate(
                    ref="eur-a",
                    text="Доставка и монтаж на тръби ф50 едно",
                    unit="м",
                    payload={"unit_rate": "10", "currency": "EUR", "code": "A"},
                ),
                Candidate(
                    ref="usd-b",
                    text="Доставка и монтаж на тръби ф50 две",
                    unit="м",
                    payload={"unit_rate": "999", "currency": "USD", "code": "B"},
                ),
            ],
            query_unit="м",
        )
        if result.median_rate is not None:
            assert result.pool_refs <= {r for r in result.pool_refs}
            # USD member must not enter the EUR pool
            usd_in_pool = any(
                ref == "usd-b" for ref in result.pool_refs
            )
            assert not usd_in_pool


class TestMasonrySafeUnits:
    """Brickwork is bought per м². A м³ brick line with no declared
    thickness still answers to the per-м² price book, and a per-м³ brick
    candidate is only eligible when a thickness makes the volume real."""

    def test_area_candidate_cannot_price_a_volume_brick_line(self) -> None:
        score = score_match(
            "Иззиждане на отвори с тухла",
            "Зидане на преградни стени от тухла",
            query_unit="м³", candidate_unit="м²",
        )
        assert score.factors["unit_factor"] < 1.0
        assert "unit_mismatch" in score.reasons

    def test_volume_candidate_uses_the_same_declared_dimension(self) -> None:
        score = score_match(
            "Иззиждане на отвори с тухла",
            "Зидане на преградни стени от тухла",
            query_unit="м³", candidate_unit="м³",
        )
        assert score.factors["unit_factor"] == 1.0
        assert "unit_match" in score.reasons

    def test_volume_candidate_with_thickness_stays_eligible(self) -> None:
        score = score_match(
            "Иззиждане на отвори с тухла",
            "Доставка и изграждане на тухлена зидария с дебелина 25см, "
            "с керамични решетъчни тухли, на вароциментов разтвор",
            query_unit="м³", candidate_unit="м³",
        )
        assert score.factors["unit_factor"] == 1.0
        assert "masonry_m3_thickness" in score.reasons

    def test_query_thickness_keeps_volume_candidates_eligible(self) -> None:
        score = score_match(
            "Иззиждане на 25 см. тухлен зид",
            "Зидане на тухлен зид",
            query_unit="м³", candidate_unit="м³",
        )
        assert score.factors["unit_factor"] == 1.0
        assert "masonry_m3_thickness" in score.reasons

    def test_izzizhdane_alone_triggers_the_rule(self) -> None:
        # "Иззиждане" means bricklaying even without the word "тухла".
        score = score_match(
            "Иззиждане на отвори",
            "Зидане на отвори в прегради",
            query_unit="м³", candidate_unit="м²",
        )
        assert score.factors["unit_factor"] < 1.0
        assert "unit_mismatch" in score.reasons

    def test_same_dimension_row_wins_over_area_row(self) -> None:
        result = best_match(
            "Иззиждане на отвори с тухла",
            [
                Candidate(ref="m3", text="Зидане на отвори с тухла", unit="м³",
                          payload={"unit_rate": "145", "currency": "EUR"}),
                Candidate(ref="m2", text="Зидане на отвори с тухла", unit="м²",
                          payload={"unit_rate": "25", "currency": "EUR"}),
            ],
            query_unit="м³",
        )
        assert result.candidate is not None and result.candidate.ref == "m3"

    def test_non_masonry_volume_pairs_are_untouched(self) -> None:
        # Reinforced-concrete walls legitimately price per м³: the brickwork
        # rule must not leak into generic "стена" text.
        score = score_match(
            "Стоманобетонова стена дебелина 20см",
            "Стоманобетонова стена",
            query_unit="м³", candidate_unit="м²",
        )
        assert score.factors["unit_factor"] < 1.0
        assert "masonry_m2_equiv" not in score.reasons
        assert "masonry_m3_no_thickness" not in score.reasons

    def test_concrete_volume_to_volume_untouched(self) -> None:
        score = score_match(
            "Доставка на бетон C30/37",
            "Бетон C30/37",
            query_unit="м³", candidate_unit="м³",
        )
        assert score.factors["unit_factor"] == 1.0
        assert "unit_match" in score.reasons

    def test_verbatim_m3_twin_is_not_penalized(self) -> None:
        # The learned ruling "Иззиждане на отвори с тухла" @ м³ is the SAME
        # row word-for-word: the no-thickness rule gates foreign evidence,
        # never the operator's own declared line.
        score = score_match(
            "Иззиждане на отвори с тухла",
            "Иззиждане на отвори с тухла",
            query_unit="м³", candidate_unit="м³",
        )
        assert score.factors["exact"] == 1.0
        assert score.factors["unit_factor"] == 1.0
        assert score.confidence == pytest.approx(1.0)
        assert "masonry_m3_verbatim" in score.reasons


class TestConfirmedRulingAuthority:
    def _row(self, ref, rate, source, as_of="", created="2026-10-07"):
        return Candidate(
            ref=ref, text="Циркулационна помпа", unit="бр.",
            payload={"source": source, "unit_rate": str(rate), "currency": "EUR",
                     "price_as_of": as_of, "created_at": created},
        )

    def test_book_and_echo_contest_as_one_cohort(self) -> None:
        # Operator's pricelist holds 1000; a line confirmation declares 1600.
        # One corpus, one cohort: both are declared rows of equal standing,
        # the tie resolves by order, and the 1.6x clash surfaces as
        # disagreement for a person to arbitrate instead of hiding.
        result = best_match("Циркулационна помпа", [
            self._row("book", 1000, "operator_pricelist"),
            self._row("conf", 1600, "estimate_confirmed"),
        ], query_unit="бр.")
        assert result.candidate is not None and result.candidate.ref == "book"
        assert "corpus_price_disagreement" in result.score.reasons
        assert not result.is_confident

    def test_confirmed_echo_wins_when_no_book(self) -> None:
        # With no book twin, a confirmed ruling still outranks references.
        result = best_match("Циркулационна помпа", [
            self._row("ref", 1000, "reference_web"),
            self._row("conf", 1600, "estimate_confirmed"),
        ], query_unit="бр.")
        assert result.candidate is not None and result.candidate.ref == "conf"

    def test_two_confirmed_rulings_still_disagree(self) -> None:
        result = best_match("Циркулационна помпа", [
            self._row("confA", 1600, "estimate_confirmed"),
            self._row("confB", 3000, "estimate_confirmed"),
        ], query_unit="бр.")
        assert "corpus_price_disagreement" in result.score.reasons
        assert not result.is_confident


# ── Comma-head agreement ────────────────────────────────────────────────────


class TestCommaHead:
    """The text up to the first clause comma is the work phrase; the tail is
    inclusions and specs. A pending-review candidate whose head equals the
    line's head states the same job and is shown first."""

    def test_tail_inclusions_do_not_hide_the_shared_head(self) -> None:
        assert comma_heads_match(
            "Доставка и монтаж на стоманотръбен стълб до H=5,5 м., "
            "включително фундамент, табло, прекъсвач",
            "Доставка и монтаж на стоманотръбен стълб до H=5,5 м.",
        )

    def test_decimal_comma_never_splits_the_head(self) -> None:
        # 'ф 110,5' is a measure, not a clause boundary.
        assert comma_heads_match("Доставка на кабел, ф 110,5", "Доставка на кабел")

    def test_word_order_variants_still_agree(self) -> None:
        assert comma_heads_match(
            "Монтаж на рогатка единична, на стълб до 9 м",
            "Рогатка единична - монтаж",
        )

    def test_different_work_phrases_do_not_agree(self) -> None:
        assert not comma_heads_match(
            "Демонтаж на рогатка от стълб с височина до 9 м.",
            "Демонтаж на рогатка единична",
        )

    def test_one_token_head_is_too_generic_to_count(self) -> None:
        # 'Демонтаж' alone describes a family, not a job.
        assert not comma_heads_match("Демонтаж", "Демонтаж на прозорци")

    def test_missing_comma_keeps_the_whole_phrase(self) -> None:
        assert comma_heads_match("Доставка на кабел", "Доставка на кабел, меден")
