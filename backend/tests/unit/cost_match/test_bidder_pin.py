"""Company pin - pricing a line from ONE bidder's own tender offers.

Three contracts live here:

* identity - who bid a row is proven at row level or offer-document level,
  never guessed from the tender it sits in;
* the index seats that identity on every row (and refuses a cache baked
  before it existed);
* the matcher's pin narrows WHO may vote, never what the work is - a
  company that never priced the work leaves the line unresolved.
"""

from __future__ import annotations

import pickle
from decimal import Decimal

import pytest

from app.modules.cost_match import bidders, v2_adapter
from app.modules.cost_match.bidders import bidder_census, bidder_key, resolve_bidder
from app.modules.cost_match.index import CorpusRow, SignatureIndex
from app.modules.cost_match.match import match_line
from app.modules.cost_match.sign import sign

PIPE = "Доставка и монтаж на PVC тръба ф110"
VALVE = "Доставка и монтаж на спирателен кран ф50"


def _row(ref: str, text: str, unit: str, rate: str, bidder: str | None) -> CorpusRow:
    return CorpusRow(
        ref=ref,
        sig=sign(text, unit),
        rate=Decimal(rate),
        # ``catalog_id`` is part of the row-meta schema since audit phase 3
        # (a shared market row carries None); a pickle without it is stale.
        meta={"unit": unit, "text": text, "item_id": ref, "currency": "EUR",
              "source": "won_or_filed_tender", "bidder": bidder, "catalog_id": None},
    )


@pytest.fixture
def index() -> SignatureIndex:
    idx = SignatureIndex()
    for row in (
        _row("A-1", PIPE, "м", "10", "АЛФА СТРОЙ ЕООД"),
        _row("B-1", PIPE, "м", "30", "БЕТА АД"),
        _row("B-2", PIPE, "м", "32", '"БЕТА" АД'),
        _row("M-1", PIPE, "м", "31", None),
        _row("G-1", VALVE, "бр", "40", "ГАМА ООД"),
    ):
        idx.add(row)
    return idx


@pytest.fixture
def participation(monkeypatch):
    """Offer documents / offer ids the resolver may prove a bidder from."""
    docs = {"56649575": "РАЙКОМЕРС ЕАД", "58388298": "СТРОЙ ДОМ 79 БГ ЕООД"}
    offers = {"2734423": "ТЕРМАЛ ИНЖЕНЕРИНГ ООД"}
    monkeypatch.setattr(bidders, "_participation", lambda: (docs, offers))


# ── identity ───────────────────────────────────────────────────────────


def test_bidder_key_folds_spelling_noise_not_legal_identity():
    assert bidder_key('"БУЛКОМ СТРОЙ" ДЗЗД') == bidder_key("Булком  Строй ДЗЗД")
    assert bidder_key("ХИДРОСТРОЙ - БГ 63 ЕООД") == bidder_key("Хидрострой-БГ 63 ЕООД")
    assert bidder_key("„СМАРТ КОНСТРУКШЪН ГРУП“ДЗЗД") == bidder_key('"СМАРТ КОНСТРУКШЪН ГРУП" ДЗЗД')
    # Different legal entities sharing a stem stay different companies.
    assert bidder_key("ХИДРОСТРОЙ АД") != bidder_key("ХИДРОСТРОЙ - БГ 63 ЕООД")
    assert bidder_key("ХИДРОСТРОЙ АД") != bidder_key("ХИДРОСТРОЙ ООД")
    assert bidder_key(None) == "" and bidder_key("  ") == ""
    assert bidder_key(bidder_key("ДЗЗД „МГ ЕИВ-КОНЦЕПТ“")) == bidder_key("ДЗЗД „МГ ЕИВ-КОНЦЕПТ“")


def test_row_level_bidder_wins(participation):
    meta = {"source_record": {"bidder": " Б ЕООД ", "offer_id": "56649575"},
            "origin_ref": "56649575__КСС(56047120).xls"}
    assert resolve_bidder(meta) == "Б ЕООД"


