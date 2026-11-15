# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Unit tests for the lex.bg structural parser (pure functions, no I/O)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from app.modules.legal_kb import lexbg  # noqa: E402


FIXTURE = """
<html><body>
<div class="Part" id="i_2"><p class="Title">Част първа.<br>ОСНОВНИ ПОЛОЖЕНИЯ<br></p></div>
<div class="Heading" id="i_3"><p class="Title">Глава първа.<br>ПРЕДМЕТ, ЦЕЛ И ПРИНЦИПИ<br></p></div>
<p class="Title">Предмет и цел<br></p>
<div><b>Чл. 1.</b> (1) Този закон определя условията и реда.<br>(2) Възложителите прилагат закона.</div>
<div><b>Чл. 2.</b> (1) Целта е ефективност при разходване.</div>
<div class="Heading" id="i_4"><p class="Title">Глава втора.<br>ИЗКЛЮЧЕНИЯ<br></p></div>
<div class="Section" id="i_5"><p class="Title">Раздел I. Общи изключения<br></p></div>
<div><b>Чл. 13.</b> (1) Законът не се прилага:<br>1. за договори между държавни organи.</div>
<div><b>Чл. 14.</b> (1) Прилага се при публични средства.</div>
<div>Приложение № 1 към чл. 5<br>Образец на декларация<br>Декларирам, че...",
</body></html>
"""


def test_parse_extracts_articles_with_provenance():
    recs = lexbg.parse_lexbg_html(FIXTURE)
    arts = [r for r in recs if r["kind"] == "article"]
    assert [a["article_no"] for a in arts] == ["1", "2", "13", "14"]
    assert arts[0]["part"].startswith("Част първа")
    assert arts[0]["chapter"].startswith("Глава първа")
    assert "ПРЕДМЕТ" in arts[0]["chapter"]
    assert arts[2]["chapter"].startswith("Глава втора")
    assert arts[2]["section"].startswith("Раздел I")
    # article text keeps its own number and does not swallow the next heading
    assert arts[0]["text"].startswith("Чл. 1.")
    assert "Глава втора" not in arts[1]["text"]
    assert "Чл. 2." in arts[1]["text"]


def test_parse_captures_annex():
    recs = lexbg.parse_lexbg_html(FIXTURE)
    annexes = [r for r in recs if r["kind"] == "annex"]
    assert len(annexes) == 1
    assert annexes[0]["annex_no"] == "1"
    assert "Декларирам" in annexes[0]["text"]


def test_parse_empty_on_no_markers():
    assert lexbg.parse_lexbg_html("<html><body>no law here</body></html>") == []


def test_decode_prefers_cp1251_for_cyrillic():
    raw = "Чл. 56. Текст".encode("windows-1251")
    assert "Чл. 56" in lexbg.decode_html(raw)
