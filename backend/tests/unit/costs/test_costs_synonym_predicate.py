"""DB-free tests for the main cost-browser multilingual synonym predicate.

``synonym_text_predicate`` wires the shared construction-vocabulary matcher
(:func:`app.modules.cost_explorer.search.match_terms`) into the primary cost
database ``search`` / ``list`` / ``autocomplete`` queries, so a search for
``rebar`` also reaches ``reinforcement`` / ``Bewehrung`` / ``armatura`` in the
main browser - the same forgiving matching the Cost Explorer already shipped.

These tests compile the built predicate to PostgreSQL SQL (no database
connection) and assert the synonym expansion, the word-boundary guard that
keeps a short cross-language synonym from hiding inside an unrelated word, and
the LIKE-wildcard escaping. They are pure and DB-free: nothing here opens a
session, so the suite runs without a live cluster.
"""

from __future__ import annotations

import re

from sqlalchemy.dialects import postgresql

from app.modules.costs.repository import (
    _escape_like,
    _query_tokens,
    synonym_text_predicate,
)


def _compiled(query: str) -> str:
    """Compile the predicate for ``query`` to lowercased PostgreSQL SQL text."""
    predicate = synonym_text_predicate(query)
    assert predicate is not None, f"expected a predicate for {query!r}"
    return str(
        predicate.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    ).lower()


# ── blank input ─────────────────────────────────────────────────────────────


def test_blank_query_returns_no_predicate() -> None:
    """A blank / whitespace query yields no filter so the caller can skip it."""
    assert synonym_text_predicate("") is None
    assert synonym_text_predicate("   ") is None


# ── multilingual synonym expansion ──────────────────────────────────────────


def test_rebar_expands_to_multilingual_synonyms() -> None:
    """'rebar' reaches its cross-language reinforcement synonyms in the SQL."""
    sql = _compiled("rebar")
    # The user's own word is matched as a substring (partial ILIKE).
    assert "rebar" in sql
    assert "ilike" in sql
    # Cross-language synonyms from the same construction group are injected.
    for synonym in ("reinforcement", "bewehrung", "armatura"):
        assert synonym in sql, f"expected synonym {synonym!r} in the expanded predicate"


def test_accent_free_query_reaches_concrete_group() -> None:
    """An accent-free 'beton' reaches the English 'concrete' synonym."""
    assert "concrete" in _compiled("beton")


# ── poisoning guard: synonyms match on word boundaries ──────────────────────


def test_cross_language_synonyms_matched_on_word_boundaries() -> None:
    """A short foreign synonym uses a boundary regex, never a naked substring.

    French 'porte' (door) must be anchored on word boundaries so it cannot
    hide inside an unrelated word such as 'supported'. ``\\y`` is
    ctype-dependent and under the embedded cluster's C locale Cyrillic
    letters are not word characters, so the anchor never fires; the
    boundary is an explicit character class instead - the same anchor,
    proof against any locale. The word the user typed ('door') stays a
    substring match.
    """
    sql = _compiled("door")
    assert "~*" in sql  # whole-word synonyms use the regex operator
    assert re.search(r"\(\^\|\[\^[^\]]*\]\)porte\(", sql)  # (^|[^...])porte([^...]|$)
    assert "%porte%" not in sql  # never a naked substring for the injected synonym
    assert "%door%" in sql  # the user's own word IS a substring match


# ── multi-word queries match per token, not as one contiguous phrase ───────


def test_multiword_query_ands_per_token() -> None:
    """A function word / reorder must not flip a hit into a miss.

    "тухлена зидария с d = 8 см" is stored in the corpus as
    "тухлена зидария d = 8 см" - the extra "с" (with) used to make the whole
    string one ILIKE phrase and return zero rows. Identity tokens are AND'd
    per word; the function word and bare single letters drop out entirely
    rather than becoming vacuous ``%x%`` clauses.
    """
    sql = _compiled("тухлена зидария с d = 8 см")
    assert " and " in sql  # token groups are AND-combined
    for token in ("тухлена", "зидария"):
        assert f"%{token}%" in sql, f"identity token {token!r} missing from predicate"
    for dropped in ("%с%", "%d%"):
        assert dropped not in sql, f"stopword/single-char token leaked into predicate: {dropped}"
    assert "%=%" not in sql  # a punctuation-only token is not a filter


def test_spec_tokens_do_not_gate_recall() -> None:
    """Digit/model/unit tokens refine ranking, they never zero the result.

    "стартово блокче модел A4, h = 40cm" must still reach the catalogue row
    "стартово блокче" that carries no spec: ``модел``/``A4``/``40cm`` are
    spec-class tokens and drop out of the WHERE entirely while the identity
    words stay AND'd. The comma on "A4," and the stray "h" are stripped on
    the way in. The ``доставка монтаж`` prefix is deliberately op-worded:
    operation words are likewise non-gating (they name the work on the
    object, not the object) - this query doubles as that pin.
    """
    sql = _compiled("доставка монтаж стартово блокче модел A4, h = 40cm")
    for token in ("стартово", "блокче"):
        assert f"%{token}%" in sql, f"identity token {token!r} missing"
    for token in ("доставка", "монтаж"):
        assert f"%{token}%" not in sql, f"op word {token!r} must not gate"
    # "A4," with the comma stripped still contributes its ILIKE arm via the
    # whole-phrase variant, but must never appear as a standalone %a4,%
    assert "%a4,%" not in sql
    assert "%h%" not in sql  # bare single letters are noise, not filters


