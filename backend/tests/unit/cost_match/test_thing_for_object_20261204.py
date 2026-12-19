"""A thing FOR an object is named by its own words too (operator, 2026-12-04: "Да, оправи го").

Seen on the live index after the vocabulary rounds: "уплътнител за шахта" was proven only by "за шахта" - of
its 29 voters 2 were seals, the rest rings, frames and extensions for a manhole. A purpose-marked line now
carries the words of the thing itself (``THING_MARK``), compared apart from the words of the object: two
marked rows that both name the thing cleanly and share no word for it are different things.

Every pair is a line of a measured bill and a corpus row that voted on it. The rule was measured three times
before it was written this way - the "kept" cases are the votes the first two forms refused wrongly."""

from __future__ import annotations

import pytest

from app.modules.cost_match.bulgarian import PURPOSE_MARK, THING_MARK
from app.modules.cost_match.gate import object_proof
from app.modules.cost_match.sign import sign


def _proof(line: str, row: str) -> str | None:
    step = object_proof(sign(line, None), sign(row, None))
    return step.veto if step is not None else None


def _things(text: str) -> set[str]:
    return {w[len(THING_MARK):] for w in sign(text, None).object_name if w.startswith(THING_MARK)}


@pytest.mark.parametrize("line, row", [
    ("Доставка и монтаж на уплътнител за шахта",
     "доставка и монтаж на бетонен пръстен за шахта с характеристики dn 1000, включително фиксиране"),
    ("Доставка и монтаж на уплътнител за шахта", "Доставка и монтаж единична рамка за шахта"),
    ("Доставка и монтаж на уплътнител за шахта", "ДОСТАВКА И МОНТАЖ НА УДЪЛЖИТЕЛ ЗА ПЛАСТМАСОВА ШАХТА 30х30СМ ЗА СК"),
    ("МЕСИТЕЛ ЗА ТОАЛЕТЕН УМИВАЛНИК", "доставка и монтаж на полуботуш за мивка"),
    ("Гръб за мивка, ПДЧ до 10мм, ширина 180 cm, височина до 60см", "БОТУШ ЗА МИВКА"),
])
def test_another_thing_for_the_same_object_is_refused(line: str, row: str) -> None:
    veto = _proof(line, row)
    assert veto is not None and veto.startswith("name_mismatch"), veto


@pytest.mark.parametrize("line, row", [
    ("Доставка и монтаж на уплътнител за шахта", "доставка и монтаж на уплътнител за шахта рр dn200"),
    ("Доставка и монтаж на уплътнител за шахта", "Доставка и монтаж на гумено уплътнение за шахта"),
    # the thing stands behind a remark, a label or a material word
    ("Доставка и монтаж на стойки за пътни знаци.",
     "Монтаж на /съществуваща/ поцинкована стойка за пътни знаци Ø60 до 4.5м.над терен"),
    ("Стойка за стълб за камери до 10 кг.", "Консуматив - Стойка за стълб за моторизирани и стационарни камери."),
    ("Държачи за проводник по покрив", "Държач - неръждаем, корпус РА6 сив за проводник Ø8"),
    # one shared word is enough: a guard set for the box, the same connection with other sizes
    ("Предпазно гърне за ТСК", "Охранителна (предпазна) гарнитура за СК ф80 с гърне"),
    # a material laid FOR the object names no other thing - the rows of that layer keep their vote
    ("ДОСТАВКА И ПОЛАГАНЕ НА СКАЛЕН МАТЕРИАЛ С НЕСОРТИРАНА ЗЪРНОМЕТРИЯ ЗА ТРОТОАРИ И ГАРАЖИ",
     "Доставка и полагане на основа от трошен камък фракция 0/40мм с дебелина 25 см под бетонови павета"),
    ("Доставка, полагане и уплътняване на трошен камък (0-40мм), за направа на нова основа за тротоарни настилки",
     "Доставка и полагане на трошен камък 0/4 мм за основа  за тротоари, съгласно БДС EN 13242"),
])
def test_the_same_thing_or_an_unnamed_one_keeps_its_vote(line: str, row: str) -> None:
    veto = _proof(line, row)
    assert veto is None or not veto.startswith("name_"), veto


@pytest.mark.parametrize("text, things", [
    ("Доставка и монтаж на уплътнител за шахта РР DN315", {"уплътнител"}),
    ("доставка и монтаж на бетонен пръстен за шахта", {"пръстен"}),
    ("Доставка и монтаж единична рамка за шахта", {"единична", "рамка"}),
    ("Монтаж на /съществуваща/ поцинкована стойка за пътни знаци Ø60", {"съществуваща", "стоика"}),
    # a material or a property word heads the phrase: no other thing is named
    ("ДОСТАВКА И ПОЛАГАНЕ НА СКАЛЕН МАТЕРИАЛ С НЕСОРТИРАНА ЗЪРНОМЕТРИЯ ЗА ТРОТОАРИ", set()),
    ("Доставка и полагане трошен камък фракция 0/40 мм за основа на тротоар с дебелина 15 см", set()),
    # not a purpose-marked line at all: the family word is the object itself
    ("Доставка и монтаж на ревизионна шахта ф1000", set()),
])
def test_the_words_that_name_the_thing(text: str, things: set[str]) -> None:
    assert _things(text) == things


def test_the_purpose_mark_itself_is_unchanged() -> None:
    # which lines are purpose-marked did not move with this change - only what a marked line says
    assert PURPOSE_MARK in sign("Доставка и монтаж на уплътнител за шахта", None).object_name
    assert PURPOSE_MARK not in sign("Доставка и монтаж на ревизионна шахта ф1000", None).object_name
