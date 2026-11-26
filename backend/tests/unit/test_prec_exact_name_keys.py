"""Item 1 / F11 (2026-11-23): the анализ lane's exact-name keys.

The library index and the query must build tokens and exact-name keys the same way:
Latin spec words survive (PN10, DN80 - name_fold folds only Cyrillic), a per-unit tail
('... за 1 бр') is the same item, and the KCC wrap-up tail cut must leave a real work head -
unguarded, 'Натоварване и извозване на строителни отпадъци ...' was cut to 'Натоварване и'
and dozens of different rows became "exact" matches of that stub."""

from app.modules.norm_expansion.gaudi_analysis import (
    _UNIT_TAIL_RE,
    _MIN_TOKEN_LEN,
    _core_cut,
    _name_key,
    _tokens,
)


def test_latin_spec_words_are_index_tokens():
    toks = {t for t in _tokens("ГЛУХ ФЛАНЕЦ Ф DN 80, PN10") if len(t) >= _MIN_TOKEN_LEN}
    assert "pn10" in toks


def test_tail_cut_that_would_leave_a_stub_is_refused():
    line = "Натоварване и извозване на строителни отпадъци на депо до 20км, вкл. такса депониране"
    assert _core_cut(line) == line


def test_tail_cut_keeps_a_real_work_head():
    line = "Отстраняване на стара компрометирана покривна обшивка, вкл. натоварване и извозване"
    assert _core_cut(line) == "Отстраняване на стара компрометирана покривна обшивка"


def test_per_unit_tail_is_the_same_item():
    a = "Доставка и монтаж преходни pvc лаисни при врати с дължина 100 см за 1 бр"
    b = "Доставка и монтаж преходни pvc лаисни при врати с дължина 100 см"
    assert _name_key(_UNIT_TAIL_RE.sub("", a)) == _name_key(b)
    assert _UNIT_TAIL_RE.sub("", "Бетон C20/25 (за 1 м3)") == "Бетон C20/25"


def test_a_real_quantity_is_not_a_per_unit_tail():
    assert _UNIT_TAIL_RE.sub("", "Комплект за 10 бр") == "Комплект за 10 бр"