def test_spec_only_query_keeps_strict_and() -> None:
    """A query that is ALL specs cannot OR into every diameter row in the base."""
    sql = _compiled("ф200 SN8")
    assert " and " in sql
    for token in ("ф200", "sn8"):
        assert f"%{token}%" in sql, f"spec token {token!r} missing"


def test_comma_glued_token_is_stripped() -> None:
    """"блокче," must filter on "блокче", not the literal "блокче,"."""
    sql = _compiled("монтаж блокче,")
    assert "%блокче,%" not in sql
    assert "%блокче%" in sql


def test_multiword_keeps_whole_phrase_variants() -> None:
    """The contiguous-phrase variant stays OR'd on top (abbreviation phrases)."""
    sql = _compiled("тухлена зидария")
    assert "%тухлена зидария%" in sql  # the literal phrase still matches


# ── dot-fused abbreviation compounds split into their parts ────────────────


def test_query_tokens_split_dot_fused_compounds() -> None:
    """'метал.конструкция' is the corpus's 'метал конструкция'.

    The fused token could never ILIKE-match the stored row
    ('металална конструкция' — measured: the literal token returned 0 of
    254k; the split parts return the row). 'дост.и' splits the same way and
    'и' drops out in _token_roles as a single-letter stopword. Decimal/KSO
    specs split into spec-class pieces that refine ranking without gating.
    """
    assert _query_tokens("метал.конструкция") == ["метал", "конструкция"]
    assert _query_tokens("дост.и монт") == ["дост", "и", "монт"]
    assert _query_tokens("07.910") == ["07", "910"]


def test_dot_fused_token_never_becomes_required_pattern() -> None:
    """The fused literal must not appear as a standalone %token% clause.

    The whole-phrase variant may still carry the raw text inside a longer
    OR'd pattern - that's extra recall, not the required gate. What must
    disappear is the standalone ``%метал.конструкция%`` clause that ANDed
    the search into zero rows.
    """
    sql = _compiled("шапка от метал.конструкция облицована с композитни плочи")
    assert "%метал.конструкция%" not in sql
    for token in ("метал", "конструкция", "шапка"):
        assert f"%{token}%" in sql, f"split token {token!r} missing"


# ── LIKE wildcard escaping ──────────────────────────────────────────────────


def test_like_wildcards_are_escaped_in_predicate() -> None:
    """A literal '%' produces an ESCAPE clause so it does not match everything."""
    sql = _compiled("50%")
    assert "escape" in sql


def test_escape_like_helper_escapes_wildcards() -> None:
    """The escaping helper turns LIKE metacharacters into literals."""
    assert _escape_like("50%") == "50\\%"
    assert _escape_like("a_b") == "a\\_b"
    # The escape character itself is escaped first so it stays literal.
    assert _escape_like("x\\y") == "x\\\\y"
    # A plain term is untouched.
    assert _escape_like("plain") == "plain"


# ── operation words never gate recall ───────────────────────────────────────
# The illness measured on live :25432 (2026-11-03): the bill line
# "Дост.и монт. дюза Magna за вани и SPA - двоен въртящ се поток" returned
# 0 of 254,307 because abbreviated op-words ("дост", "монт") became required
# ILIKE literals while the corpus's own twin ("дюза Magna за вани и SPA -
# двоен въртящ се поток", MAN-MW02ZX0K) names only the object. Op words say
# WHAT IS DONE to the object (deliver/install), not WHAT the object is - the
# catalogue row needn't carry them, so they may never gate.

_OP_WORDED_QUERY = (
    "Дост.и монт. дюза Magna за вани и SPA - двоен въртящ се поток"
)


def test_abbreviated_op_words_do_not_gate_the_object_query() -> None:
    """'Дост.и монт. <object>' ANDs only the object words, never the ops."""
    sql = _compiled(_OP_WORDED_QUERY)
    # The object words still gate - they are what the row must contain.
    for word in ("дюза", "magna", "въртящ", "поток"):
        assert f"%{word}%" in sql, f"object word {word} must remain required"
    # Neither the abbreviations nor their expansions may appear as required
    # clauses - the corpus row carries neither "доставка" nor "монтаж".
    for op in ("дост", "доставка", "монт", "монтаж"):
        assert f"%{op}%" not in sql, f"op word {op} must not gate recall"


