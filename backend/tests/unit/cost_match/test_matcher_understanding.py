# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Pure (no-DB) tests for the matcher understanding layer.

Every behaviour here was a measured golden-harness failure first:

* a personnel-training line nearly bridged to an HVAC chiller on the mass
  noun "работа" (0.29, one stem below the review floor);
* the bill's Latin ``m`` and the corpus's Cyrillic ``м`` counted as
  different units, letting a per-КИЛОМЕТЪР rate win a per-метър line;
* "долен слой" (lower layer) priced as "горен слой" (upper layer);
* a divergent two-price pool reported a median no supplier ever quoted.

These tests stay away from the database entirely - the matcher's contract
is pure functions, and the understanding layer keeps that contract.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.cost_match.domains import domain_of, domains_conflict
from app.modules.cost_match.matcher import (
    REVIEW_CONFIDENCE,
    Candidate,
    best_match,
    canonical_tokens,
    score_match,
    spec_conflicts,
    unit_rate_factor,
    units_compatible,
)


class TestDomainGate:
    def test_training_line_cannot_match_chiller(self) -> None:
        score = score_match(
            "Обучение на персонал за работа със системата",
            "Въздухо-охлаждаем водо-охлаждащ агрегат за външен монтаж Инверторен чилър",
            query_unit="бр.",
            candidate_unit="бр.",
        )
        assert score.confidence == 0.0
        assert any(r.startswith("domain_conflict:services:hvac") for r in score.reasons)

    def test_unknown_side_never_blocks(self) -> None:
        assert domain_of("qxz something unclassifiable") is None
        assert domains_conflict(None, "hvac") is False
        assert domains_conflict("services", None) is False

    def test_adjacent_trades_are_not_conflicts(self) -> None:
        assert domains_conflict("plumbing", "hvac") is False
        assert domains_conflict("roofing", "waterproofing") is False

    def test_disjoint_trades_conflict(self) -> None:
        assert domains_conflict("services", "hvac") is True
        assert domains_conflict("plumbing", "elv") is True

    def test_classifier_cases(self) -> None:
        assert domain_of("Обучение на персонал за работа със системата") == "services"
        assert domain_of("PVC-U коляно - 90° - лепене Ø 50") == "plumbing"
        assert domain_of("Масов машинен изкоп") == "earthworks"
        assert domain_of("Доставка и монтаж на кабел СВТ 3х2,5") == "electrical"


class TestCrossScriptUnits:
    def test_latin_m_is_cyrillic_m(self) -> None:
        assert units_compatible("m", "м") is True
        assert units_compatible("m2", "м²") is True

    def test_metre_and_kilometre_convert_across_scripts(self) -> None:
        assert float(unit_rate_factor("км", "m")) == pytest.approx(0.001)
        assert float(unit_rate_factor("м", "km")) == pytest.approx(1000)

    def test_incompatible_dimensions_still_refuse(self) -> None:
        assert unit_rate_factor("м2", "м3") is None

    def test_bulgarian_linear_meter_is_length_not_litre(self) -> None:
        # Regression: л.м normalised to лм, missed the unit table, and the
        # first-word fallback stole л (litre) -> a per-лм precedent minted
        # 1000x onto a м3 line.
        assert float(unit_rate_factor("лм", "м")) == pytest.approx(1)
        assert float(unit_rate_factor("л.м", "м")) == pytest.approx(1)
        assert float(unit_rate_factor("л.м.", "m")) == pytest.approx(1)
        assert unit_rate_factor("лм", "м3") is None
        assert unit_rate_factor("л.м", "м3") is None
        # litres still convert to м3 - a per-л rate is 1000x a per-м3 rate
        assert float(unit_rate_factor("л", "м3")) == pytest.approx(1000)

    def test_same_unit_twin_beats_kilometre_twin(self) -> None:
        result = best_match(
            "Трасиране на кабелна линия",
            [
                Candidate(ref="KM", text="Трасиране на кабелна линия", unit="км",
                          payload={"unit_rate": "1250", "currency": "EUR"}),
                Candidate(ref="M", text="Трасиране на кабелна линия", unit="м",
                          payload={"unit_rate": "1.0", "currency": "EUR"}),
            ],
            query_unit="m",
        )
        assert result.candidate is not None
        assert result.candidate.ref == "M"


