"""Unit tests for boq.text_lint — the post-import position text lint.

The lint is what the "Проверка на текст" step in the import modal drives:
read-only scan grouped by class, then a confirmed apply of the fixable
classes only. These tests pin the detector behaviour the UI depends on:
safe folds fire, ambiguous issues are flagged (never fixed), and the fix
pipeline is idempotent.
"""

from app.modules.boq.text_lint import (
    fix_description,
    fix_unit,
    lint_positions,
)


def _lint_one(desc, unit="м2"):
    return lint_positions([{"id": "p", "ordinal": "1", "description": desc, "unit": unit}])


def test_mixed_script_folds_latin_lookalikes():
    rep = _lint_one("Павaж от павета, чешкa брава, Tактилни плочи")
    ms = rep["classes"]["mixed_script"]
    assert ms["count"] == 1
    after = ms["examples"][0]["after"]
    assert "Паваж" in after and "чешка" in after and "Тактилни" in after


def test_latin_acronyms_and_clean_text_untouched():
    rep = _lint_one("Изпълнение на PVC тръбопровод и XPS изолация")
    assert rep["classes"]["mixed_script"]["count"] == 0
    assert rep["total_fixable"] == 0


def test_duplicate_word_collapses_consecutive_only():
    rep = _lint_one("Изкоп на на траншея за монтаж монтаж")
    assert rep["classes"]["duplicate_word"]["count"] == 1
    assert rep["classes"]["duplicate_word"]["examples"][0]["after"] == (
        "Изкоп на траншея за монтаж"
    )


def test_dangling_punct_tightens_and_strips():
    rep = _lint_one("Доставка на бетон , за основи ;")
    dp = rep["classes"]["dangling_punct"]
    assert dp["count"] == 1
    assert dp["examples"][0]["after"] == "Доставка на бетон, за основи"


def test_unit_variants_fold_to_corpus_canon():
    for raw, canon in [
        ("m2", "м2"), ("м²", "м2"), ("кв. м", "м2"),
        ("m3", "м3"), ("m³", "м3"), ("куб.м.", "м3"),
        ("бр", "бр."), ("брой", "бр."), ("pcs", "бр."),
        ("kg", "кг"), ("t", "т"), ("cm", "см"), ("mm", "мм"), ("m", "м"),
    ]:
        rep = _lint_one("Ред", unit=raw)
        uv = rep["classes"]["unit_variant"]
        assert uv["count"] == (0 if raw == canon else 1), raw
        if uv["count"]:
            assert uv["examples"][0]["after"] == canon, raw
        assert fix_unit(raw, {"unit_variant"}) == canon


def test_unclosed_quote_and_bracket_are_flag_only():
    rep = _lint_one('Монтаж на "стълбове (ляви')
    assert rep["classes"]["unclosed_quote"]["count"] == 1
    assert rep["classes"]["unclosed_bracket"]["count"] == 1
    assert rep["classes"]["unclosed_quote"]["examples"][0]["after"] is None
    # Flag classes never produce a fix
    assert fix_description('Монтаж на "стълбове (ляви', {"unclosed_quote", "unclosed_bracket"}) == (
        'Монтаж на "стълбове (ляви'
    )


def test_balanced_punctuation_not_flagged():
    rep = _lint_one('Монтаж на "стълбове" (ляви) и анкери [12бр]')
    assert rep["classes"]["unclosed_quote"]["count"] == 0
    assert rep["classes"]["unclosed_bracket"]["count"] == 0


def test_abbreviations_not_dangling():
    rep = _lint_one("Доставка на анкери, вкл. монтаж, бр. 12")
    assert rep["classes"]["dangling_punct"]["count"] == 0


def test_unknown_unit_flagged_not_changed():
    rep = _lint_one("Ред", unit="мч")
    assert rep["classes"]["unknown_unit"]["count"] == 1
    assert fix_unit("мч", {"unit_variant"}) == "мч"


def test_registered_noun_and_scaled_units_are_clean():
    # Per-occurrence nouns carry semantics a bare бр. would destroy - they
    # resolve through the matcher's own table and stay verbatim. The generic
    # комплект family folds to к-т (checked below) - and полукомплект
    # ("half-set") must not.
    for unit in ("чифт", "Свързване", "Възел", "полукомплект"):
        rep = _lint_one("Ред", unit=unit)
        assert rep["classes"]["unknown_unit"]["count"] == 0, unit
        assert rep["classes"]["unit_variant"]["count"] == 0, unit
    # Комплектен is the set family - a real variant, canon к-т.
    rep = _lint_one("Ред", unit="Комплектен")
    assert rep["classes"]["unit_variant"]["count"] == 1
    assert rep["classes"]["unit_variant"]["examples"][0]["after"] == "к-т"
    # Bulk-priced units are valid; already-canonical ones stay clean, and a
    # non-canonical noun spelling folds while KEEPING its scale.
    for unit in ("100 м3", "100 м", "100 м2", "1000 м3"):
        rep = _lint_one("Ред", unit=unit)
        assert rep["classes"]["unknown_unit"]["count"] == 0, unit
        assert rep["classes"]["unit_variant"]["count"] == 0, unit
    rep = _lint_one("Ред", unit="100 броя")
    assert rep["classes"]["unit_variant"]["count"] == 1
    assert rep["classes"]["unit_variant"]["examples"][0]["after"] == "100 бр."


def test_canonical_unit_scale_and_folds():
    from app.modules.cost_match.vocab.units_bg import canonical_unit

    assert canonical_unit("100 броя") == "100 бр."
    assert canonical_unit("10 Комплект") == "10 к-т"
    assert canonical_unit("100 м3") == "100 м3"
    assert canonical_unit("бp.") == "бр."          # Latin p folds first
    assert canonical_unit("маш.-ч") == "машиночас"  # override table
    assert canonical_unit("тон/км") == "тон/км"     # rate expr - verbatim
    assert canonical_unit("евро/мсм") == "евро/мсм"  # currency - verbatim
    assert canonical_unit("мч") is None
    # idempotent
    for u in ("м2", "бр.", "100 м3", "к-т", "ч.ч.", "мсм"):
        assert canonical_unit(canonical_unit(u)) == canonical_unit(u)


def test_fix_pipeline_is_idempotent():
    src = "Павaж на на павета , двор ;"
    classes = {"mixed_script", "duplicate_word", "dangling_punct"}
    once = fix_description(src, classes)
    assert once == "Паваж на павета, двор"
    assert fix_description(once, classes) == once


def test_clean_row_produces_no_issues():
    rep = lint_positions(
        [{"id": "p", "ordinal": "1", "description": "Бетон C30/37 за основи", "unit": "м3"}]
    )
    assert rep["total_fixable"] == 0
    assert rep["total_flags"] == 0