def test_op_words_drop_out_of_identity_and_spec_roles() -> None:
    """_token_roles parks op words outside BOTH gating classes."""
    from app.modules.costs.repository import _token_roles

    identity, spec = _token_roles(_query_tokens(_OP_WORDED_QUERY))
    ident_low = {t.lower() for t in identity}
    spec_low = {t.lower() for t in spec}
    parked = {t.lower() for t in _query_tokens(_OP_WORDED_QUERY)} - ident_low - spec_low
    assert "дост" in parked and "монт" in parked
    assert "дюза" in ident_low
    # Full-word ops park too - "полагане на тръба" is the same job as "тръба".
    identity2, _ = _token_roles(_query_tokens("полагане на тръба ф50"))
    assert "полагане" not in identity2
    assert "тръба" in identity2


def test_object_named_op_words_still_gate() -> None:
    """A token that matches ops AND objects keeps gating - съединител,
    грунд, армировка name sellable things, not work done on them."""
    from app.modules.costs.repository import _token_roles

    identity, _spec = _token_roles(_query_tokens("съединител ф32"))
    assert any("съединител" in t for t in identity), identity


def test_pure_op_query_falls_back_to_its_own_words() -> None:
    """'монтаж' alone still searches %монтаж% - non-gating is a filter
    refinement, not a deletion of the only thing the user typed."""
    sql = _compiled("монтаж")
    assert "%монтаж%" in sql


def test_strict_funnel_required_set_excludes_ops_keeps_object() -> None:
    """The browse funnel's required set = identity + spec; ops drop out."""
    from app.modules.costs.repository import _strict_required_tokens

    required = _strict_required_tokens(_OP_WORDED_QUERY)
    lows = {t.lower() for t in required}
    assert "дюза" in lows and "поток" in lows
    assert not ({"дост", "монт", "и", "за", "се"} & lows), lows
    # A pure-op query still searches the word itself.
    assert _strict_required_tokens("монтаж") == ["монтаж"]


# ── spec tokens gate on their spelling family, not exact bytes ─────────────
#
# The strict browse funnel used to ILIKE a spec token verbatim, so
# "5x2,5мм2" matched only rows carrying that exact byte string while the
# corpus spells the same cable "5х2,5мм2" / "5x25mm2" / "5х2.5мм²" -
# measured: the spec word zeroed a query whose rows existed.


def test_spec_gate_pattern_matches_spelling_family() -> None:
    """'5x2,5мм2' matches every byte-spelling of the same spec."""
    from app.modules.costs.repository import _spec_gate_pattern

    rx = re.compile(_spec_gate_pattern("5x2,5мм2"), re.IGNORECASE)
    for spelling in (
        "5x2,5мм2",      # as typed
        "5х2,5мм2",      # Cyrillic х
        "5Х2,5ММ2",      # uppercase Cyrillic
        "5x25mm2",       # Latin mm, no decimal separator
        "5х2.5мм²",      # dot separator + superscript
        "кабел свт 5х2,5мм2 открито",  # inside a real description
    ):
        assert rx.search(spelling), spelling


def test_spec_gate_pattern_still_narrows() -> None:
    """The family gate cannot suddenly match a different spec."""
    from app.modules.costs.repository import _spec_gate_pattern

    rx = re.compile(_spec_gate_pattern("5x2,5мм2"), re.IGNORECASE)
    for wrong in (
        "5x3,5мм2",       # different core count
        "5x2,50мм2",      # the optional separator still needs the token's digits
        "свт кабел",      # no spec at all
    ):
        assert not rx.search(wrong), wrong


def test_spec_gate_pattern_diameter_and_unit() -> None:
    """ф/ø spellings and unit homoglyphs fold the same way."""
    from app.modules.costs.repository import _spec_gate_pattern

    assert re.search(_spec_gate_pattern("ф200"), "тръба Ø200 снипс", re.IGNORECASE)
    assert re.search(_spec_gate_pattern("8м"), "височина 8m", re.IGNORECASE)


def test_range_dash_is_edge_punctuation() -> None:
    """'открито- до 8м' carries a glued range dash - the word is 'открито'."""
    assert _query_tokens("открито- до 8м") == ["открито", "до", "8м"]
    # Interior hyphens are real characters, never edge junk.
    assert _query_tokens("винто-гайка") == ["винто-гайка"]


def test_identity_variants_fold_inflection_family() -> None:
    """'разрушавене' must reach the corpus's 'разрушаване' spellings."""
    from app.modules.costs.repository import _identity_variants

    v = set(_identity_variants("разрушавене"))
    assert "разрушавене" in v          # as typed
    assert "разрушав" in v            # vocabulary stem
    assert "разруш" in v              # family prefix - covers -ане/-ене
    # at least one variant is a substring of every family spelling
    for stored in ("разрушаване", "разрушавене", "разрушени"):
        assert any(x in stored for x in v), stored


def test_identity_variants_still_discriminate() -> None:
    """Short words and short stems stay literal - no %кра% overmatch."""
    from app.modules.costs.repository import _identity_variants

    assert _identity_variants("багер") == ["багер"]
    assert _identity_variants("кран") == ["кран"]
    v = set(_identity_variants("бетонови"))
    assert "бетонов" in v and "бетон" in v
    v = set(_identity_variants("плочници"))
    assert "плочниц" in v and "плочн" in v   # covers плочник, not плочи (lexical)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"\n{len(fns)} synonym-predicate tests passed")
