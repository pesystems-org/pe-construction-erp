"""Verification harness for all #1-#7CANON and Layer 1-5 matcher & DB fixes."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.match_service.boosts.unit import _LOCALE_UNIT_ALIASES
from app.core.match_service.ranker_qdrant import _COUNTRY_DEFAULT_CURRENCY
from app.modules.cost_match.bulgarian import compare_work, is_structural, parse_work
from app.modules.cost_match.domains import domain_of, domains_conflict
from app.modules.cost_match.matcher import (
    HIGH_CONFIDENCE,
    Candidate,
    _fold_unit_key,
    best_match,
    normalize_text,
    score_match,
    unit_rate_factor,
)
from app.modules.cost_match.retrieval_bg import retrieval_plan
from app.modules.cost_match.service import _build_price_suggestion_from_result
from app.modules.costs.matcher import _negation_conflict, compute_canon_price
from app.modules.norm_expansion.precedents import _find_bill_columns


def test_trimmed_canon_price_formula():
    """#2 / #2a: odd count selects exact middle item; even count selects one of the two middle items."""
    assert compute_canon_price([67.94, 81.49, 119.51]) == pytest.approx(81.49, abs=1e-3)
    rates_8 = [25.21, 25.47, 25.57, 33.23, 41.67, 148.61, 194.29, 777.16]
    # Drops 25.21 and 777.16 -> middle two of remaining 6 are 33.23 and 41.67
    assert compute_canon_price(rates_8) in (33.23, 41.67)


def test_exact_match_priority_never_mixes_variants():
    """#1 & Image 1/2 (ТУРНИКЕТИ DORMA): exact /единични/ never averages with /двойни/."""
    q = "Доставка и монтаж на ТУРНИКЕТИ DORMA модел Argus 40 или еквивалент за контрол на достъпа за СТЪЛБИЩА КЪМ ТЕРАСА ВХОД /единични/"
    c_single = Candidate(
        ref="1",
        text=q,
        unit="бр",
        payload={"code": "T1", "unit_rate": "12431.25", "currency": "EUR", "source": "won_or_filed_tender"},
    )
    c_double = Candidate(
        ref="2",
        text=q.replace("/единични/", "/двойни/"),
        unit="бр",
        payload={"code": "T2", "unit_rate": "24862.50", "currency": "EUR", "source": "won_or_filed_tender"},
    )
    res = best_match(q, [c_single, c_double], query_unit="бр", locale="bg", top_n=10)
    assert res.is_confident
    assert float(res.median_rate or res.candidate.payload["unit_rate"]) == pytest.approx(12431.25, abs=0.01)


def test_layer1_preposition_pod_and_subbase_object():
    """Layer 1/2: 'под' ('under') is not location='floor'; gravel layer under pool bottom is 'subbase'."""
    w1 = parse_work("Топлоизолация от XPS с d = 5см под армирана замазка")
    assert "floor" not in w1.locations
    assert w1.object == "insulation"

    w2 = parse_work("Дренажен слой от чакъл 10-15см - под дъно басейн и компенсаторно")
    assert "floor" not in w2.locations
    assert w2.object == "subbase"


def test_layer1_room_locations_do_not_conflict_with_surfaces():
    """Layer 1/2: wet_zone/technical/kitchen room qualifiers do not conflict with wall/ceiling/interior."""
    conflicts, _ = compare_work(
        "Щендерна стена от панели Aquapanel - около парна баня и технич.помещ.",
        "Направа на щендерна преградна стена по стени",
    )
    assert "work_location_conflict" not in conflicts


def test_layer1_all_caps_leaf_positions_not_structural():
    """Layer 1/2: ALL-CAPS leaf work positions are not misclassified as section headers."""
    for line in (
        "СПЛАЙСВАНЕ НА ОПТИЧНИ ВЛАКНА",
        "ПЯСЪЧНА ПОДЛОЖКА ПОД ТРЪБИ",
        "ДОСТАВКА И МОНАТАЖ НА ПОЖАРНИ КАСЕТИ",
        "ЗАТРЕВЯВАНЕ",
        "ВИДЕОНАБЛЮДЕНИЕ НА КАНАЛИЗАЦИЯ",
        "МЕТАЛНА КОНСТРУКЦИЯ ДЕКИНГ",
    ):
        assert is_structural(line) is False, f"{line} was falsely marked structural"


def test_layer2_gasketed_damper_and_pvc_pipe_parsing():
    """Layer 2: 'уплътнени' on damper is not soil compaction; 'Полагане РVС ф15' is pipe."""
    w_damper = parse_work("Клапи регулиращи уплътнени ф160")
    assert w_damper.object == "damper"
    assert "compact" not in w_damper.operations

    w_pipe = parse_work("Полагане РVС ф15 скрито")
    assert w_pipe.object == "pipe"