class TestLabourUnits:
    """чч (човеко-час) prices labour rates ONLY - never machine-hours."""

    def test_manhour_spellings_all_labour(self) -> None:
        for u in ("чч", "ч.ч.", "ч.ч", "ч/ч", "чов.ч", "човекочас", "чел.ч",
                  "р.д.", "р.д", "работен ден", "работни дни", "човекоден"):
            assert units_compatible(u, "чч") is True, u

    def test_bare_hour_is_labour(self) -> None:
        # Corpus evidence: every HOUR/hour row is a worker rate (РАБОТНИК/труд).
        for u in ("ч", "час", "часове", "hour", "HOUR", "hours"):
            assert units_compatible(u, "чч") is True, u

    def test_machine_hours_refuse_manhours(self) -> None:
        for u in ("машиночас", "машиносмяна", "мсм", "ден", "денонощие"):
            assert units_compatible(u, "чч") is False, u

    def test_machine_hours_stay_machine_compatible(self) -> None:
        assert units_compatible("машиночас", "машиносмяна") is True
        assert units_compatible("ден", "машиносмяна") is True

    def test_workday_converts_to_manhours(self) -> None:
        # A р.д.-quoted rate divides by 8 onto a per-чч bill line.
        assert float(unit_rate_factor("р.д.", "чч")) == pytest.approx(0.125)
        assert float(unit_rate_factor("чч", "р.д.")) == pytest.approx(8)

    def test_machine_hour_has_no_manhour_conversion(self) -> None:
        assert unit_rate_factor("чч", "машиносмяна") is None
        assert unit_rate_factor("чч", "ден") is None

    def test_manhour_line_takes_labour_row_not_machine_row(self) -> None:
        result = best_match(
            "Прозвъняване на електрическа инсталация",
            [
                Candidate(ref="LAB", text="Прозвъняване електрическа инсталация", unit="ч.ч",
                          payload={"unit_rate": "25", "currency": "BGN"}),
                Candidate(ref="MACH", text="Прозвъняване електрическа инсталация", unit="машиносмяна",
                          payload={"unit_rate": "200", "currency": "BGN"}),
            ],
            query_unit="чч",
        )
        assert result.candidate is not None
        assert result.candidate.ref == "LAB"


class TestSpellingVariants:
    """Phonetic misspellings of loanwords fold onto the canonical token."""

    def test_ruckwand_variants_share_canonical(self) -> None:
        for w in ("рукванд", "рюкванд", "рокванд", "рикванд", "руквант",
                  "рюквант", "роквант", "рукванди", "рукванда"):
            assert "ruckwand" in canonical_tokens(w), w

    def test_misspelled_line_hits_corpus_row(self) -> None:
        result = best_match(
            "Доставка и монтаж на рюкванд L=1900мм",
            [Candidate(ref="RW", text="Доставка и монтаж на рукванд L=1900мм",
                       unit="бр.", payload={"unit_rate": "77", "currency": "EUR"})],
            query_unit="бр.",
        )
        assert result.candidate is not None
        assert result.candidate.ref == "RW"
        assert result.score is not None and result.score.confidence >= 0.9


