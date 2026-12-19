"""The norm / analysis lane proves the OBJECT the way the corpus price gate does (operator, 2026-12-03:
"Да, затегни го").

Measured after the vocabulary rounds went live: the same-object boost of ``norm_candidates`` compared the
object FAMILY only, so every line that gained a family agreed with every norm of that family - "демонтаж на
клякало" took "ДЕМОНТАЖ НА БАТЕРИЯ БИДЕ", a three-phase socket took the schuko norm, a 15U rack a battery
frame. ``work_conflicts`` now also names a candidate that is ANOTHER KIND of the line's object family
(``gate.object_proof`` - one function for both lanes). Every pair below is a line of a replayed bill and a
norm or awarded analysis the lane picked or should keep picking."""

from __future__ import annotations

import pytest

from app.modules.cost_match.gate import gate
from app.modules.cost_match.sign import sign
from app.modules.norm_expansion.gaudi_analysis import work_conflicts


def _object_reasons(line: str, cand: str) -> list[str]:
    return [w for w in work_conflicts(line, cand) if w.startswith("object:")]


@pytest.mark.parametrize("line, cand", [
    ("демонтаж на клякало", "ДЕМОНТАЖ НА БАТЕРИЯ БИДЕ"),
    ("демонтаж на клякало", "ДЕМОНТИРАНЕ НА ВСИЧКИ ВИДОВЕ СТЕННИ ПИСОАРИА"),
    ("доставка и монтаж на контакт трифазен евростандарт 16а", "ДОСТАВКА И МОНТАЖ НА КОНТАКТИ 230V/16A ШУКО"),
    ("Доставка и монтаж  на RACK – 15U",
     "ДОСТАВКА И МОНТАЖ НА FRAME(RACK): ЗА ДО 12 БАТЕРИИ + 1 BMS ЗА Т. 14.03"),
    ("Доставка и монтаж на ПЕВП ел.зав.муфа 32 PN10", "ДОСТАВКА И МОНТАЖ НА СВОБОДЕН ФЛАНЕЦ DN65 PN10"),
    ("Доставка и монтаж на Тапа PE ф40", "ДОСТАВКА И МОНТАЖ НА МУФА PE Ф40"),
    ("Доставка и монтаж на ПЕВП Предфланшова връзка ПФВ 63 PN10", "ДОСТАВКА И МОНТАЖ ДЕМОНТАЖНА ВРЪЗКА DN50 PN10"),
    ("ИЗВОЗВАНЕ НА ЗЕМНИ МАСИ",
     "ИЗКОПАВАНЕ И ПРЕМЕСТВАНЕ НА ЗЕМНИ МАСИ С БУЛДОЗЕР - нормални условия, на разстояние до 40 м"),
    ("Градински кран за поливане DN25", "ДОСТАВКА И МОНТАЖ НА СПИРАТЕЛЕН КРАН DN25 PN6-120'C"),
    ("доставка и монтаж на екстериорни врати 90/270см от al (цвят и дизайн по избор на възложителя)",
     "ИЗРАБОТВАНЕ, ДОСТАВКА И МОНТАЖ НА МЕТАЛНA ВРАТИЧКА ЗА РЕВИЗИЯ НА ИНСТАЛАЦИОННА НИША: - ДВУКРИЛА"),
])
def test_another_kind_of_the_same_family_is_a_work_conflict(line: str, cand: str) -> None:
    reasons = _object_reasons(line, cand)
    assert reasons, (line, cand)
    assert any(":other_kind:" in w for w in reasons), reasons