def test_origin_note_names_the_offer(participation):
    meta = {"origin_ref": "eop:458405:offer:53653283",
            "origin_note": "Tender 458405 'Ремонт на улица' — offer СТРОИТЕЛ ООД, bid 428207.32"}
    assert resolve_bidder(meta) == "СТРОИТЕЛ ООД"


def test_offer_document_id_proves_the_bidder(participation):
    # ``<doc_id>__name(<file_id>).xls`` - the leading number is the offer document.
    assert resolve_bidder({"origin_ref": "56649575__Количествена сметка(56047120).xls"}) == "РАЙКОМЕРС ЕАД"
    # ``<tender>__<doc_id>__name`` and ``T<tender>_<doc_id>_name`` anchor the same way.
    assert resolve_bidder(
        {"origin_note": "605188__58388298__analizi Sevlievo__58337033_.xls"}
    ) == "СТРОЙ ДОМ 79 БГ ЕООД"
    assert resolve_bidder(
        {"source_record": {"doc": "T605188_58388298_КСС(58762991).xlsx"}}
    ) == "СТРОЙ ДОМ 79 БГ ЕООД"
    # asyncpg hands json columns over as text.
    assert resolve_bidder(
        {"source_record": '{"doc": "56649575__file(56047120).xls"}'}
    ) == "РАЙКОМЕРС ЕАД"


def test_of_marker_is_the_offer_id(participation):
    meta = {"origin_ref": "00774-2026-0043_Цена_(OF2734423)__КСС ОБРАЗЕЦ_53630706_.xls"}
    assert resolve_bidder(meta) == "ТЕРМАЛ ИНЖЕНЕРИНГ ООД"


def test_a_tender_is_not_a_bidder(participation):
    """A row that proves only WHICH TENDER it came from names no company:
    several firms bid one tender, and picking any of them is a fabrication."""
    assert resolve_bidder({"origin_ref": "605188_2026-02-04__1.xlsx"}) is None
    assert resolve_bidder({"origin_ref": "T605188_Цена__КСС.xlsx"}) is None
    # A file id in brackets is the buyer's template, shared by every bidder.
    assert resolve_bidder({"origin_ref": "КСС ОБРАЗЕЦ(56649575).xls"}) is None
    assert resolve_bidder({}) is None and resolve_bidder(None) is None


def test_census_counts_rows_per_company(index):
    census = bidder_census(index.rows())
    assert [(c["name"], c["rows"]) for c in census] == [
        ("БЕТА АД", 2), ("АЛФА СТРОЙ ЕООД", 1), ("ГАМА ООД", 1),
    ]
    assert census[0]["key"] == bidder_key("БЕТА АД")


# ── the index seats the identity ───────────────────────────────────────


def test_corpus_row_seats_the_bidder(participation):
    row = v2_adapter._row_to_corpus_row({
        "id": "i-1", "code": "HRV-1", "description": PIPE, "unit": "м", "rate": "12.5",
        "currency": "EUR", "source": "won_or_filed_tender",
        "source_record": '{"doc": "56649575__КСС(56047120).xls"}',
        "origin_ref": "56649575__КСС(56047120).xls", "origin_note": None,
    })
    assert row.meta["bidder"] == "РАЙКОМЕРС ЕАД"
    blended = v2_adapter._row_to_corpus_row({
        "id": "i-2", "code": "MPG-1", "description": PIPE, "unit": "м", "rate": "12.5",
        "currency": "EUR", "source": "eop_median_v1",
    })
    assert "bidder" in blended.meta and blended.meta["bidder"] is None


def test_a_cache_baked_before_the_bidder_seat_is_stale(tmp_path, index):
    rows = index.rows()
    fresh = tmp_path / "fresh.pkl"
    fresh.write_bytes(pickle.dumps(rows))
    assert len(v2_adapter._load_pickle(fresh)) == len(rows)

    for row in rows:
        row.meta.pop("bidder")
    old = tmp_path / "old.pkl"
    old.write_bytes(pickle.dumps(rows))
    # No row may silently lose its company: the whole cache reads stale.
    assert v2_adapter._load_pickle(old) is None


