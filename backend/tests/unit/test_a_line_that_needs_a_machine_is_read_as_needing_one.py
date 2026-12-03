"""What work needs a machine - read from the line's own words (2026-12-03).

A street-lighting bill (КСС1) came back with 67 of 73 price analyses carrying
no Механизация: nothing in the analysis choice asked whether the work needs
one. ``machinery_demand`` is that question; these are its answers on the
bill's own lines and on building-register lines that must NOT be read as
machine work (a staircase is not a pole, a shut-off valve is not a crane).
"""

from __future__ import annotations

import pytest

from app.modules.norm_expansion.machinery import (
    machine_class,
    machine_rows_for,
    machinery_demand,
    precedent_has_machinery,
    unit_family,
)


@pytest.mark.parametrize(
    ("line", "needs"),
    [
        ("Демонтаж на осветително тяло от стълб с височина до 9 м.", {"lift"}),
        ("Демонтаж на рогатка/конзола от стълб с височина над 9 м.", {"lift"}),
        ("Доставка и монтаж на единична рогатка", {"lift"}),
        ("Демонтаж на стълб  с височина до 9 м.", {"crane", "truck"}),
        ("Извозване на стоманобетонов стълб", {"crane", "truck"}),
        ("Доставка и монтаж на стоманотръбен стълб до H=7,5 м., вкл. фундамент", {"crane"}),
        ("Демонтаж/разбиване и извозване на фундамент на  стълб", {"excavator", "truck"}),
        ("Демонтаж на въздушна кабелна линия", {"lift"}),
        ("Изграждане на въздушна кабелна линия с УИП 2х16мм2, вкл. материали", {"lift"}),
        ("Рязане и разкъртване на бетонова настилка", {"excavator"}),
        ("Изрязване, разкъртване и възстановяване на асфалтова настилка", {"excavator"}),
        ("Направа на изкоп за кабелна линия, механизирано", {"excavator"}),
        ("Натоварване и извозване на изкопана пръст и отпадъци вкл. такса депониране", {"truck"}),
        ("Доставка и монтаж на уличен LED осветител 10-29W", {"lift"}),
        ("Почистване, минизиране и боядисване на съществуващ стълб до 6 м.", {"lift"}),
        ("Почистване, минизиране и боядисване на съществуваща конзола", {"lift"}),
        ("Монтаж на светещ елемент (украса) на стълб – височина на елемента 2,5 м", {"lift"}),
        ("Монтаж  на кабел с лампички, стринг по фасада на сграда", {"lift"}),
        ("Монтаж  на светеща завеса с дължина до 5 м", {"lift"}),
        ("Мероприятия, изпълнявани по фасадите на сградите с автовишка до 15м", {"lift"}),
    ],
)
def test_the_bills_machine_work_is_read_as_machine_work(line, needs):
    assert machinery_demand(line) == frozenset(needs)


@pytest.mark.parametrize(
    "line",
    [
        "Направа на изкоп за кабелна линия, ръчно",
        "Направа суха разделка на кабел НН",
        "Демонтаж на табло/касетка за УО",
        "Монтаж на вкопан прожектор/линейно осветително тяло",
        "Боядисване на парапет на стълбище",
        "Монтаж на осветително тяло на стълбище",
        "Доставка и монтаж на стоманена стълба с двустранен метален парапет",
        "Разкъртване на бетонова замазка",
        "Разкъртване на подова настилка от теракот",
        "Направа и разваляне на кофраж за бетон",
        "Монтаж на конзола за климатик",
        "Спирателни кранове ф 1/2\"",
        "Демонтаж на луминисцентни осветителни тела",
        "",
        None,
    ],
)
def test_work_that_needs_no_machine_demands_none(line):
    assert machinery_demand(line) == frozenset()


def test_a_recipes_machines_are_sorted_by_name():
    assert machine_class("автовишка до 15м") == "lift"
    assert machine_class("АВТОКРАН") == "crane"
    assert machine_class("Товарен автомобил бордови с кран") == "crane"
    assert machine_class("Колесен багер с тегло до 19 тона и хидрочук") == "excavator"
    assert machine_class("КАМИОН САМОСВАЛ") == "truck"
    assert machine_class("Акумулаторен гайковерт / монтажен инструмент") is None
    assert precedent_has_machinery([{"cls": "machinery", "name": "x"}]) is True
    assert precedent_has_machinery([{"cls": "labor", "name": "x"}]) is False
    assert precedent_has_machinery(None) is False


def test_in_house_machine_rows_come_from_the_observed_basis_or_not_at_all():
    basis = {
        "rate": {"crane": (240.0, 2462), "truck": (225.0, 8626), "lift": (250.0, 524)},
        "qty": {("crane", "бр"): (0.08, 864), ("lift", "м"): (0.00125, 23)},
    }
    rows, unobserved = machine_rows_for(frozenset({"crane", "truck"}), "бр.", basis)
    assert rows == [("Автокран", "мсм", 0.08, 240.0)]
    assert unobserved == ["truck"]  # no observed quantity per бр. -> no row
    # The lift on a per-piece line keeps the template's own row ...
    rows, _ = machine_rows_for(frozenset({"lift"}), "бр.", basis)
    assert rows == [("Автовишка / Автокран", "мсм", 0.04, 160.0)]
    # ... and on a metre line takes the observed quantity per metre.
    rows, _ = machine_rows_for(frozenset({"lift"}), "м", basis)
    assert rows == [("Автовишка", "мсм", 0.00125, 250.0)]
    # An hourly line keeps the machine for the same hour: 1/8 машиносмяна.
    rows, _ = machine_rows_for(frozenset({"lift"}), "ч.ч.", basis)
    assert rows == [("Автовишка", "мсм", 0.125, 250.0)]
    # A template that already carries the machine gets no second one.
    rows, unobserved = machine_rows_for(
        frozenset({"lift"}), "бр.", basis, [("Автовишка / Автокран", "мсм", 0.04, 160.0)])
    assert rows == [] and unobserved == []
    assert unit_family("м3") == "м3" and unit_family("к-т") is None


def test_the_batch_prefers_the_passing_candidate_that_carries_the_machine():
    from app.modules.boq.router import _prefer_machinery

    bare = {"id": "a", "machinery_missing": True}
    lifted = {"id": "b", "machinery_missing": False}
    assert _prefer_machinery([bare, lifted], frozenset({"lift"})) is lifted
    # Nothing passing carries one: the ranked first still stands, never nothing.
    assert _prefer_machinery([bare], frozenset({"lift"})) is bare
    # The work needs no machine: rank order decides, as before.
    assert _prefer_machinery([bare, lifted], frozenset()) is bare
    assert _prefer_machinery([], frozenset({"lift"})) is None
