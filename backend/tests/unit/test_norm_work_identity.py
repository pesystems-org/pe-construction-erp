"""Work and object identity between a bill line and a norm / awarded analysis (2026-12-03).

``work_conflicts`` names why a candidate prices a different WORK or OBJECT than the line. Every
pair below was measured on the read-only Авто-нормирай replay (rel3000test + HOLDOUT_KCC_ALL,
600 lines, seed 20261203): the positives are picks the batch applied before the guard, the
negatives are right candidates an earlier draft of the guard flagged by mistake.
"""

from __future__ import annotations

import pytest

from app.modules.norm_expansion.gaudi_analysis import work_conflicts

# (line, candidate, expected reasons)
CONFLICTS = [
    # removal vs build - the law compare_work already applies in the corpus lane
    ("демонтаж на ел. табло", "Доставка и монтаж на DC ел. табло", ["operation:unmake:make"]),
    ("демонтаж на интериорни врати", "Интериорни врати 2/1m", ["operation:unmake:make"]),
    ("демонтаж первази", "ПЕРВАЗИ ДЪРВЕНИ", ["operation:unmake:make"]),
    ("демонтаж на фаянсови плочи", "ОБЛИЦОВАНЕ С ФАЯНСОВИ ПЛОЧИ 15/15 НА БЕТОНОВИ СТЕНИ С ОБЕМ ДО 3м3",
     ["operation:unmake:make"]),
    ("демонтаж на тръби от ppr до ф63",
     "Д-КА, ИНСТАЛИРАНЕ И ИЗПИТВАНЕ ТРЪБИ С ВИЧКИ ФИТИНГИ И АКСЕСОАРИ, С ИЗОЛАЦИЯ И УКРЕПВАНЕ",
     ["operation:unmake:make"]),
    ("разрушаване на тухлена зидария 120мм в тоалетни, вкл. изнасяне, натоварване и извозване",
     "ЗИДАРИЯ ТУХЛЕНА 120 ММ ОТ ТУХЛИ 25/25/12 СМ - НА ВАРОВ РАЗТВОР", ["operation:unmake:make"]),
    ("вароциментова мазилка", "ОЧУКВАНЕ НА ВАРОЦИМЕНТОВА МАЗИЛКА", ["operation:make:unmake"]),
    # the line's object only as the на/за complement of another noun in the candidate
    ("Спирателен кран (СК) 1'' с изпразнител", "НАПРАВА И УКРЕПВАНЕ ГЪРНЕ НА СПИРАТЕЛЕН КРАН",
     ["object:valve:complement_in_candidate"]),
    ("демонтаж на мивка", "ДЕМОНТАЖ НА БАТЕРИЯ НА МИВКА", ["object:sink:complement_in_candidate"]),
    ("Интериорна врата 92/242 на зид 12cm, тип летяща", "ПРИТЯГАНЕ НА ПРУЖИНА НА ЛЕТЯЩА ВРАТА",
     ["object:door:complement_in_candidate"]),
    ("Интериорна врата 102/212 на зид 25cm", "НАПРАВА НА ЩУРЦОВЕ ЗА ВРАТИ НА ЗИД 25 СМ",
     ["object:door:complement_in_candidate"]),
    ("Доставка и монтаж на роторен разпръсквач, рег. сектор (40~360º)",
     "Дюза за разпръсквач с регулируем сектор 0-360º", ["object:irrigation:complement_in_candidate"]),
    # ... and the mirror: the candidate's object is only a complement in the line
    ("ДОСТАВКА И МОНТАЖ НА ТОПЛОИЗОЛАЦИЯ НА ТРЪБИ  ф 63", "Доставка и монтаж на тръби ПЕВП RC DN 63 PN10",
     ["object:pipe:complement_in_line"]),
    # a line naming no work and no object: a synonym-only match is not identity
    ("ЗОНА 5", "Подравняване на терен", ["label_line_no_shared_word"]),
]

