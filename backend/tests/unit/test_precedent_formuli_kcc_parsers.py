# DDC-CWICR-OE: DataDrivenConstruction - OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Parser coverage for the EMT-Stroi analysis grids mined from won tenders.

Three code paths these workbooks need:

* ``formuli`` — the 'АНАЛИЗНИ ЦЕНИ С ФОРМУЛИ' grid: name row at c0, then
  ``Позиция: <ref>, Основание: <basis>`` with ``за <unit>`` in the tail cell;
  resource rows are ``[code] | name | unit | qty | koef | rate | amount``;
  overhead rides ``върху <class>`` pct rows; the ladder ends ``Общо|<total>``.
* ``kcc2`` totals — ЕМТ writes the final ladder row ``ОБЩО EUR ЕВРО`` (not
  the older ``общо евро`` marker); a bare ``ОБЩО`` marker row carries no
  amount and must not clobber a total already read.
* ``пр.ном.`` remap — 'ном.|пр.ном.|име|мярка|р.н.|цена|коеф.|стойн.' sheets
  whose headers are ``N.<n>`` rows parse through the kcc column map after the
  extra column is folded away; the пр.ном. cell is the bill-position ref.

Run:
    cd backend
    python -m pytest tests/unit/test_precedent_formuli_kcc_parsers.py -v