@pytest.mark.parametrize("line, cand", [
    # the same kind, said the norm book's way
    ("доставка и монтаж на контакт трифазен евростандарт 16а", "МОНТИР. И СВЪРЗВАНЕ НА ТРИФАЗЕН КОНТАКТ."),
    ("Доставка и монтаж на монофазен контакт с две гнезда", "ДОСТАВКА И МОНТАЖ НА КОНТАКТИ 230V/16A ШУКО"),
    ('тротоарен ск 11/2" (комплект)', 'ТРОТОАРНИ КРАНОВЕ КОМПЛЕКТ С ОХРАНИТЕЛНА ГАРНИТУРА 1 1/2"'),
    ("доставка и монтаж на топлоизолация от пореста гума ф25х9",
     "ИЗПЪЛНЕНИЕ НА ТОПЛОИЗОЛАЦИЯ   ПО   ПОЛИПРОПИЛЕНОВИ  ТРЪБИ Ф25"),
    ("Градински вентил 20 mm", "Градински кран за поливане DN25"),
    ("Доставка и монтаж на Тапа PE ф40", "ДОСТАВКА И МОНТАЖ НА ТАПА PE Ф40"),
    # a thing FOR the object on both sides: the kinds describe the pipe, not the hose
    ("Доставка и монтаж на шлаух за тръба Ф23",
     "ДОСТАВКА И МОНТАЖ НА ГОФРИРАН ШЛАУХ O23 ЗА КОЖУХ ЗА ПОЛИЕТИЛЕНОВИ ТРЪБИ"),
    # the candidate names no kind: it is not contradicted (it only loses the same-object boost)
    ("Направа заземление с един кол", "НАПРАВА ЗАЗЕМЛЕНИЕ на ТЕЛЕФОНЕН КАБЕЛ"),
    # the line names no kind: nothing to contradict
    ("Монтаж на осветително тяло", "МОНТАЖ НА УЛИЧНО ОСВЕТИТЕЛНО ТЯЛО НА СТЪЛБ"),
])
def test_the_same_kind_or_no_named_kind_is_not_a_conflict(line: str, cand: str) -> None:
    assert not [w for w in work_conflicts(line, cand) if ":other_kind:" in w], (line, cand)


def test_the_candidate_silent_on_the_kind_is_told_apart_from_the_contradicting_one() -> None:
    from app.modules.norm_expansion.gaudi_analysis import _object_kind_verdict

    assert _object_kind_verdict("Направа заземление с един кол", "НАПРАВА ЗАЗЕМЛЕНИЕ на ТЕЛЕФОНЕН КАБЕЛ")[0] == "unproven"
    assert _object_kind_verdict("демонтаж на клякало", "ДЕМОНТАЖ НА БАТЕРИЯ БИДЕ")[0] == "other_kind"
    assert _object_kind_verdict("демонтаж на клякало", "ДЕМОНТАЖ НА КЛЕКАЛО")[0] == ""
    # another family is not judged here - the other laws of work_conflicts read it
    assert _object_kind_verdict("демонтаж на клякало", "ДЕМОНТАЖ НА МИВКА")[0] == ""


@pytest.mark.parametrize("text, family, kinds", [
    ("доставка и монтаж на контакт трифазен евростандарт 16а", "socket", {"three_phase"}),
    ("ДОСТАВКА И МОНТАЖ НА КОНТАКТИ 230V/16A ШУКО", "socket", {"single_phase"}),
    ("Доставка и монтаж на контакт 16А", "socket", set()),
    ("Доставка и монтаж  на RACK – 15U", "it_rack", {"cabinet"}),
    ("ДОСТАВКА И МОНТАЖ НА FRAME(RACK): ЗА ДО 12 БАТЕРИИ + 1 BMS", "it_rack", {"battery"}),
    ('тротоарен ск 11/2" (комплект)', "valve", {"curb_stop", "shutoff"}),
    ("Градински вентил 20 mm", "valve", {"tap"}),
    ("доставка и монтаж на топлоизолация от пореста гума ф25х9", "insulation", {"pipe_insulation"}),
    ("Топлоизолация EPS 10 см по фасади с дюбели ф10х160", "insulation", {"general"}),
])
def test_kinds_taught_from_the_norm_picks(text: str, family: str, kinds: set[str]) -> None:
    sig = sign(text, None)
    assert sig.object_family == family
    assert set(sig.object_kinds) == kinds


def test_a_plant_species_is_its_latin_name_the_bulgarian_words_compare_as_everywhere() -> None:
    line = "изкореняване храсти и млада гора при деб. на дървета до 10см"
    row = "РЪЧНО ИЗКОРЕНЯВАНЕ НА ХРАСТИ И ГОРА ПРИ ДЕБЕЛИНА <10 СМ"
    veto = gate(sign(line, "м2"), sign(row, "м2")).veto or ""
    assert not veto.startswith("name_"), veto
    # the species itself stays strict
    veto = gate(sign("Доставка и засаждане на Spiraea billardii", "бр"),
                sign("Доставка и засаждане на Spiraea x Vanhouttey", "бр")).veto or ""
    assert veto.startswith("name_mismatch"), veto