CLEAN = [
    # the same work, worded differently
    ("демонтаж на ел. табло", "Демонтаж на табло РТ"),
    ("демонтаж на мивка", "ДЕМОНТАЖ НА КЕРАМИЧНА МИВКА"),
    ("Спирателен кран (СК) 1'' с изпразнител", "ДОСТАВКА И МОНТАЖ НА СПИРАТЕЛЕН КРАН DN25 PN6-120'C"),
    ("вароциментова мазилка", "ВЪНШНА ГЛАДКА ВАРОЦИМЕНТОВА МАЗИЛКА ПО СТЕНИ"),
    ("Интериорна врата 92/242 на зид 12cm, тип летяща", "Доставка и монтаж интериорна врата"),
    # identical text: the object is a complement on both sides
    ("ПОЧИСТВАНЕ ЗОНИТЕ НА ВТОК И ОТТОК ОТ ДЪРВЕТА, ХРАСТИ, ПЪНОВЕ",
     "ПОЧИСТВАНЕ ЗОНИТЕ НА ВТОК И ОТТОК ОТ ДЪРВЕТА, ХРАСТИ, ПЪНОВЕ"),
    # a misspelt operation word names the other side's operation ('демонаж' / 'демонтаж')
    ("демонаж сифон", "Демонтаж подов сифон"),
    # a comma ends the complement phrase: 'душ' here is an enumerated head, not a complement
    ("демонтаж на душ-батерия", "ДЕМОНТАЖ НА БАТЕРИЯ ЗА СТЕННА ВАНА, ДУШ И БАТЕРИЯ ЗА САМОВАР"),
    # 'с почва' is a prepositional phrase of the verb, not the head noun
    ("Засипване на изкоп с з.м. и трамбоване на пластове", "ЗАСИПВАНЕ С ПОЧВА НА ТЕСНИ ИЗКОПИ"),
    # a later mention of the object does not change what the text first says about it
    ("Доставка и полагане на Несортиран трошен камък за основа на тротоари - 20см (под тротоарни плочи)",
     "Доставка и полагане на несортиран трошен камък за тротоари"),
    # an abbreviation dot is not a clause break ('бет. елементи на тревна фуга')
    ("Доставка и полагане на бетонови павета на тревна фуга 20/20/6см",
     "Доставка и полагане на бет. Елементи на тревна фуга 60/40/10"),
    # 'на място' (in situ) and manner adverbs lead the operation, never head the noun phrase
    ("Материали за пилот Ø600: - бетон клас С30/37",
     "ДОСТАВКА И ИЗЛИВАНЕ НА МЯСТО НА БЕТОН ЗА ПОДПОРНИ СТЕНИ"),
    ("демонтаж на мивка", "ДЕМОНТАЖ РЪЧНО НА МИВКА"),
    # replacement work names both directions: no verdict
    ("демонтаж и монтаж на врата", "Демонтаж на врата"),
    # an operation the vocabulary cannot read is no verdict, not a build
    ("Изкъртване на стари плочки", "Къртене на облицовка от плочки"),
]


@pytest.mark.parametrize(("line", "cand", "expected"), CONFLICTS)
def test_a_different_work_or_object_is_named(line: str, cand: str, expected: list[str]) -> None:
    assert work_conflicts(line, cand) == expected


@pytest.mark.parametrize(("line", "cand"), CLEAN)
def test_the_same_work_is_not_flagged(line: str, cand: str) -> None:
    assert work_conflicts(line, cand) == []


def test_a_verbless_line_under_a_demolition_section_is_a_removal() -> None:
    """By the bill convention a verbless line is a build - unless its section says removal."""
    assert work_conflicts("Фаянс по стени", "Демонтаж на фаянсова облицовка") == ["operation:make:unmake"]
    assert work_conflicts("Фаянс по стени", "Демонтаж на фаянсова облицовка",
                          context="I. Демонтажни работи") == []
    assert work_conflicts("Фаянс по стени", "Облицовка с фаянс по стени",
                          context="I. Демонтажни работи") == ["operation:unmake:make"]
