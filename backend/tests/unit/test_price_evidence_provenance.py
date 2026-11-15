"""price_evidence provenance + veto-label contract tests.

The drawer payload must never invent a source: unresolved rows surface
nulls, resolved rows carry the real bidder/tender/date. These tests pin
the parsing rules against the three corpus-row shapes (TND eop refs,
HRV doc-filename refs, bare rows).
"""

from app.modules.boq.price_evidence import _provenance, _veto_label, _fmt_date


def _item(meta: dict, **cols) -> dict:
    return {"meta": meta, "source": "won_or_filed_tender", **cols}


# ── _fmt_date ─────────────────────────────────────────────────────────


def test_fmt_date_yyyymmdd():
    assert _fmt_date("20261027") == "2026-10-27"


def test_fmt_date_iso_passthrough():
    assert _fmt_date("2026-05-05T14:13:54") == "2026-05-05"


def test_fmt_date_none():
    assert _fmt_date(None) is None
    assert _fmt_date("") is None


# ── _provenance: TND (eop) rows ──────────────────────────────────────


def test_tnd_row_parses_origin_note_and_ref():
    item = _item(
        {
            "origin_ref": "eop:458405:offer:53653283",
            "origin_note": "Tender 458405 'Ремонт на улица' — offer СТРОИТЕЛ ООД, bid 428207.32",
            "source_record": {"ref": "eop:458405:offer:53653283", "date": "20261027"},
        },
        price_as_of=None,
        created_at=None,
    )
    p = _provenance(item)
    assert p["tender_id"] == "458405"
    assert p["offer_id"] == "53653283"
    assert p["bidder"] == "СТРОИТЕЛ ООД"
    assert p["tender_title"] == "Ремонт на улица"
    assert p["bid_total"] == "428207.32"
    assert p["date"] == "2026-10-27"


def test_source_record_fields_win_over_note():
    item = _item(
        {
            "origin_ref": "eop:111:offer:222",
            "origin_note": "Tender 111 'X' — offer А ООД, bid 1.0",
            "source_record": {"bidder": "Б ЕООД", "buyer": "Община", "date": "20260101"},
        }
    )
    p = _provenance(item)
    assert p["bidder"] == "Б ЕООД"
    assert p["buyer"] == "Община"
    assert p["date"] == "2026-01-01"


# ── _provenance: HRV harvest rows ─────────────────────────────────────


def test_hrv_row_resolves_doc_leading_id_first(monkeypatch):
    """Leading filename number = doc_id (offer doc); paren = file id."""
    import app.modules.boq.price_evidence as pe
    from app.modules.cost_match import bidders

    rec = {"tender_id": 583783, "doc_id": 56649575, "bidder": "РАЙКОМЕРС ЕАД"}
    monkeypatch.setattr(pe, "_emt_manifest", lambda: ({"56649575": rec}, {"583783": rec}))
    monkeypatch.setattr(bidders, "_participation", lambda: ({"56649575": "РАЙКОМЕРС ЕАД"}, {}))
    monkeypatch.setattr(pe, "_notice_meta", lambda tid: {"tender_title": "Т", "publication_date": "2026-05-05"} if tid == "583783" else {})
    monkeypatch.setattr(pe, "_dossier_meta", lambda tid: {})

    item = _item(
        {
            "origin_ref": "56649575__Количествено - стойностна сметка (К~(56047120).xls",
            "source_record": {"doc": "56649575__file(56047120).xls", "date": "20260601"},
        }
    )
    p = _provenance(item)
    assert p["bidder"] == "РАЙКОМЕРС ЕАД"
    assert p["tender_id"] == "583783"
    assert p["tender_title"] == "Т"
    assert p["date"] == "2026-06-01"  # source_record.date wins over notice


def test_unresolved_row_surfaces_nulls_not_invention(monkeypatch):
    import app.modules.boq.price_evidence as pe
    from app.modules.cost_match import bidders

    monkeypatch.setattr(pe, "_emt_manifest", lambda: ({}, {}))
    monkeypatch.setattr(pe, "_notice_meta", lambda tid: {})
    monkeypatch.setattr(pe, "_dossier_meta", lambda tid: {})
    monkeypatch.setattr(bidders, "_participation", lambda: ({}, {}))
    p = _provenance(_item({"origin_ref": "99999999__документ(88888888).xls"}))
    assert p["bidder"] is None
    assert p["tender_id"] is None or isinstance(p["tender_id"], str)
    assert p["tender_title"] is None


def test_a_tender_match_never_names_a_bidder(monkeypatch):
    """Several companies bid one tender. A row that proves only its tender
    keeps the tender id and names nobody; the bidder comes from the offer
    document the row was read from - never from whichever offer the
    manifest happened to list first for that tender."""
    import app.modules.boq.price_evidence as pe
    from app.modules.cost_match import bidders

    first_listed = {"tender_id": 605188, "doc_id": 58300001, "bidder": "СЕВСЕМ ЕООД"}
    monkeypatch.setattr(pe, "_emt_manifest", lambda: ({}, {"605188": first_listed}))
    monkeypatch.setattr(pe, "_notice_meta", lambda tid: {})
    monkeypatch.setattr(pe, "_dossier_meta", lambda tid: {})
    monkeypatch.setattr(
        bidders, "_participation", lambda: ({"58388298": "СТРОЙ ДОМ 79 БГ ЕООД"}, {})
    )

    tender_only = _provenance(_item({"origin_ref": "605188_2026-02-04__1.xlsx"}))
    assert tender_only["tender_id"] == "605188"
    assert tender_only["bidder"] is None

    offer_doc = _provenance(
        _item(
            {
                "origin_ref": "eop_newzips",
                "origin_note": "605188__58388298__analizi Sevlievo sportna zala__58337033_.xls",
            }
        )
    )
    assert offer_doc["tender_id"] == "605188"
    assert offer_doc["bidder"] == "СТРОЙ ДОМ 79 БГ ЕООД"


def test_missing_item_empty_provenance():
    assert _provenance(None) == {}


# ── _veto_label ──────────────────────────────────────────────────────


def test_veto_label_translates_known_codes():
    assert _veto_label("work_mismatch:ут,утежне") == "различна работа: ут,утежне"
    assert _veto_label("spec_conflict:diameter") == "конфликт по спецификация: diameter"
    assert _veto_label("unit_mismatch") == "друга мерна единица"


def test_veto_label_unknown_code_passes_through():
    assert _veto_label("future_code:x") == "future_code: x"
    assert _veto_label(None) is None