class TestStairObject:
    """стъпало/стълбище resolve a stairs object; bare стълб stays a pole."""

    def test_step_line_conflicts_with_window_object(self) -> None:
        sc = score_match(
            "Оформяне на подводно стъпало от кота - 0,20 до кота - 0,50",
            "Доставка монтаж външна алуминиева витрина размер 260/980см - кота +0,30 до кота + 10,20",
            query_unit="м", candidate_unit="бр.",
        )
        assert sc.confidence == 0.0
        assert any(r.startswith("work_object_conflict:stairs:window") for r in sc.reasons)

    def test_pole_never_reads_as_stairs(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Доставка изтегляне кабел СВТ 2х4 мм2 по стълб").object != "stairs"
        assert parse_work("стълбове ф60мм пътни знаци").object != "stairs"

    def test_stair_forms_label(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        for t in ("Оформяне на подводно стъпало", "монтаж на стълба",
                  "монтаж на стълбче за басейн", "Полагане на гранитни стъпала"):
            assert parse_work(t).object == "stairs", t


class TestExcavationBoilerplateLines:
    """KCC excavation lines whose включително tail bundles loading, haul and
    dump shaping (оформянето му) must price against excavation rows - never
    against an elevator sharing the tail's install-shaped vocabulary."""

    _TAIL = (", включително натоварване, транспортиране на определено "
             "разстояние, разтоварване на регламентирано депо и оформянето "
             "му, съгласно изискванията на ТС")
    _ELEVATOR = ("Доставка и монтаж асансьор 3 спирки 450 кг. 6 лица "
                 "/двупроходен/в съответствие с НАРЕДБА № РД-02-20-2")

    def test_dump_shaping_does_not_bridge_to_installation(self) -> None:
        sc = score_match("Изкоп за съоръжения" + self._TAIL, self._ELEVATOR,
                         query_unit="м3", candidate_unit="бр")
        assert sc.confidence == 0.0
        assert "unit_mismatch" in sc.reasons
        assert "no_content_overlap" in sc.reasons

    def test_excavation_row_outranks_elevator_on_every_line(self) -> None:
        cases = [
            ("Изкоп на горния слой почва", "Изкоп горния слой почва"),
            ("Изкоп за окопи и дренажи", "Изкоп окопи дренажи"),
            ("Изкоп за съоръжения", "Изкоп съоръжения"),
        ]
        for head, candidate in cases:
            line = head + self._TAIL
            dig = score_match(line, candidate, query_unit="м3", candidate_unit="м3")
            lift = score_match(line, self._ELEVATOR, query_unit="м3", candidate_unit="бр")
            assert dig.confidence > 0, (line, dig.reasons)
            assert lift.confidence == 0.0, (line, lift.reasons)
            assert dig.confidence > lift.confidence

    def test_excavation_only_candidate_is_not_vetoed_by_tail_ops(self) -> None:
        from app.modules.cost_match.bulgarian import compare_work
        conflicts, _missing = compare_work(
            "Изкоп за окопи и дренажи" + self._TAIL, "Изкоп окопи дренажи")
        assert not any(c.startswith("work_operation_bundle_conflict") for c in conflicts)


class TestCensusVocabulary:
    """KCC-census additions: corridor/filter/cassette semantics, pool, HVAC,
    electrical and sanitary families, commissioning and site operations."""

    def test_bare_koridor_is_not_a_lane_rope(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Доставка и монтаж на врата за коридор").object != "lane_rope"
        assert parse_work("Боядисване на стени в коридор").object != "lane_rope"
        assert parse_work("Доставка и монтаж на плувен коридор за басейн").object == "lane_rope"

    def test_filter_and_cassette_conflict(self) -> None:
        sc = score_match(
            "Доставка и монтаж на пясъчен филтър",
            "Доставка и монтаж на касета",
        )
        assert sc.confidence == 0.0
        assert any("work_object_conflict:filter:cassette" in r for r in sc.reasons)

    def test_cartridge_filter_is_a_filter(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Монтаж на касетъчен филтър").object == "filter"
        assert parse_work("Доставка на филтърна касета").object == "filter"
        sc = score_match(
            "Доставка и монтаж на касетъчен филтър",
            "Доставка и монтаж на пясъчен филтър",
        )
        assert sc.confidence > 0.5

    def test_bare_cassette_labels_without_implying_filter(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Доставка на касета").object == "cassette"
        assert parse_work("Монтаж на касетъчна секция").object == "cassette"

    def test_pool_families_label(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Полагане на преливен улей").object == "gutter"
        assert parse_work("Облицоване на улеи").object == "gutter"
        assert parse_work("Монтаж на преливен борд").object == "curb"
        assert parse_work("Монтаж на дюза за басейн").object == "pool_fitting"
        assert parse_work("Плувен басейн с дъно от мозайка").object == "pool"

    def test_hvac_families_label(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Монтаж на вентилационна решетка НЖР").object == "grille"
        assert parse_work("Монтаж на въздуховодна клапа").object == "damper"
        assert parse_work("Монтаж на шумозаглушител").object == "silencer"
        assert parse_work("Доставка на рекуператор").object == "recuperator"
        assert parse_work("Полагане на въздуховоди").object == "duct"

    def test_drain_grate_stays_a_drain(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Монтаж на отводнителна решетка").object == "drain_grate"
        assert parse_work("Подова решетка за душ").object == "drain_grate"

    def test_electrical_families_label(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert parse_work("Монтаж на електрическ излаз").object == "outlet"
        assert parse_work("Полагане на шина за заземяване").object == "busbar"
        assert parse_work("Изтегляне на СВТ кабел 4х2.5").object == "cable"
        assert parse_work("Монтаж на ГРТ").object == "panel"
        assert parse_work("Монтаж на централа").object == "panel"
        assert parse_work("Пожароизвестителна централа").object == "fire_detector"
        assert parse_work("Монтаж на осветително тяло").object == "luminaire"
        assert parse_work("Монтаж на осв.тяло").object == "luminaire"

    def test_sanitary_objects_conflict_across_families(self) -> None:
        for a, b, want in (
            ("Монтаж на сифон", "Монтаж на мивка", "siphon:basin"),
            ("Монтаж на табло", "Монтаж на прекъсвач", "panel:switchgear"),
            ("Монтаж на вентилатор", "Монтаж на въздуховод", "fan:duct"),
            ("Полагане на преливен улей", "Монтаж на вентилационна решетка", "gutter:grille"),
            ("Монтаж на помпа", "Монтаж на вентилатор", "pump:fan"),
        ):
            sc = score_match(a, b)
            assert sc.confidence == 0.0, (a, b)
            assert any(f"work_object_conflict:{want}" in r for r in sc.reasons), (a, b, sc.reasons)

    def test_commissioning_operations_label(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        for t in ("Изпитания и наладка на помпи", "72-часова проба на инсталация",
                  "Настройка на вентили", "Прозвъняване на кабели",
                  "Вакуумиране на климатична инсталация", "Проверка на системата"):
            assert "test" in parse_work(t).operations, t

    def test_site_operations_label(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        assert "bore" in parse_work("Пробиване на отвори ф63").operations
        assert "grout" in parse_work("Фугиране на плочки").operations
        assert "level" in parse_work("Подравняване на терен").operations
        assert "prune" in parse_work("Резитба на храсти").operations
        assert "trace" in parse_work("Трасиране на тръбопровод").operations
        assert "clean" in parse_work("Дезинфекция на помещения").operations
        assert "connect" in parse_work("Подсъединяване на помпа").operations
        # Loading is its own priced op since the 2026-11-23 vocab round (BUGHUNT F6):
        # "Натоварване на транспорт с багер" and "Превоз ... км" are separate bill positions.
        assert "load" in parse_work("Натоварване на отпадъци").operations
        assert "haul" in parse_work("Извозване на отпадъци").operations
        assert "reinforce" in parse_work("Укрепване на склон").operations
        assert "install" in parse_work("Оформяне на стъпала").operations

    def test_misspelled_and_inflected_forms_fold(self) -> None:
        from app.modules.cost_match.bulgarian import parse_work
        from app.modules.cost_match.matcher import canonical_tokens
        assert "delivery" in canonical_tokens("Досавка на материали")
        assert parse_work("Полагане на улеи").object == "gutter"
        assert parse_work("Доставка на тройник ПП ф32").object == "tee"
        assert parse_work("Монтаж на заземител").object == "earthing"
        assert parse_work("Шпахловка на стени").object == "putty"
        assert parse_work("Доставка на куплунг ПП").object == "coupling"

    def test_count_words_carry_no_content(self) -> None:
        sc = score_match(
            "Доставка и монтаж на два спирателни крана",
            "Доставка и монтаж на спирателен кран",
        )
        assert sc.confidence > 0.5
        assert not any(r.startswith("unexplained:два") for r in sc.reasons)

    def test_spec_nouns_carry_no_content(self) -> None:
        sc = score_match(
            "Доставка и монтаж на помпа дебит 10 налягане 6",
            "Доставка и монтаж на помпа",
        )
        assert not any(r.startswith("unexplained:дебит") or r.startswith("unexplained:наляг")
                       for r in sc.reasons)


class TestAttributeConflicts:
    def test_lower_layer_is_not_upper_layer(self) -> None:
        assert "position_vertical" in spec_conflicts(
            "Доставка и полагане на долен слой от каучук",
            "Доставка и полагане на горен слой EPDM гранули",
        )

    def test_inner_thread_is_not_outer_thread(self) -> None:
        assert "thread_side" in spec_conflicts(
            "PVC-U холендер - лепене/вътр. резба Ø 50",
            "PVC-U холендер - лепене/външ. резба Ø 50",
        )

    def test_size_class_conflict(self) -> None:
        assert "size_class" in spec_conflicts(
            "Засаждане на едроразмерна широколистна растителност",
            "Засаждане на средноразмерна широколистна растителност",
        )

    def test_no_conflict_when_silent(self) -> None:
        assert spec_conflicts(
            "Доставка и монтаж на врати",
            "Доставка и монтаж на самозатварящи се врати",
        ) == []


class TestPoolHonesty:
    def test_diverged_pool_produces_no_blended_median(self) -> None:
        result = best_match(
            "Доставка и монтаж на дъсчена обшивка",
            [
                Candidate(ref="A", text="Доставка и монтаж на дъсчена обшивка с дебелина 2.5 см", unit="м2",
                          payload={"unit_rate": "24.8", "currency": "EUR"}),
                Candidate(ref="B", text="Доставка и монтаж на дъсчена обшивка. Дебелина 2х10 см", unit="м2",
                          payload={"unit_rate": "130.0", "currency": "EUR"}),
            ],
            query_unit="м2",
        )
        assert result.pool_size == 0  # missing thickness is not a price pool
        assert result.median_rate is None  # no blended 77.4 fiction
        assert result.candidate is not None

    def test_one_shared_noun_does_not_build_a_pool(self) -> None:
        result = best_match(
            "Доставка и монтаж на врати - летящи за рехабилитационна площадка",
            [
                Candidate(ref="SELF", text="Доставка и монтаж на самозатварящи се врати", unit="бр.",
                          payload={"unit_rate": "551", "currency": "EUR"}),
                Candidate(ref="TWIN", text="Доставка и монтаж на врати - летящи за рехабилитационна и фитнес площадка", unit="бр.",
                          payload={"unit_rate": "250", "currency": "EUR"}),
            ],
            query_unit="бр.",
        )
        # The 551 self-closing door shares only "врата" with the line and
        # must stay out of the price pool; the true twin defines it alone.
        assert "SELF" not in result.pool_refs
        if result.median_rate is not None:
            assert result.median_rate == Decimal("250")


class TestGenericStemFloor:
    def test_mass_noun_stems_carry_no_content(self) -> None:
        score = score_match(
            "Обучение на персонал",
            "Ремонт на система",
            query_unit="бр.",
            candidate_unit="бр.",
        )
        assert score.confidence < REVIEW_CONFIDENCE