def test_a_registered_row_keeps_the_cache_schema():
    v2_adapter.reset()
    try:
        v2_adapter.register("OPR-1", PIPE, "м", Decimal("9"), meta={"source": "operator_pricelist"})
        (row,) = v2_adapter.index().rows()
        assert "bidder" in row.meta and row.meta["bidder"] is None
    finally:
        v2_adapter.reset()


def test_load_pickle_blocks_rce_and_bad_shapes(tmp_path):
    import os
    from app.modules.cost_match.index import CorpusRow

    class _Evil:
        def __reduce__(self):
            return (os.system, ("echo PWNED",))

    evil = tmp_path / "evil.pkl"
    evil.write_bytes(pickle.dumps([_Evil()]))
    with pytest.raises(pickle.UnpicklingError, match="Disallowed pickle global"):
        v2_adapter._load_pickle(evil)

    bad_root = tmp_path / "dict.pkl"
    bad_root.write_bytes(pickle.dumps({"not": "a-list"}))
    with pytest.raises(pickle.UnpicklingError, match="list"):
        v2_adapter._load_pickle(bad_root)

    bad_row = tmp_path / "ints.pkl"
    bad_row.write_bytes(pickle.dumps([1, 2, 3]))
    with pytest.raises(pickle.UnpicklingError, match="type validation"):
        v2_adapter._load_pickle(bad_row)

    # Class-level BUILD gadget must actually execute to STOP and still leave
    # CorpusRow dict attrs and type-slot attrs (__qualname__) unchanged.
    orig_init = CorpusRow.__init__
    orig_qualname = CorpusRow.__qualname__
    build_payload = (
        b"\x80\x04"
        b"\x8c\x1capp.modules.cost_match.index"
        b"\x8c\x09CorpusRow\x93"
        b"N}\x8c\x08__init__Ns\x8c\x08injectedKcs\x8c\x0c__qualname__\x8c\x06HACKEDs\x86b."
    )
    build_p = tmp_path / "build.pkl"
    build_p.write_bytes(build_payload)
    with pytest.raises(pickle.UnpicklingError, match="Index cache root must be a list"):
        v2_adapter._load_pickle(build_p)
    assert CorpusRow.__init__ is orig_init
    assert CorpusRow.__qualname__ == orig_qualname
    assert not hasattr(CorpusRow, "injected")


# ── the pin ────────────────────────────────────────────────────────────


def test_unpinned_line_prices_from_the_whole_cell(index):
    card = match_line(PIPE, "м", index)
    assert {str(r.ref) for r in card.voters} == {"A-1", "B-1", "B-2", "M-1"}
    assert "bidder_pinned" not in card.reasons


def test_pin_keeps_only_that_companys_offers(index):
    card = match_line(PIPE, "м", index, bidder="бета ад")
    assert {str(r.ref) for r in card.voters} == {"B-1", "B-2"}
    assert card.rung == "cell_median"
    assert card.median_rate in (Decimal("30"), Decimal("32"))  # observed, never a mean
    assert "bidder_pinned" in card.reasons

    lone = match_line(PIPE, "м", index, bidder="АЛФА СТРОЙ ЕООД")
    assert [str(r.ref) for r in lone.voters] == ["A-1"]
    assert lone.rung == "single_voter" and lone.median_rate == Decimal("10")


def test_pin_never_falls_back_to_the_market(index):
    """ГАМА priced a valve, never this pipe: the market has four offers for
    the line and the pinned run must still leave it unresolved."""
    card = match_line(PIPE, "м", index, bidder="ГАМА ООД")
    assert card.rung == "unresolved" and card.median_rate is None
    assert card.voters == () and card.reasons == ("no_bidder_voters",)


def test_pin_does_not_rename_an_empty_cell(index):
    card = match_line("Изкоп с багер на земни почви", "м3", index, bidder="БЕТА АД")
    assert card.rung == "unresolved" and card.reasons == ("no_cell_voters",)
