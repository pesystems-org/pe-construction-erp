# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Unit tests for the CWICR cost-item matcher (T12).

Strategy
--------
We don't spin up a real DB for these tests — the matcher's interesting
logic is the *scoring*, not the SQLAlchemy-side prefilter. We replace
``_load_candidates`` with a pure-Python helper that returns synthetic
:class:`CostItem`-shaped objects via :class:`SimpleNamespace`. That keeps
the suite fast (<1s) and lets us assert exact scoring behaviour.

The semantic-fallback case is exercised by monkeypatching
``_load_sentence_encoder`` to raise the deps-missing sentinel — proves
the matcher swallows the failure and returns lexical results.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.modules.costs import matcher as matcher_mod
from app.modules.costs.matcher import (
    MatchResult,
    _load_sentence_encoder,
    _query_tokens,
    _SemanticDepsMissing,
    match_cwicr_items,
)

# ── Helpers ───────────────────────────────────────────────────────────────


def _mk_item(
    *,
    code: str,
    description: str,
    unit: str = "m3",
    rate: str = "100.0",
    descriptions: dict[str, str] | None = None,
    region: str | None = None,
) -> SimpleNamespace:
    """Build an object that quacks like :class:`CostItem` for the matcher."""
    return SimpleNamespace(
        id=uuid.uuid4(),
        code=code,
        description=description,
        descriptions=descriptions or {},
        unit=unit,
        rate=rate,
        currency="EUR",
        source="cwicr",
        region=region,
        is_active=True,
        classification={},
        components=[],
    )


@pytest.fixture
def stub_candidates(monkeypatch: pytest.MonkeyPatch) -> list[SimpleNamespace]:
    """Replace ``_load_candidates`` with a deterministic in-memory bench.

    Returns the same list the matcher will see, so individual tests can
    poke entries before/after calling the matcher to assert ordering.
    """
    bench: list[SimpleNamespace] = [
        _mk_item(
            code="CWICR-001",
            description="Reinforced concrete wall C30/37, formwork and rebar",
            unit="m3",
            rate="185.00",
            descriptions={"en": "Reinforced concrete wall", "de": "Stahlbetonwand"},
        ),
        _mk_item(
            code="CWICR-002",
            description="Concrete blinding C12/15 under foundations",
            unit="m3",
            rate="95.00",
            descriptions={"en": "Concrete blinding"},
        ),
        _mk_item(
            code="CWICR-003",
            description="Brick wall, 24cm clay brick",
            unit="m2",
            rate="78.00",
            descriptions={"en": "Brick wall 24cm"},
        ),
        _mk_item(
            code="CWICR-004",
            description="Steel rebar BSt 500 S, cut and bent",
            unit="kg",
            rate="1.85",
            descriptions={"de": "Bewehrungsstahl"},
        ),
        _mk_item(
            code="CWICR-005",
            description="Wood formwork for slabs and beams",
            unit="m2",
            rate="42.50",
            descriptions={"en": "Wood formwork"},
        ),
    ]

    async def _fake_load(
        session: Any,
        query: str,
        *,
        region: str | None,
        source: str | None,
        cap: int,
    ) -> list[Any]:
        # Mirror the prefilter behaviour: include items whose description
        # contains any token from the query (case-insensitive).
        toks = [t for t in _query_tokens(query) if len(t) >= 3]
        out = []
        for it in bench:
            if region and it.region != region:
                continue
            haystack = f"{it.description} {it.code}".lower()
            if not toks or any(t in haystack for t in toks):
                out.append(matcher_mod._Candidate(item=it))
        return out[:cap]

    monkeypatch.setattr(matcher_mod, "_load_candidates", _fake_load)
    return bench


# ── _query_tokens (helper coverage) ───────────────────────────────────────


def test_query_tokens_dedups_and_lowercases() -> None:
    out = _query_tokens("Concrete CONCRETE wall")
    assert out == ["concrete", "wall"]


def test_query_tokens_drops_short() -> None:
    # "of" is dropped (<3 chars), "concrete" survives.
    assert _query_tokens("of Concrete") == ["concrete"]


def test_query_tokens_strips_punct() -> None:
    # "37" is only 2 chars and gets filtered (len>=3 rule).
    assert _query_tokens("C30/37 wall, 24cm.") == ["c30", "wall", "24cm"]


def test_query_tokens_emits_adjective_stems() -> None:
    # The BOQ line inflects the material (латексова); the corpus row keeps
    # the noun (латекс). The stem probe makes the ILIKE prefilter reach it.
    out = _query_tokens("Боядисване с латексова боя")
    assert "латексова" in out
    assert "латекс" in out
    assert out.index("латексова") < out.index("латекс")


