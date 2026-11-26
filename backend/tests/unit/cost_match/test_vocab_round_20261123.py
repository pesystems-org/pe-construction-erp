"""Vocab round 2026-11-23 (BUGHUNT F3-F8): each case was a measured same-work false veto or a
different-work false pass on the 2,000-line labelled test set / live corpus sample."""

from __future__ import annotations

import pytest

from app.modules.cost_match.bulgarian import deabbreviate
from app.modules.cost_match.gate import gate
from app.modules.cost_match.sign import sign


def _veto(a: str, b: str):
    return gate(sign(a, None), sign(b, None)).veto


# F8 - hyphen/dot bill abbreviations (meanings checked on live corpus rows)
@pytest.mark.parametrize("raw, expanded", [
    ("Д-КА И М-Ж НА ТЕРАКОТ", "ДОСТАВКА И МОНТАЖ НА ТЕРАКОТ"),
    ("Д-ж на дограма", "Демонтаж на дограма"),
    ("ИЗКОП С БАГЕР ЗЕМ.ПОЧВИ ПРИ 2 УТ.У-ВИЯ", "ИЗКОП С БАГЕР ЗЕМНИ ПОЧВИ ПРИ 2 УТЕЖНЕНИ УСЛОВИЯ"),
    ("Д-КА И ПОЛАГ. НА ТЕРАКОТ", "ДОСТАВКА И ПОЛАГАНЕ НА ТЕРАКОТ"),
])
def test_abbreviations_expand(raw, expanded):
    assert deabbreviate(raw) == expanded
    assert deabbreviate(deabbreviate(raw)) == deabbreviate(raw)  # idempotent


def test_legit_adjective_untouched():
    assert deabbreviate("монтажна основа") == "монтажна основа"


def test_abbreviated_twin_admits():
    assert _veto("Доставка и монтаж на радиаторни обезвъздушители",
                 "Д-КА И М-Ж РАДИАТОРНИ ОБЕЗВЪЗДУШИТЕЛИ") is None


# F3 - material-placing work is supply+install, labour-only phrasing stays labour
@pytest.mark.parametrize("text, cls", [
    ("Армиране", "BOTH"),
    ("Армиране - само труд", "EXIST"),
    ("Засипване с подходящи за насип инертни материали", "BOTH"),
    ("Направа на уплътнен насип от трошляк фр. 0-5 мм", "BOTH"),
    ("Изкоп на земни почви", "EXIST"),
    ("Извозване на трошляк на депо", "EXIST"),
])
def test_op_class(text, cls):
    assert sign(text, None).op_class == cls


# F7 side-find - PE grade is not a bore
def test_pe_grade_is_not_a_diameter():
    assert dict(sign("Тръба ПЕВП 100, PN10, SDR 17 - ∅90", None).specs)["diameter"] == ("90",)
    assert dict(sign("Тръба ПЕВП 110", None).specs)["diameter"] == ("110",)
    assert _veto("Тръба ПЕВП 100, PN10, SDR 17 - ∅90", "Тръба ПЕВП 100, PN10, SDR 17 - ∅225") \
        == "spec_conflict:diameter"


# F7 - trench depth band is identity, width is not (operator decision 2026-11-23)
def test_trench_depth_band():
    assert _veto("Ръчен изкоп с ширина до 0,8м и дълбочина до 2,8м",
                 "Ръчен изкоп с ширина до 0,8 м и дълбочина до 1,5 м") == "spec_conflict:trench_depth"
    assert _veto("Ръчен изкоп с ширина до 0,8м и дълбочина до 2,8м",
                 "Ръчен изкоп с ширина до 1,2м и дълбочина до 2,8м") is None
    assert dict(sign("Изкоп с ширина 0,6 до 1,2м и дълбочина от 0 до 2м", None).specs)["trench_depth"] == ("2",)


# F6 - standalone rider ops, loading vs transport, cargo, interior vs facade
@pytest.mark.parametrize("a, b, expected", [
    ("ПРЕВОЗ НА ЗЕМНИ МАСИ Д0 15 КМ", "УПЛЪТНЯВАНЕ ЗЕМНИ ПОЧВИ РЪЧНО С РЪЧНА ТРАМБОВКА", "op_incompatible"),
    ("Превоз земни маси на депо до 5км", "Натоварване с багер на транспорт излишни земни почви", "op_incompatible"),
    ("Превоз земни маси на депо до 5км", "Превоз строителни отпадъци на депо до 5 км", "attr_conflict"),
    ("Механизирано разбиване на вътрешни тухлени зидове", "Механизирано разбиване на фасадни тухлени зидове",
     "object_location_conflict"),
])
def test_different_work_is_vetoed(a, b, expected):
    v = _veto(a, b)
    assert v is not None and v.startswith(expected), v


@pytest.mark.parametrize("a, b", [
    ("Изкоп с багер с натоварване на транспорт", "Изкоп с багер"),
    ("Изкоп на земни почви", "Изкоп на земни маси"),
    ("Доставка и монтаж на вътрешни врати", "Доставка и монтаж на врати"),
])
def test_same_work_still_admits(a, b):
    assert _veto(a, b) is None


def test_trucks_are_not_loading():
    assert "load" not in sign("Товарен автомобил 10т", None).operations


# F5 - typos, truncations, lookalike letters in residual words
@pytest.mark.parametrize("a, b", [
    ("Гъвкав въздуховод ø250mm, топлоизолиран с минерална вата",
     "Доставка и монтаж на гъвкъв въздуховод ø250mm, топлоизолиран с минерална вата"),
    ("Държач за шина от горещопоц.стомана 40/4мм №2037", "Държач за шина от горещопоцинкована стомана 40/4мм №2037"),
    ("ТРЪБИ РР Ø25, PN16 - включително фасонни парчета",
     "ТРЪБИ ЗА ВОДОПРОВОДНА МРЕЖА ОТ PP 25, PN16 - включително фасонни парчета"),
])
def test_typo_tolerant_residuals(a, b):
    assert _veto(a, b) is None
