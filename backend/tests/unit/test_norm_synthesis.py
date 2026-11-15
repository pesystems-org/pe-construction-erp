# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Unit tests for the draft-norm synthesis helpers.

Pure pieces only: the СЕК норма-време lookup, the norm-name cleaner, the
resource cleaning/grouping and the draft→create_norm recipe argument
shaping. The DB-backed ladder (precedents → adapted → insufficient) lives
in tests/pg/test_gaudi_norm_analysis.py.
"""

from __future__ import annotations

import pytest

from app.modules.norm_expansion import synthesis


def test_norm_time_lookup_matches_masonry():
    bound = synthesis.norm_time_lookup(
        "Зидария от плътни тухли, дебелина 25 см", "м2"
    )
    assert bound is not None
    assert bound["class_id"] == "zidaria_tuhla_25"
    assert (bound["hh_lo"], bound["hh_hi"]) == (2.0, 2.8)
    assert bound["source"]


def test_norm_time_lookup_unit_gate():
    """A м3 line never gets the м2 range - dimensions gate the class."""
    assert (
        synthesis.norm_time_lookup("Зидария от плътни тухли", "м3") is None
    )


def test_norm_time_lookup_variant_refines_range():
    bound = synthesis.norm_time_lookup(
        "Кофраж на колона", "м2"
    )
    assert bound is not None
    assert bound["class_id"] == "kofraj_kolona"
    assert bound["hh_lo"] == 1.4


def test_norm_time_lookup_corrections_extend_bound():
    bound = synthesis.norm_time_lookup(
        "Зидария от плътни тухли по крива линия", "м2"
    )
    assert bound is not None
    assert bound["corrections"]
    assert bound["adj_hi"] > bound["hh_hi"]


def test_norm_time_lookup_no_match_is_none():
    assert (
        synthesis.norm_time_lookup("Изкоп за окопи и дренажи", "м3") is None
    )


def test_clean_norm_name_strips_document_prose():
    assert (
        synthesis.clean_norm_name(
            "16 Монтаж на врата съгласно изискванията на ТС"
        )
        == "МОНТАЖ НА ВРАТА"
    )


def test_res_clean_collapsed_row():
    r = synthesis.res_clean(
        {"cls": "other", "name": "Работник ч.ч. 0,27 10,00",
         "unit": None, "qty": 1.0}
    )
    assert r["name"] == "Работник" and r["qty"] == 0.27
    assert synthesis.res_group(r) == 0


def test_res_group_buckets_by_unit_when_cls_vague():
    assert synthesis.res_group({"cls": "materials", "unit": "чч"}) == 0
    assert synthesis.res_group({"cls": "other", "unit": "мсм"}) == 2
    assert synthesis.res_group({"cls": "materials", "unit": "бр"}) == 1


def test_draft_to_recipe_args_kod_and_custom():
    draft = {
        "resources": [
            {"name": "БАГЕР", "unit": "мсм", "qty": 0.03, "koef": 1.0,
             "group_id": 2, "kod": "опер083"},
            {"name": "ТАКТИЛНИ ПЛОЧИ", "unit": "м2", "qty": 1.1,
             "koef": 1.0, "group_id": 1},
            {"name": "zero", "unit": "бр", "qty": 0, "koef": 1.0,
             "group_id": 1},
        ]
    }
    args = synthesis.draft_to_recipe_args(draft)
    assert len(args) == 2
    assert args[0]["kod"] == "опер083"
    assert args[1]["custom"]["name"] == "ТАКТИЛНИ ПЛОЧИ"
    assert args[1]["custom"]["group_id"] == 1