def test_layer2_multi_object_compound_line_tolerance():
    """Layer 2: compound demolition line listing fence + wall + roof_structure matches roof_structure."""
    q = "Разрушаване на сгради и огради с верижен багер - тухлени стени, дървени покривни констр. и др."
    c = "Демонтаж на дървена покривна конструкция"
    conflicts, _ = compare_work(q, c)
    assert not any(x.startswith("work_object_conflict") for x in conflicts)


def test_layer3_verbless_kcc_line_rejects_demolition():
    """Layer 3: verb-less noun-phrase KCC line never recalls demolition-only candidates."""
    plan = retrieval_plan("Вътрешна мазилка по таван на парна баня")
    assert plan.compatible(["demolish"], []) is False
    assert plan.compatible(["install"], []) is True


def test_layer4_brand_refinement_and_units_and_batch_guard():
    """Layer 4: Poroterm/Aquapanel score >= HIGH_CONFIDENCE; м.д. & излаз convert; batch 321бр rejected."""
    sc_poroterm = score_match(
        "Тухлена зидария от тухли Poroterm с d = 25см",
        "Доставка изграждане тухлена зидария дебелина 25см, керамични решетъчни тухли",
        query_unit="м3",
        candidate_unit="м³",
    )
    assert sc_poroterm.confidence >= HIGH_CONFIDENCE

    assert unit_rate_factor("м", "м.д.") == Decimal(1)
    assert unit_rate_factor("излаз", "бр") == Decimal(1)
    assert _LOCALE_UNIT_ALIASES.get("бр.") == "pcs"
    assert _LOCALE_UNIT_ALIASES.get("м.д.") == "m"
    assert _COUNTRY_DEFAULT_CURRENCY.get("BG") == "EUR"

    sc_batch = score_match(
        "Засаждане на храсти, треви и цветя",
        "Труд засаждане-за 321бр дръвчета,храсти,цветя",
        query_unit="бр",
        candidate_unit="бр.",
    )
    assert sc_batch.confidence == 0.0
    assert "batch_quantity_conflict" in sc_batch.reasons
    assert _negation_conflict(
        "Засаждане на храсти, треви и цветя",
        "Труд засаждане-за 321бр дръвчета,храсти,цветя",
    )
    assert _negation_conflict(
        "Доставка и монтаж на PVC дограма",
        "Доставка и монтаж на Al дограма",
    )


def test_material_family_conflict_vetoes_granite_vs_concrete_pavers():
    """Granite pavers must never vote in a concrete-paver median (Yambol КСС #10)."""
    q = "Направа настилка от бетонни павета / унипаваж / с дебелина 8см - сиви"
    assert _negation_conflict(
        q,
        "Доставка и полагане на настилка от сиви, гранитни павета 100/100/50 мм, включително легло от трошен пясък",
    )
    assert _negation_conflict(
        q,
        "Полагане на настилка от съществуващи св.сиви гранитни павета 50/50/50 мм",
    )
    assert not _negation_conflict(
        q,
        "Доставка и полагане на бетонови павета с дебелина 8 см, сиви за тротоар",
    )
    # Material bound to a different object ('върху бетонова основа' binds
    # бетон to 'основ', not to 'павета') must not false-fire.
    assert not _negation_conflict(
        q,
        "Доставка и полагане на павета върху бетонова основа, вкл. всички свързани",
    )


def test_color_conflict_vetoes_colored_vs_gray_but_not_same_color():
    q = "Направа настилка от бетонни павета, сиви"
    assert _negation_conflict(
        q,
        "Доставка на материали и направа на настилка от бетонови паважни блокчета-цветни",
    )
    assert not _negation_conflict(
        q,
        "Доставка и полагане на настилка от бетонови павета сиви 20/10/6 см",
    )
    # Silence is not a conflict: uncoloured candidate still votes.
    assert not _negation_conflict(
        q,
        "Доставка и полагане на настилка от бетонови павета 20/10/6 см",
    )


def test_reused_stock_conflicts_with_new_supply_but_not_demolition():
    assert _negation_conflict(
        "Направа на настилка от бетонни павета",
        "Направа на настилка от бетонови /налични/ павета",
    )
    assert _negation_conflict(
        "Направа на настилка от бетонни павета",
        "Полагане на настилка от съществуващи червени каменни павета",
    )
    # Both sides declaring 'съществуваща' (demolition lines) stay silent.
    assert not _negation_conflict(
        "Разваляне на съществуваща тротоарна настилка, вкл. изкопаване",
        "Разваляне на съществуваща тротоарна настилка и превоз на депо",
    )