"""

from __future__ import annotations

from app.modules.norm_expansion.precedents import (
    _prnom_to_kcc_cols,
    detect_analysis_layout,
    parse_analysis_rows_formuli,
    parse_analysis_rows_kcc,
    parse_analysis_rows_kcc2,
)


def _formuli_block() -> list[tuple]:
    return [
        ("Осн.", "Описание", "м-ка", "РН", "К", "Цена", "Общо"),
        ("[1]", "[2]", "[3]", "[4]", "[5]", "[6]", "[7]"),
        ("Доставка, направа и демонтаж на фасадно скеле",),
        ("Позиция: I 01., Основание: ВЪТРЕШНОФИРМЕН", None, None, None, None, None, "за м²"),
        (None, "Труд", None, "0.6", None, None, "3"),
        ("7119-2008", "МОНТАЖНИК, СКЕЛЕ", "Ч.Ч.", "0.6", "1", "5", "3"),
        (None, "Материали", None, None, None, None, "2.03"),
        ("25.11.23.10.49", "СКЕЛЕ ФАСАДНО МОДУЛНО", "м2", "1.0166", "1", "2", "2.03"),
        (None, "Допълнителни разходи", None, None, None, None, "2.56"),
        (None, "върху Труд", "%", "80", None, "3", "2.4"),
        (None, "върху Материали", "%", "8", None, "2.03", "0.16"),
        (None, "Общо", None, None, None, None, None),
        (None, "преки", None, None, None, None, "5.03"),
        (None, "допълнителни", None, None, None, None, "2.56"),
        (None, "общо", None, None, None, None, "7.59"),
        (None, "печалба", "%", "8", None, "7.59", "0.61"),
        (None, "Общо", None, None, None, None, "8.2"),
    ]


def test_formuli_parses_name_unit_resources_and_total():
    drafts = parse_analysis_rows_formuli(_formuli_block())
    assert len(drafts) == 1
    d = drafts[0]
    assert d.name == "Доставка, направа и демонтаж на фасадно скеле"
    assert d.unit == "м²"
    assert float(d.total) == 8.2
    assert float(d.direct_total) == 5.03
    assert len(d.resources) == 2
    assert d.resources[0]["cls"] == "labor"
    assert d.resources[0]["code"] == "7119-2008"
    assert d.resources[1]["cls"] == "materials"
    assert d.charges["labor"]["overhead_pct"] == 80.0
    assert d.charges["profit_pct"] == 8.0
    assert d.charges["norm_ref"] == "ВЪТРЕШНОФИРМЕН"


def test_formuli_empty_ref_and_embedded_name_variants():
    rows = [
        ("Изкоп земни почви - ръчно",),
        ("Позиция: ", None, None, None, None, None, "за м3"),
        (None, "Труд", None, "0.78", None, None, "3.9"),
        (None, "РАБОТНИК 02", "Ч.Ч.", "0.78", "1.0", "5.0", "3.9"),
        (None, "Общо", None, None, None, None, "9.01"),
        ("Позиция: 2 — Насипване на сипък материал", None, None, None, None, None, "за м3"),
        (None, "Труд", None, "0.5", None, None, "2.5"),
        (None, "РАБОТНИК", "Ч.Ч.", "0.5", "1.0", "5.0", "2.5"),
        (None, "Общо", None, None, None, None, "4.0"),
    ]
    drafts = parse_analysis_rows_formuli(rows)
    assert [d.name for d in drafts] == [
        "Изкоп земни почви - ръчно",
        "Насипване на сипък материал",
    ]
    assert drafts[0].unit == "м3"
    assert float(drafts[0].total) == 9.01
    assert drafts[0].resources[0]["name"] == "РАБОТНИК 02"
    assert drafts[1].charges["pos_ref"] == "2"


def test_formuli_detect_beats_dotted_code_nonum():
    assert detect_analysis_layout(_formuli_block()) == "formuli"


def test_kcc2_total_from_obshto_eur_evro_and_bare_obshto():
    rows = [
        ("N.1", "Направа и оформяне на отвор в бетон", "м2", None, None, None, None),
        ("1", "БЕТОНДЖИЯ", "ч.ч.", "1.0", "6.0", "1.0", "6.0"),
        (None, "ОБЩО", None, None, None, None, None),
        (None, "ОБЩО ПРЕКИ РАЗХОДИ", None, None, None, None, "10.09"),
        (None, "ОБЩО РАЗХОДИ", None, None, None, None, "16.86"),
        (None, "ПЕЧАЛБА", "%", "10", "16.86", None, "1.69"),
        (None, "ОБЩО EUR ЕВРО", None, None, None, None, "18.55"),
    ]
    drafts = parse_analysis_rows_kcc2(rows)
    assert len(drafts) == 1
    assert drafts[0].name == "Направа и оформяне на отвор в бетон"
    assert float(drafts[0].total) == 18.55


def test_prnom_grid_remapped_into_kcc_parses_with_totals():
    rows = [
        ("ном.", "пр.ном.", "име", "мярка", "р.н.", "цена", "коеф.", "стойн."),
        ("N.1", "", "Демонтаж на керемиди, вкл. сортиране и сваляне", "м2", "", "", "", ""),
        ("1", "", "ПОКРИВДЖИЯ", "ч.ч.", "0.07", "5", "1", "0.35"),
        (None, None, "ОБЩО РАЗХОДИ", None, None, None, None, "1.08"),
        (None, None, "ПЕЧАЛБА", "%", "10", "1.08", None, "0.11"),
        (None, None, "ОБЩО EUR ЕВРО", None, None, None, None, "1.19"),
    ]
    assert detect_analysis_layout(_prnom_to_kcc_cols(rows)) == "kcc"
    drafts = parse_analysis_rows_kcc(_prnom_to_kcc_cols(rows))
    assert len(drafts) == 1
    d = drafts[0]
    assert d.name.startswith("Демонтаж на керемиди")
    assert d.unit == "м2"
    assert float(d.total) == 1.19
    assert d.resources[0]["name"] == "ПОКРИВДЖИЯ"


def test_prnom_remap_skips_workbook_shaped_sheets():
    rows = [
        ("ном.", "пр.ном.", "име", "мярка", "р.н.", "цена", "коеф.", "стойн.", "формула"),
        (None, None, "АНАЛИЗ N.1", None, None, None, None, None, None),
        (None, None, "ШИФЪР: СЕК05.132-1", None, None, None, None, None, None),
        (None, None, "МЯРКА: м2", None, None, None, None, None, None),
        (None, None, "Направа на зидария 12см", None, None, None, None, None, None),
        ("1", "", "ЗИДАР", "ч.ч.", "0.6", "5", "1", "3", "=ROUND(...)"),
    ]
    rm = _prnom_to_kcc_cols(rows)
    assert rm == [tuple(r) for r in rows]
