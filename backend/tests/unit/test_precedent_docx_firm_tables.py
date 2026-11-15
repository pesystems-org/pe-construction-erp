# DDC-CWICR-OE: DataDrivenConstruction - OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Parser coverage for the firm-analysis DOCX family (of279539 export).

The firm export packs one or more analyses per table with a split head:
``name`` → ``за 1 <unit>`` → ``СЕК <шифър>`` (often merged into the
``р.н.|цена|коеф.|ст-ст`` column header row) → ``МАТЕРИАЛ``/``МЕХАНИЗАЦИЯ``/
``ТРУД`` sections → ``ДОП.РАЗХОДИ:`` %-surcharge rows → ``общо:`` →
``печалба`` → ``ВСИЧКО БЕЗ ДДС:``. Resource rows are positional
``name | unit | qty | rate | | koef | | amount`` — no leading index cell.

Run:
    cd backend
    python -m pytest tests/unit/test_precedent_docx_firm_tables.py -v
"""

from __future__ import annotations

import docx
import pytest

from app.modules.norm_expansion.precedents import load_analyses_docx


def _doc(path, tables: list[list[list[str]]]) -> str:
    d = docx.Document()
    for rows in tables:
        t = d.add_table(rows=len(rows), cols=max(len(r) for r in rows))
        for ri, row in enumerate(rows):
            for ci, txt in enumerate(row):
                t.cell(ri, ci).text = txt
    d.save(str(path))
    return str(path)


def _firm_rows() -> list[list[str]]:
    return [
        ["Подложка и засипка от пясък", "", "", "", "", "", "", ""],
        ["за 1 м3", "", "", "", "", "", "", ""],
        ["СЕК 23.081", "", "р.н.", "цена", "коеф.", "", "ст-ст", ""],
        ["МАТЕРИАЛ", "", "", "", "", "", "", ""],
        ["пясък", "м3", "1,15", "20,00", "", "1", "", "23,00"],
        ["МЕХАНИЗАЦИЯ", "", "", "", "", "", "", ""],
        ["механична тръмбовка", "мсм", "0,05500", "110,00", "", "1", "", "6,05"],
        ["ТРУД", "", "", "", "", "", "", ""],
        ["работник", "чч", "1,320", "6,14", "", "1", "", "8,10"],
        ["ДОП.РАЗХОДИ:", "", "", "", "", "", "", ""],
        ["материали", "", "8%", "23", "", "", "", "1,84"],
        ["труд", "", "95%", "8,10", "", "", "", "7,70"],
        ["м-ция", "", "35%", "6,05", "", "", "", "2,12"],
        ["доп.р-ди (вс.)", "", "", "", "", "", "", "11,66"],
        ["общо:", "", "", "", "", "", "", "48,81"],
        ["печалба", "", "10%", "", "", "", "", "4,88"],
        ["ВСИЧКО БЕЗ ДДС:", "", "", "", "", "", "", "53,69"],
    ]


def test_firm_table_split_opener_full_ladder(tmp_path):
    p = _doc(tmp_path / "firm.docx", [_firm_rows()])
    drafts = load_analyses_docx(p)
    assert len(drafts) == 1
    d = drafts[0]
    assert d.name == "Подложка и засипка от пясък"
    assert d.unit == "м3"
    assert d.jifwr == "СЕК 23.081"
    assert float(d.direct_total) == pytest.approx(48.81)
    assert float(d.total) == pytest.approx(53.69)
    assert d.charges["profit"]["amount"] == pytest.approx(4.88)


def test_firm_table_resource_positional_values(tmp_path):
    p = _doc(tmp_path / "firm.docx", [_firm_rows()])
    d = load_analyses_docx(p)[0]
    assert [(r["name"], r["qty"], r["rate"], r["amount"]) for r in d.resources] == [
        ("пясък", 1.15, 20.0, 23.0),
        ("механична тръмбовка", 0.055, 110.0, 6.05),
        ("работник", 1.32, 6.14, 8.1),
    ]
    assert {r["cls"] for r in d.resources} == {"materials", "machines", "labor"}
    # koef column rides along when a fourth numeric is present
    assert d.resources[0]["koef"] == 1.0


def test_firm_table_pct_surcharges_are_overheads_not_resources(tmp_path):
    p = _doc(tmp_path / "firm.docx", [_firm_rows()])
    d = load_analyses_docx(p)[0]
    labels = [o["label"] for o in d.charges["overheads"]]
    assert labels == ["материали", "труд", "м-ция", "доп.р-ди (вс.)"]
    assert d.charges["overheads"][-1]["amount"] == pytest.approx(11.66)
    assert all(r["name"] not in labels for r in d.resources)


def test_firm_table_mid_table_second_opener(tmp_path):
    rows = _firm_rows() + [
        ["Доставка на баластра", "", "", "", "", "", "", ""],
        ["за 1 м3", "", "", "", "", "", "", ""],
        ["вфн", "", "р.н.", "цена", "коеф.", "", "ст-ст", ""],
        ["МАТЕРИАЛ", "", "", "", "", "", "", ""],
        ["баластра", "м3", "1,00", "25,00", "", "1", "", "25,00"],
        ["доп.р-ди (вс.)", "", "", "", "", "", "", "2,00"],
        ["общо:", "", "", "", "", "", "", "27,00"],
        ["печалба", "", "10%", "", "", "", "", "2,70"],
        ["ВСИЧКО БЕЗ ДДС:", "", "", "", "", "", "", "29,70"],
    ]
    p = _doc(tmp_path / "firm.docx", [rows])
    drafts = load_analyses_docx(p)
    assert [d.name for d in drafts] == [
        "Подложка и засипка от пясък",
        "Доставка на баластра",
    ]
    assert float(drafts[1].total) == pytest.approx(29.70)
    assert [r["name"] for r in drafts[1].resources] == ["баластра"]
    # second analysis' resources must not bleed into the first draft
    assert [r["name"] for r in drafts[0].resources] == [
        "пясък",
        "механична тръмбовка",
        "работник",
    ]


def test_firm_table_sek_inside_header_row_lands_jifwr(tmp_path):
    p = _doc(tmp_path / "firm.docx", [_firm_rows()])
    assert load_analyses_docx(p)[0].jifwr == "СЕК 23.081"


def test_firm_table_multiline_sek_cell_first_line_only(tmp_path):
    rows = _firm_rows()
    rows[2] = ["СЕК 23.081\nМЕХАНИЗАЦИЯ", "", "р.н.", "цена", "коеф.", "", "ст-ст", ""]
    p = _doc(tmp_path / "firm.docx", [rows])
    assert load_analyses_docx(p)[0].jifwr == "СЕК 23.081"


def test_marker_name_unit_opener_still_works(tmp_path):
    rows = [
        ["7", "Изкоп и натоварване на пръст", "м3", "", ""],
        ["ТРУД", "", "", "", ""],
        ["работник", "чч", "0,50", "20,00", "10,00"],
        ["ВСИЧКО:", "", "", "", "10,00"],
    ]
    p = _doc(tmp_path / "old.docx", [rows])
    drafts = load_analyses_docx(p)
    assert len(drafts) == 1
    assert drafts[0].name == "Изкоп и натоварване на пръст"
    assert drafts[0].unit == "м3"
    assert drafts[0].resources[0]["qty"] == 0.5
    assert float(drafts[0].total) == pytest.approx(10.0)


def test_indexed_resource_row_drops_r_n_column(tmp_path):
    rows = [
        ["7", "Изкоп", "м3", "", "", "", ""],
        ["ТРУД", "", "", "", "", "", ""],
        ["1", "работник", "чч", "0,50", "20,00", "", "10,00"],
        ["ВСИЧКО:", "", "", "", "", "", "10,00"],
    ]
    p = _doc(tmp_path / "idx.docx", [rows])
    d = load_analyses_docx(p)[0]
    assert d.resources[0]["qty"] == 0.5
    assert d.resources[0]["rate"] == 20.0
    assert d.resources[0]["amount"] == 10.0


def test_firm_table_wrapped_name_rows_join(tmp_path):
    # a name spanning two merged rows must open ONE draft, not a
    # fragment draft named by its tail
    rows = [
        ["Доставка и монтаж на помпи за ПХ и оборудване към тях (компл.в зоната", "", "", "", "", "", "", ""],
        ["с резервоари)", "", "", "", "", "", "", ""],
        ["за 1 бр", "", "", "", "", "", "", ""],
        ["СЕК 33.001", "", "р.н.", "цена", "коеф.", "", "ст-ст", ""],
        ["ТРУД", "", "", "", "", "", "", ""],
        ["работник", "чч", "2,00", "6,14", "", "1", "", "12,28"],
        ["общо:", "", "", "", "", "", "", "12,28"],
        ["ВСИЧКО БЕЗ ДДС:", "", "", "", "", "", "", "13,51"],
    ]
    p = _doc(tmp_path / "wrap.docx", [rows])
    drafts = load_analyses_docx(p)
    assert len(drafts) == 1
    assert drafts[0].name == (
        "Доставка и монтаж на помпи за ПХ и оборудване към тях "
        "(компл.в зоната с резервоари)"
    )
    assert drafts[0].unit == "бр"
    assert float(drafts[0].total) == pytest.approx(13.51)


def test_qty_first_row_keeps_quantity(tmp_path):
    # a leading non-integer numeric is quantity, not a р.н. index
    rows = [
        ["7", "Изкоп", "м3", "", "", ""],
        ["ТРУД", "", "", "", "", ""],
        ["0,50", "работник", "чч", "20,00", "", "10,00"],
        ["ВСИЧКО:", "", "", "", "", "10,00"],
    ]
    p = _doc(tmp_path / "qfirst.docx", [rows])
    d = load_analyses_docx(p)[0]
    assert d.resources[0]["qty"] == 0.5
    assert d.resources[0]["amount"] == 10.0