def test_layer4_domains_do_not_false_veto_stairs_grilles_or_testing():
    """Layer 4 (domains.py): stairs, grilles, profiles, and testing clauses do not false-veto."""
    d_stairs = domain_of("По бордове и стълби - Стъклокерамика ANTISLIP 25x25mm")
    assert not domains_conflict(d_stairs, "finishes")

    d_grille = domain_of("Решетки за преливен улей модел KNIT-35")
    assert not domains_conflict(d_grille, "plumbing")

    d_pipe_test = domain_of("Доставка и полагане на ПЕВП тръби ф90 вкл. изпитване")
    assert d_pipe_test == "plumbing"


def test_layer5_precedents_column_finder_never_maps_total_to_rate():
    """Layer 5 (precedents.py): Total headers never overwrite unit rate column."""
    rows = [
        ["№", "Наименование на СМР", "Мярка", "Количество", "Единична цена", "Цена в евро без ДДС"],
        ["1", "Бетон С20/25", "м3", "738", "120.00", "88560.00"],
    ]
    cols = _find_bill_columns(rows)
    assert cols is not None
    assert cols["rate"] == 4
    assert cols["total"] == 5


def test_layer5_price_suggestion_filters_unrelated_and_dedupes():
    """Layer 5 (#1c / #2d): _build_price_suggestion_from_result keeps distinct prices, drops literal dupes & unrelated."""
    fake_res = SimpleNamespace(
        source_description="Доставка и монтаж на PVC дограма",
        suggested_rate=Decimal("180.00"),
        suggested_cost_item_id="id1",
        suggested_code="C1",
        suggested_description="Доставка и монтаж на PVC дограма",
        suggested_unit="м2",
        suggested_currency="EUR",
        confidence=Decimal("0.98"),
        reason_codes=["exact_match", "unit_match"],
        alternatives=[
            {
                "cost_item_id": "id1",
                "code": "C1",
                "description": "Доставка и монтаж на PVC дограма",
                "unit": "м2",
                "rate": "160.00",
                "currency": "EUR",
                "confidence": "0.98",
                "reason_codes": ["exact_match", "unit_match"],
                "in_pool": True,
            },
            {
                "cost_item_id": "id2",
                "code": "C2",
                "description": "Доставка и монтаж на PVC дограма",
                "unit": "м2",
                "rate": "160.00",
                "currency": "EUR",
                "confidence": "0.98",
                "reason_codes": ["exact_match", "unit_match"],
                "in_pool": True,
            },
            {
                "cost_item_id": "id3",
                "code": "C3",
                "description": "Доставка и монтаж на PVC дограма",
                "unit": "м2",
                "rate": "200.00",
                "currency": "EUR",
                "confidence": "0.98",
                "reason_codes": ["exact_match", "unit_match"],
                "in_pool": True,
            },
            {
                "cost_item_id": "id4",
                "code": "C4",
                "description": "Доставка и монтаж на Al дограма",
                "unit": "м2",
                "rate": "436.41",
                "currency": "EUR",
                "confidence": "0.85",
                "reason_codes": ["unit_match"],
                "in_pool": False,
            },
        ],
    )
    ps = _build_price_suggestion_from_result(fake_res, position_unit="м2", project_currency="EUR")
    corpus = ps["corpus"]
    # Duplicate 160.00 collapsed to 1; distinct-rate 160.00 and 200.00 survive; conflicting Al дограма excluded
    assert [float(c["rate"]) for c in corpus] == [160.0, 200.0]
    assert ps["median"]["median"] in (160.0, 200.0)


def test_canon_pool_keeps_distinct_same_work_items_without_copy_paste_clones():
    """#2 & #3: distinct-rate twins both vote; non-twin phrasings stay in drawer with canonized=False."""
    fake_res = SimpleNamespace(
        source_description="Кофраж за фундаменти",
        suggested_rate=Decimal("26.00"),
        suggested_cost_item_id="id1",
        suggested_code="C1",
        suggested_description="Кофраж за фундаменти",
        suggested_unit="м2",
        suggested_currency="EUR",
        confidence=Decimal("1.0"),
        reason_codes=["exact_match", "unit_match"],
        alternatives=[
            {
                "cost_item_id": "id1",
                "code": "C1",
                "description": "Кофраж за фундаменти",
                "unit": "м2",
                "rate": "30.00",
                "currency": "EUR",
                "confidence": "1.0",
                "reason_codes": ["exact_match", "unit_match"],
                "in_pool": True,
            },
            {
                "cost_item_id": "id2",
                "code": "C2",
                "description": "Кофраж за фундаменти",
                "unit": "м2",
                "rate": "20.00",
                "currency": "EUR",
                "confidence": "1.0",
                "reason_codes": ["exact_match", "unit_match"],
                "in_pool": True,
            },
            {
                "cost_item_id": "id3",
                "code": "C3",
                "description": "Кофраж за основи",
                "unit": "м2",
                "rate": "25.00",
                "currency": "EUR",
                "confidence": "0.99",
                "reason_codes": ["unit_match"],
                "in_pool": True,
            },
            {
                "cost_item_id": "id4",
                "code": "C4",
                "description": "Кофраж на основи",
                "unit": "м2",
                "rate": "28.00",
                "currency": "EUR",
                "confidence": "0.99",
                "reason_codes": ["unit_match"],
                "in_pool": True,
            },
        ],
    )
    ps = _build_price_suggestion_from_result(fake_res, position_unit="м2", project_currency="EUR")
    corpus = ps["corpus"]
    assert [c["description"] for c in corpus] == [
        "Кофраж за фундаменти",
        "Кофраж за фундаменти",
        "Кофраж за основи",
        "Кофраж на основи",
    ]
    assert [c["canonized"] for c in corpus] == [True, True, False, False]
    assert ps["median"]["n_canonized"] == 2
    assert ps["median"]["median"] in (20.0, 30.0)