def test_query_tokens_stem_participles_and_material_adjectives() -> None:
    assert "цимент" in _query_tokens("циментова замазка")
    assert "армир" in _query_tokens("армирана мазилка")


def test_query_tokens_short_stems_refused() -> None:
    # "подова" -> "под" (3 chars) would flood the prefilter; refused.
    out = _query_tokens("подова настилка")
    assert "подова" in out
    assert "под" not in out
    # The head noun DOES emit its >=4-char inflection stem ('основа'->
    # 'основ') so singular/plural corpus spellings recall; the 3-char
    # flood guard above is unaffected.
    assert "основ" in _query_tokens("основа")


# ── Empty / whitespace query ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_empty_query_returns_empty_list(stub_candidates: list[Any]) -> None:
    results = await match_cwicr_items(session=None, query="")
    assert results == []


@pytest.mark.asyncio
async def test_whitespace_query_returns_empty_list(stub_candidates: list[Any]) -> None:
    results = await match_cwicr_items(session=None, query="   \t  ")
    assert results == []


# ── Lexical matching: exact, fuzzy, monotonicity ───────────────────────────


@pytest.mark.asyncio
async def test_exact_phrase_match_ranks_first(stub_candidates: list[Any]) -> None:
    results = await match_cwicr_items(session=None, query="reinforced concrete wall", top_k=5)
    assert results, "matcher must return at least one row"
    assert results[0].code == "CWICR-001"
    # All scores must be valid 0..1 floats.
    for r in results:
        assert 0.0 <= r.score <= 1.0
    assert isinstance(results[0], MatchResult)


@pytest.mark.asyncio
async def test_fuzzy_typo_still_matches(stub_candidates: list[Any]) -> None:
    """A small typo (`reinforcd` → `reinforced`) shouldn't kill the match."""
    results = await match_cwicr_items(session=None, query="reinforcd concrete wall", top_k=3)
    assert results
    # The reinforced-concrete row should still surface in the top 3.
    assert any(r.code == "CWICR-001" for r in results)


@pytest.mark.asyncio
async def test_score_monotonicity(stub_candidates: list[Any]) -> None:
    """Results must come back sorted by score descending."""
    results = await match_cwicr_items(session=None, query="concrete wall formwork", top_k=10)
    assert len(results) >= 2
    scores = [r.score for r in results]
    assert scores == sorted(scores, reverse=True), f"not sorted: {scores}"


# ── Bonuses: unit, lang ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unit_match_bonus_lifts_correct_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two equally-scoring rows; the one with the requested unit must win.

    We construct twins that differ ONLY in the unit so the additive
    unit-match bonus is the deciding factor.
    """
    # Description has extra qualifiers so the token_set_ratio is < 1.0,
    # leaving room for the unit bonus to break ties.
    twin_m3 = _mk_item(code="TWIN-M3", description="Brick wall 24cm clay reinforced", unit="m3")
    twin_m2 = _mk_item(code="TWIN-M2", description="Brick wall 24cm clay reinforced", unit="m2")

    async def _fake_load(*_a: Any, **_kw: Any) -> list[Any]:
        return [matcher_mod._Candidate(item=twin_m3), matcher_mod._Candidate(item=twin_m2)]

    monkeypatch.setattr(matcher_mod, "_load_candidates", _fake_load)

    # Slightly imperfect query so token_set_ratio is < 1.0 and the unit
    # bonus has headroom to break the tie.
    res_m3 = await match_cwicr_items(session=None, query="brik wall", unit="m3", top_k=2)
    res_m2 = await match_cwicr_items(session=None, query="brik wall", unit="m2", top_k=2)

    assert res_m3
    assert res_m2
    assert res_m3[0].unit == "m3"
    assert res_m2[0].unit == "m2"


@pytest.mark.asyncio
async def test_lang_match_bonus_applies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items with a localized description in ``lang`` get an additive bonus."""
    # Two equally-scoring twins with descriptions verbose enough to keep
    # the token_set_ratio below 1.0, leaving headroom for the lang bonus.
    de_item = _mk_item(
        code="LANG-DE",
        description="Reinforced concrete wall, 24cm thickness, with rebar and formwork",
        descriptions={
            "en": "Reinforced concrete wall, 24cm",
            "de": "Stahlbetonwand 24cm",
        },
    )
    en_only = _mk_item(
        code="LANG-EN",
        rate="99.0",  # distinct rate: identical (desc,unit,rate) rows dedupe
        description="Reinforced concrete wall, 24cm thickness, with rebar and formwork",
        descriptions={"en": "Reinforced concrete wall, 24cm"},
    )

    async def _fake_load(*_a: Any, **_kw: Any) -> list[Any]:
        return [matcher_mod._Candidate(item=en_only), matcher_mod._Candidate(item=de_item)]

    monkeypatch.setattr(matcher_mod, "_load_candidates", _fake_load)

    # Slightly imperfect query so token_set_ratio is < 1.0 — leaves
    # headroom for the lang bonus to lift the score visibly.
    res_with = await match_cwicr_items(session=None, query="concrte wall", lang="de", top_k=2)
    res_without = await match_cwicr_items(session=None, query="concrte wall", top_k=2)
    assert res_with
    assert res_without

    de_score_with = next(r.score for r in res_with if r.code == "LANG-DE")
    de_score_without = next(r.score for r in res_without if r.code == "LANG-DE")
    en_score_with = next(r.score for r in res_with if r.code == "LANG-EN")

    # The bonus must push the de-localized item's score above its no-bonus score
    # AND above the english-only twin (same description, no bonus).
    assert de_score_with > de_score_without
    assert de_score_with > en_score_with


@pytest.mark.asyncio
async def test_unit_bonus_does_not_exceed_one(stub_candidates: list[Any]) -> None:
    """Final score must always stay clamped to 1.0 even with bonus stacking."""
    results = await match_cwicr_items(
        session=None,
        query="reinforced concrete wall C30/37",
        unit="m3",
        lang="en",
        top_k=3,
    )
    assert results
    assert results[0].score <= 1.0


# ── top_k respect ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_top_k_respected(stub_candidates: list[Any]) -> None:
    results = await match_cwicr_items(session=None, query="concrete wall formwork rebar", top_k=2)
    assert len(results) <= 2


@pytest.mark.asyncio
async def test_top_k_clamped_to_max(stub_candidates: list[Any]) -> None:
    """Asking for top_k > 50 must be silently clamped, not crash."""
    results = await match_cwicr_items(session=None, query="wall", top_k=10_000)
    # We only have 5 stubbed rows; we just need to confirm it didn't blow up.
    assert len(results) <= 50


# ── Semantic deps missing → graceful fallback ─────────────────────────────


@pytest.mark.asyncio
async def test_semantic_deps_missing_falls_back_to_lexical(
    stub_candidates: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When sentence_transformers isn't installed, mode=hybrid → lexical only."""

    def _raise_missing() -> Any:
        raise _SemanticDepsMissing("sentence_transformers unavailable: mocked")

    monkeypatch.setattr(matcher_mod, "_load_sentence_encoder", _raise_missing)

    # Reset the global one-shot warning so we can assert it fires.
    monkeypatch.setattr(matcher_mod, "_warned_missing_semantic_deps", False)

    results = await match_cwicr_items(session=None, query="concrete wall", mode="hybrid", top_k=3)
    assert results, "matcher must NOT return empty when semantic fails"
    # Every result must be marked as the lexical channel.
    assert all(r.source == "lexical" for r in results)


@pytest.mark.asyncio
async def test_semantic_only_mode_falls_back_when_deps_missing(
    stub_candidates: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """mode='semantic' + missing deps must still return *something* lexical."""
    monkeypatch.setattr(
        matcher_mod,
        "_load_sentence_encoder",
        lambda: (_ for _ in ()).throw(_SemanticDepsMissing("mocked")),
    )
    monkeypatch.setattr(matcher_mod, "_warned_missing_semantic_deps", False)

    results = await match_cwicr_items(session=None, query="concrete wall", mode="semantic", top_k=3)
    assert results
    assert all(r.source == "lexical" for r in results)


# ── Semantic available (mocked encoder) ───────────────────────────────────


@pytest.mark.asyncio
async def test_semantic_mode_uses_encoder_when_available(
    stub_candidates: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a deterministic mocked encoder, semantic scores influence rank."""

    def _fake_encoder(texts: list[str]) -> list[list[float]]:
        # Hard-coded deterministic embeddings: each text gets a vector
        # whose first dim is "similarity to concrete wall". We make the
        # first candidate the closest.
        out = []
        for t in texts:
            t_low = t.lower()
            # query embedding is just a fixed vector
            if "reinforced" in t_low and "concrete" in t_low:
                out.append([1.0, 0.0, 0.0])
            elif "concrete" in t_low:
                out.append([0.9, 0.1, 0.0])
            elif "brick" in t_low:
                out.append([0.5, 0.0, 0.0])
            else:
                out.append([0.1, 0.1, 0.1])
        return out

    monkeypatch.setattr(matcher_mod, "_load_sentence_encoder", lambda: _fake_encoder)

    results = await match_cwicr_items(session=None, query="reinforced concrete", mode="semantic", top_k=3)
    assert results
    assert results[0].source == "semantic"
    # The reinforced-concrete row should win.
    assert results[0].code == "CWICR-001"


# ── MatchResult shape ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_match_result_shape_is_serialisable(
    stub_candidates: list[Any],
) -> None:
    results = await match_cwicr_items(session=None, query="concrete wall", top_k=1)
    assert results
    payload = results[0].model_dump()
    # Must contain every documented field.
    for key in (
        "cost_item_id",
        "code",
        "description",
        "unit",
        "unit_rate",
        "currency",
        "score",
        "source",
    ):
        assert key in payload, f"missing key: {key}"
    # Score range is part of the public contract.
    assert 0.0 <= payload["score"] <= 1.0


@pytest.mark.asyncio
async def test_unparseable_rate_does_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CostItem with a non-numeric `rate` string must still produce a result."""
    bad = _mk_item(code="BAD-001", description="weird rate", rate="N/A")

    async def _fake_load(*_a: Any, **_kw: Any) -> list[Any]:
        return [matcher_mod._Candidate(item=bad)]

    monkeypatch.setattr(matcher_mod, "_load_candidates", _fake_load)

    results = await match_cwicr_items(session=None, query="weird rate", top_k=1)
    assert results
    assert results[0].unit_rate == 0.0  # documented fallback


# ── _load_sentence_encoder path coverage ──────────────────────────────────


def test_load_sentence_encoder_uses_app_core_vector(monkeypatch: pytest.MonkeyPatch) -> None:
    """If app.core.vector.encode_texts exists, _load_sentence_encoder uses it."""
    fake_module = SimpleNamespace(encode_texts=lambda texts: [[0.0]] * len(texts))
    monkeypatch.setitem(sys.modules, "app.core.vector", fake_module)
    enc = _load_sentence_encoder()
    assert callable(enc)
    assert enc(["a"]) == [[0.0]]


def test_load_sentence_encoder_raises_when_deps_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No encode_texts AND no sentence_transformers → _SemanticDepsMissing."""
    # Force app.core.vector to NOT expose encode_texts.
    fake_vector = SimpleNamespace()  # no encode_texts attr
    monkeypatch.setitem(sys.modules, "app.core.vector", fake_vector)

    # Mask sentence_transformers if it happens to be installed in CI.
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)

    with pytest.raises(_SemanticDepsMissing):
        _load_sentence_encoder()


# ── Spec agreement ────────────────────────────────────────────────────────
# token_set_ratio treats "EPS 5 см" vs "EPS 10 см" as near-identical, so a
# wrong-size sibling used to outrank the spec-correct row. The spec factor
# lifts declared-same-value candidates and demotes declared-different ones.


def _one_row_bench(monkeypatch: pytest.MonkeyPatch, *items: SimpleNamespace) -> None:
    async def _fake_load(*_a: Any, **_kw: Any) -> list[Any]:
        return [matcher_mod._Candidate(item=it) for it in items]

    monkeypatch.setattr(matcher_mod, "_load_candidates", _fake_load)


def test_spec_map_extracts_common_formats() -> None:
    """Thickness, diameter, section, dims and classes all parse to spec classes."""
    assert matcher_mod._spec_map("топлоизолация EPS 10 см") == {"len": {"100.0"}}
    assert matcher_mod._spec_map("тръба PVC Ф110") == {"dia": {"110"}}
    assert matcher_mod._spec_map("гофрирана тръба Ø29mm") == {"dia": {"29"}}
    sect = matcher_mod._spec_map("кабел СВТ 5x10mm2")
    assert sect["sect"] == {"5x10mm2"}
    assert sect["dim2"] == {"5x10"}  # NxM core also lands in dim2
    assert matcher_mod._spec_map("панел 60x60-42W")["dim2"] == {"60x60"}
    assert matcher_mod._spec_map("бетон C30/37") == {"cclass": {"30/37"}}


def test_spec_map_normalises_length_units() -> None:
    """10 см and 100mm are the SAME declared value."""
    assert matcher_mod._spec_map("изолация 10 см")["len"] == {"100.0"}
    assert matcher_mod._spec_map("изолация 100mm")["len"] == {"100.0"}
    assert matcher_mod._spec_map("изолация 0.1 м")["len"] == {"100.0"}


def test_spec_map_ignores_plain_numbers_and_months() -> None:
    """Bare counts and 'месеца'/'мин' must not mint phantom specs."""
    assert matcher_mod._spec_map("доставка 3 бр. материали") == {}
    assert matcher_mod._spec_map("срок 10 месеца") == {}
    assert matcher_mod._spec_map("почистване 5 мин") == {}
    # 'височина 2 м 5 см' - the м is a unit, not mortar class M5.
    assert "mclass" not in matcher_mod._spec_map("височина 2 м 5 см")


@pytest.mark.asyncio
async def test_spec_exact_outranks_wrong_spec_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EPS 10см query: the 10см row must beat the 5см sibling."""
    right = _mk_item(
        code="EPS-10", unit="m2", rate="32.50",
        description="Доставка и полагане на топлоизолация EPS 10 см",
    )
    wrong = _mk_item(
        code="EPS-5", unit="m2", rate="21.00",
        description="Доставка и полагане на топлоизолация EPS 5 см",
    )
    generic = _mk_item(
        code="EPS-GEN", unit="m2", rate="28.75",
        description="Доставка и полагане на топлоизолация EPS",
    )
    _one_row_bench(monkeypatch, wrong, generic, right)

    results = await match_cwicr_items(
        session=None, query="Полагане на топлоизолация EPS 10 см", unit="m2", top_k=3
    )
    assert [r.code for r in results] == ["EPS-10", "EPS-GEN", "EPS-5"]
    by_code = {r.code: r for r in results}
    assert by_code["EPS-10"].spec_verdict == "match"
    assert by_code["EPS-5"].spec_verdict == "conflict"
    assert by_code["EPS-GEN"].spec_verdict == ""


@pytest.mark.asyncio
async def test_spec_conflict_demotes_but_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wrong-spec row stays in the list (advisory) but loses to generic."""
    generic = _mk_item(
        code="GEN", unit="бр.", rate="8.50",
        description="Доставка и монтаж на ревизионен отвор PVC",
    )
    wrong_dia = _mk_item(
        code="DIA-160", unit="бр.", rate="12.90",
        description="Доставка и монтаж на ревизионен отвор PVC Ф160",
    )
    _one_row_bench(monkeypatch, wrong_dia, generic)

    results = await match_cwicr_items(
        session=None, query="Доставка и монтаж на ревизионен отвор PVC Ф110", top_k=2
    )
    assert len(results) == 2
    assert results[0].code == "GEN"
    assert results[1].spec_verdict == "conflict"


@pytest.mark.asyncio
async def test_spec_cannot_rescue_irrelevant_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spec match on a lexically unrelated row must not outrank the topic row."""
    topic = _mk_item(
        code="WALL-25", unit="m2",
        description="Направа на тухлена зидария с дебелина 25 см",
    )
    alien = _mk_item(
        code="SLAB-25", unit="m2",
        description="Полагане на павета гранитни 25 см дебели",
    )
    _one_row_bench(monkeypatch, alien, topic)

    results = await match_cwicr_items(
        session=None, query="тухлена зидария дебелина 25 см", unit="m2", top_k=2
    )
    assert results[0].code == "WALL-25"


@pytest.mark.asyncio
async def test_spec_no_query_specs_neutral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the query declares no spec, factor is 1.0 and verdict empty."""
    item = _mk_item(code="PLAIN", unit="m2", description="Мазилка вароциментова")
    _one_row_bench(monkeypatch, item)

    results = await match_cwicr_items(session=None, query="мазилка вароциментова", top_k=1)
    assert results[0].spec_verdict == ""


def test_spec_factor_semantics() -> None:
    f, v = matcher_mod._spec_factor({"len": {"100.0"}}, {"len": {"100.0"}})
    assert f > 1.0 and v == "match"
    f, v = matcher_mod._spec_factor({"len": {"100.0"}}, {"len": {"50.0"}})
    assert f < 1.0 and v == "conflict"
    f, v = matcher_mod._spec_factor({"len": {"100.0"}}, {})
    assert f == 1.0 and v == ""
    # Candidate extra specs on classes the query never named: no penalty.
    f, v = matcher_mod._spec_factor({"len": {"100.0"}}, {"len": {"100.0"}, "watt": {"42"}})
    assert f > 1.0 and v == "match"


# ── Canonization + median (PRICING DOCTRINE §3a) ───────────────────────────
# Only canonized candidates (score>=0.8, spec-true, unit-convertible, rated)
# feed the line's median - raw recall never mints a price.


def test_canonized_median_uses_only_verified_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        a = _mk_item(code="A", unit="m2", description="Полагане на гранитогрес", rate="10")
        b = _mk_item(code="B", unit="m2", description="Полагане на гранитогрес", rate="12")
        c = _mk_item(code="C", unit="m2", description="Полагане на гранитогрес", rate="14")
        # wrong-spec sibling: strong lexical score, must NOT enter the median
        bad = _mk_item(
            code="BAD", unit="m2", rate="500",
            description="Полагане на гранитогрес 60x120",
        )
        _one_row_bench(monkeypatch, a, b, c, bad)
        results = await match_cwicr_items(
            session=None, query="гранитогрес 60x60", unit="m2", top_k=4
        )
        return results

    results = asyncio.run(_run())
    canon = [r.code for r in results if r.canonized]
    assert "BAD" not in canon
    assert set(canon) == {"A", "B", "C"}
    med = matcher_mod.canonized_median(results)
    assert med["n_canonized"] == 3
    assert med["median"] == 12.0  # median of 10/12/14, 500 excluded


def test_canonized_median_prefers_fresh_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        now = datetime.now(timezone.utc)
        f1 = _mk_item(code="F1", unit="m2", description="Полагане на гранитогрес", rate="10")
        f2 = _mk_item(code="F2", unit="m2", description="Полагане на гранитогрес", rate="14")
        old = _mk_item(code="OLD", unit="m2", description="Полагане на гранитогрес", rate="100")
        f1.price_as_of = now
        f2.price_as_of = now
        old.price_as_of = now - timedelta(days=400)
        _one_row_bench(monkeypatch, f1, f2, old)
        return await match_cwicr_items(
            session=None, query="гранитогрес", unit="m2", top_k=3
        )

    results = asyncio.run(_run())
    med = matcher_mod.canonized_median(results)
    # stale row falls out of the pool: 2 fresh voters {10, 14} -> dice picks one of (10.0, 14.0), never stale 100.0
    assert med["median"] in (10.0, 14.0)
    assert med["n_fresh"] == 2
    assert med["stale"] is False


def test_canonized_median_none_when_nothing_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        # weak scores (<0.8) -> nothing canonized -> median stays None
        alien = _mk_item(code="WEAK", unit="m2", description="Съвсем друга дейност", rate="7")
        _one_row_bench(monkeypatch, alien)
        return await match_cwicr_items(
            session=None, query="гранитогрес подова настилка", unit="m2", top_k=3
        )

    results = asyncio.run(_run())
    med = matcher_mod.canonized_median(results)
    assert med["median"] is None
    assert med["n_canonized"] == 0


def test_canonized_median_converts_bgn_through_the_peg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """39.1166 BGN == 26.00 EUR by the legacy-BGN evidence rule (/1.95583 *1.3, F25) - the median must
    convert member rates into the bill currency before averaging, or a
    BGN row competes as if it were ~2x more expensive than it is."""

    async def _run() -> None:
        eur = _mk_item(code="E1", unit="m2", description="Полагане на гранитогрес", rate="26")
        bgn = _mk_item(code="B1", unit="m2", description="Полагане на гранитогрес", rate="39.1166")
        bgn.currency = "BGN"
        _one_row_bench(monkeypatch, eur, bgn)
        return await match_cwicr_items(
            session=None, query="гранитогрес", unit="m2", top_k=2
        )

    results = asyncio.run(_run())
    med = matcher_mod.canonized_median(results, currency="EUR")
    assert med["median"] == 26.0
    assert med["n_excluded_currency"] == 0
    assert med["currency"] == "EUR"


def test_canonized_median_excludes_unprovable_currency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A USD row cannot be proven against an EUR bill - it drops out of the
    pool rather than contaminating the median with a guessed FX."""

    async def _run() -> None:
        eur1 = _mk_item(code="E1", unit="m2", description="Полагане на гранитогрес", rate="20")
        eur2 = _mk_item(code="E2", unit="m2", description="Полагане на гранитогрес", rate="22")
        usd = _mk_item(code="U1", unit="m2", description="Полагане на гранитогрес", rate="999")
        usd.currency = "USD"
        _one_row_bench(monkeypatch, eur1, eur2, usd)
        return await match_cwicr_items(
            session=None, query="гранитогрес", unit="m2", top_k=3
        )

    results = asyncio.run(_run())
    med = matcher_mod.canonized_median(results, currency="EUR")
    assert med["median"] in (20.0, 22.0)
    assert med["n_canonized"] == 3
    assert med["n_excluded_currency"] == 1
    assert "U1" not in med["codes"]


def test_spec_map_diameter_emptyset_glyph() -> None:
    """∅ (empty-set, U+2205) is a diameter glyph - CAD exports paste it."""
    assert matcher_mod._spec_map("тръба PP-R ∅25") == {"dia": {"25"}}
    assert matcher_mod._spec_map("тръба Ø 50") == {"dia": {"50"}}


def test_query_tokens_diameter_variants() -> None:
    """∅/ø/ф spell one diameter; recall emits every corpus spelling."""
    out = _query_tokens("тръба PP-R ∅25 за вода")
    for v in ("ф25", "ф 25", "ø25", "ø 25", "∅25"):
        assert v in out, v


def test_query_tokens_hyphen_collapse() -> None:
    """PP-R splits under \w into dead fragments; emit verbatim + collapsed."""
    out = _query_tokens("тръба PP-R за вода")
    assert "pp-r" in out
    assert "ppr" in out


def test_query_tokens_head_stem_emitted() -> None:
    """'скоби' emits 'скоб' so скоба/скоби/скобите rows all recall."""
    out = _query_tokens("скоби за водосточни тръби ф100")
    assert "скоб" in out


def test_head_noun_demotes_wrong_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'скоби за водосточни тръби ф100' prices clamps, not the pipes."""

    async def _run() -> None:
        clamp = _mk_item(
            code="CLAMP", unit="бр", rate="2.20",
            description="СКОБА ТРЪБА PVC Classic 120mm",
        )
        pipe = _mk_item(
            code="PIPE", unit="м", rate="15.85",
            description="Доставка и монтаж водосточни тръби поцинкована до Ф100",
        )
        _one_row_bench(monkeypatch, pipe, clamp)
        return await match_cwicr_items(
            session=None, query="скоби за водосточни тръби ф100", unit="бр", top_k=2
        )

    results = asyncio.run(_run())
    assert results[0].code == "CLAMP"
    pipe_row = next(r for r in results if r.code == "PIPE")
    clamp_row = next(r for r in results if r.code == "CLAMP")
    assert pipe_row.score < clamp_row.score
    # a wrong-object row must stay below the canon floor
    assert not pipe_row.canonized


def test_material_only_prefers_material_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scope-free line (бр., no work verb) prefers a material row over
    a доставка+монтаж composite of the same object."""

    async def _run() -> None:
        bare = _mk_item(code="BARE", unit="бр", rate="5", description="Скоба тръба ф100")
        comp = _mk_item(
            code="COMP", unit="бр", rate="9",
            description="Доставка и монтаж скоба тръба ф100",
        )
        _one_row_bench(monkeypatch, comp, bare)
        return await match_cwicr_items(
            session=None, query="скоба тръба ф100", unit="бр", top_k=2
        )

    results = asyncio.run(_run())
    assert results[0].code == "BARE"


def test_spec_map_ip_rating() -> None:
    """IP21/IP44 is a price-bearing spec class on fixtures."""
    assert matcher_mod._spec_map("контакт Шуко 16А IP21")["ip"] == {"21"}
    assert matcher_mod._spec_map("ключ IP44")["ip"] == {"44"}


def test_spec_map_ip_conflict_demotes_wrong_rating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        ip21 = _mk_item(code="IP21", unit="бр", rate="8",
                        description="Доставка и монтаж контакт Шуко 16А IP21")
        ip44 = _mk_item(code="IP44", unit="бр", rate="9",
                        description="Доставка и монтаж контакт Шуко 16А IP44")
        _one_row_bench(monkeypatch, ip44, ip21)
        return await match_cwicr_items(
            session=None, query="контакт Шуко 16А IP21", unit="бр", top_k=2
        )

    results = asyncio.run(_run())
    assert results[0].code == "IP21"
    assert next(r for r in results if r.code == "IP44").spec_verdict == "conflict"


def test_normalized_variant_deduped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The feed's '…-0285n' normalized sibling counts once, not twice."""
    async def _run() -> None:
        base = _mk_item(
            code="TND-1-0285", unit="бр", rate="7.5",
            description="Доставка и монтаж на контакт Шуко 16А - IP21",
        )
        variant = _mk_item(
            code="TND-1-0285n", unit="бр", rate="7.5",
            description="Доставка монтаж контакт Шуко 16А - IP21",
        )
        other = _mk_item(
            code="TND-2-0044", unit="бр", rate="8",
            description="Доставка и монтаж контакт Шуко 16А IP21 скрит",
        )
        _one_row_bench(monkeypatch, variant, base, other)
        return await match_cwicr_items(
            session=None, query="контакт Шуко 16А IP21", unit="бр", top_k=3
        )

    results = asyncio.run(_run())
    codes = [r.code for r in results]
    assert "TND-1-0285n" not in codes or "TND-1-0285" not in codes
    assert len(codes) == 2


def test_price_echo_deduped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same rate+unit restated with qualifier variants counts ONCE.

    '72-часова проба на инсталация' and '…на климатична инсталация' at
    the identical 242.00 бр. are one price observation restated - the
    pool must not spend four of ten slots on it.
    """
    async def _run() -> None:
        rows = [
            _mk_item(
                code="CONF-A", unit="бр", rate="242.00",
                description="72-часова проба на инсталация",
            ),
            _mk_item(
                code="CONF-B", unit="бр", rate="242.00",
                description="72-часова проба инсталация",
            ),
            _mk_item(
                code="CONF-C", unit="бр", rate="242.00",
                description="72-часова проба на климатична инсталация",
            ),
            _mk_item(
                code="CONF-D", unit="бр", rate="242.00",
                description="72-часова проба на вентилационна инсталация",
            ),
            # Same wording, DIFFERENT price -> a different observation.
            _mk_item(
                code="SEED-X", unit="бр.", rate="388.07",
                description="Единична 72 часова проба",
            ),
            # Same price but a genuinely different thing.
            _mk_item(
                code="SEED-Y", unit="бр.", rate="242.00",
                description="Замяна на смесителна батерия",
            ),
        ]
        _one_row_bench(monkeypatch, *rows)
        return await match_cwicr_items(
            session=None, query="72 часова проба", unit="бр", top_k=10
        )

    results = asyncio.run(_run())
    codes = [r.code for r in results]
    # The four 242.00 проба echoes collapse to a single survivor.
    kept_242 = [c for c in codes if c.startswith("CONF-")]
    assert len(kept_242) == 1
    # Different price and different content both survive.
    assert "SEED-X" in codes and "SEED-Y" in codes
    assert len(codes) == 3


def test_desc_tokens_cut_wrapup_tail() -> None:
    """The fixed 'натоварване…депо за отпадъци' tail is not object evidence."""
    line = (
        "ДЕМОНТАЖ НА СЪЩЕСТВУВАЩИ ОГРАНИЧИТЕЛНИ СИСТЕМИ ЗА ПЪТНА ЧАСТ, "
        "ВКЛ. НАТОВАРВАНЕ, ТРАНСПОРТИРАНЕ, РАЗТОВАРВАНЕ И СКЛАДИРАНЕ НА "
        "МАТЕРИАЛИТЕ НА РЕГЛАМЕНТИРАНО ДЕПО ЗА СТРОИТЕЛНИ ОТПАДЪЦИ"
    )
    objs = matcher_mod._object_stems(line)
    assert "ограничителн" in objs or any(o.startswith("ограничител") for o in objs)
    assert any(o.startswith("систем") for o in objs)
    # The tail's cargo must never enter the fingerprint.
    assert not any(o.startswith("отпад") for o in objs)
    assert "депо" not in objs
    # But a line whose object IS transport keeps it (marker at index 0).
    keep = matcher_mod._object_stems("ИЗВОЗВАНЕ НА СТРОИТЕЛНИ ОТПАДЪЦИ")
    assert any(o.startswith("отпад") for o in keep)


def test_object_miss_demotes_tail_only_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Депо/отпадъци rows must not lead a ограничителни-системи line."""
    line = (
        "ДЕМОНТАЖ НА СЪЩЕСТВУВАЩИ ОГРАНИЧИТЕЛНИ СИСТЕМИ ЗА ПЪТНА ЧАСТ, "
        "ВКЛ. НАТОВАРВАНЕ, ТРАНСПОРТИРАНЕ, РАЗТОВАРВАНЕ И СКЛАДИРАНЕ НА "
        "МАТЕРИАЛИТЕ НА РЕГЛАМЕНТИРАНО ДЕПО ЗА СТРОИТЕЛНИ ОТПАДЪЦИ"
    )

    async def _run() -> None:
        junk = _mk_item(
            code="DEPO", unit="м", rate="9.0",
            description="ТАКСА ДЕПО СТРОИТЕЛНИ ОТПАДЪЦИ",
        )
        tail_twin = _mk_item(
            code="TAIL", unit="м", rate="12.0",
            description="Разрушаване на съществуващи бетонови бордюри, "
            "включително натоварване, транспортиране, разтоварване и "
            "складиране на материалите на регламентирано депо",
        )
        real = _mk_item(
            code="REAL", unit="м", rate="11.0",
            description="Демонтаж на метални ограничителни системи - парапети",
        )
        _one_row_bench(monkeypatch, junk, tail_twin, real)
        return await match_cwicr_items(
            session=None, query=line, unit="м", top_k=3
        )

    results = asyncio.run(_run())
    by_code = {r.code: r for r in results}
    assert by_code["REAL"].score > by_code["DEPO"].score
    assert by_code["REAL"].score > by_code["TAIL"].score
    # No shared object stem → below the canon floor on a demolition line.
    assert not by_code["DEPO"].canonized
    assert not by_code["TAIL"].canonized