def test_vlakche_never_matches_optichni_vlakna_and_odf_matches():
    """#2d (#CANON): 'Влакче' (toy train) never stem-matches 'влакна' (optical fibers), and 'ОДФ' matches 'ODF'."""
    from app.modules.costs.matcher import _stem_close

    assert _stem_close("влакн", "влакч") is False
    sc = score_match(
        "Монтаж на ОДФ за 4 оптични влакна",
        "Доставка и монтаж оптичен разпределителен ODF панел 4 порта, 1U, комплект със сплайс касета 4 влакна",
        query_unit="бр",
        candidate_unit="бр.",
    )
    assert sc.confidence >= HIGH_CONFIDENCE
    sc_train = score_match(
        "Монтаж на ОДФ за 4 оптични влакна",
        "Влакче",
        query_unit="бр",
        candidate_unit="бр",
    )
    assert sc_train.confidence == 0.0


def test_semantic_gate_classes_non_verbatim():
    """#PURPOSE canon: non-verbatim semantic gate classes (placement-first, statutory tail, telegraphic noun+spec, support-verb excavation)."""
    # 1. Placement-first road shoulder / layer phrasing <-> aggregate subbase supply & lay
    q_banket = "Стабилизирани банкети с горен пласт от трошен камък с подбран зърнометричен състав"
    for cand_text in (
        "Доставка и полагане на трошен камък с подбрана зърнометрия",
        "Доставка и полагане на трошен камък",
    ):
        sc = score_match(q_banket, cand_text, query_unit="м3", candidate_unit="м3")
        assert sc.confidence >= HIGH_CONFIDENCE, (cand_text, sc)

    # 2. Statutory haul/depot/TS tail + demolition verb/method equivalence
    q_asph = (
        "РАЗРУШАВАНЕ НА СЪЩЕСТВУВАЩА АСФАЛТОВА НАСТИЛКА, ВКЛЮЧИТЕЛНО ИЗКОПАВАНЕ, "
        "НАТОВАРВАНЕ, ТРАНСПОРТИРАНЕ, РАЗТОВАРВАНЕ И СКЛАДИРАНЕ НА МАТЕРИАЛИТЕ НА "
        "РЕГЛАМЕНТИРАНО ДЕПО ЗА СТРОИТЕЛНИ ОТПАДЪЦИ, СЪГЛАСНО ИЗИСКВАНИЯТА НА ТС"
    )
    for cand_text in (
        "Разваляне на съществуваща асфалтова настилка механизирано чрез студено фрезоване, вкл. натоварване на транспорт",
        "демонтаж асфалтова настилка",
        "премахване съществуваща асфалтова настилка",
        "разрушаване пътна настилка",
        "разчукване на асфалтови пътни платна",
    ):
        sc = score_match(q_asph, cand_text, query_unit="м3", candidate_unit="м3")
        assert sc.confidence >= HIGH_CONFIDENCE, (cand_text, sc)

    # 3. Telegraphic noun+spec 3-part dimension <-> supply+install with 15/25/50
    q_curb = "Бетонови бордюри 15/25/50 см"
    c_curb_ok = "Доставка и полагане на бетонови бордюри 15/25/50,включително всички свързани с това разходи."
    c_curb_wrong_dim = 'Доставка полагане бетонови бордюри тип "Пътна ивица"-50х20х10 см., включително всички разходи'
    assert score_match(q_curb, c_curb_ok, query_unit="м", candidate_unit="м").confidence >= HIGH_CONFIDENCE
    assert score_match(q_curb, c_curb_wrong_dim, query_unit="м", candidate_unit="м").confidence == 0.0

    # 4. Support-noun "направа на изкоп" <-> bare "изкоп"
    sc_exc = score_match(
        "Изкоп за шахта",
        "НАПРАВА НА ИЗКОП ЗА ШАХТА, вкл. всички съпътстващи разходи",
        query_unit="м3",
        candidate_unit="м3",
    )
    assert sc_exc.confidence >= HIGH_CONFIDENCE


