"""extract_tender_id must read the canonical source_obj convention.

The precedent/offer importers write ``source_obj`` as
``"{tender_id} | {bidder}"`` / ``"{tender_id} | {date}"`` — the leading
pipe-delimited segment is the tender's public id by import law. Before
the gate learned that shape, every ``{doc_id}__file`` precedent row (whose
``source_doc`` carries no ``OF``/``T`` marker) extracted ``None`` and the
UI fell back to the raw harvest filename.
"""
from app.modules.cost_match.source_labels import extract_tender_id


def test_source_obj_pipe_convention_yields_tender():
    assert (
        extract_tender_id(
            None,
            "55917156__3.2.3.Анализи на единични цени- ОП1(55515394).xlsx",
            "562738 | АВТОМАГИСТРАЛИ - ЧЕРНО МОРЕ АД | 2026-03",
        )
        == "562738"
    )


def test_source_obj_tender_date_convention_yields_tender():
    assert extract_tender_id(None, "extract3.docx", "562824 | 2026-03-10") == "562824"


def test_bare_tender_id_still_honoured():
    assert extract_tender_id(None, "x.xlsx", "548821") == "548821"


def test_t_and_of_markers_still_honoured():
    assert extract_tender_id(None, "T575525_58938787_Анализии_(58783921).xlsx", "") == "575525"
    assert extract_tender_id(None, "Цена_(OF2734423)__анализ.xlsx", "") == "2734423"


def test_doc_file_ids_are_never_tender_ids():
    # doc-id__filename has no tender marker and no source_obj -> honest None
    assert extract_tender_id(None, "55917156__анализи(55515394).xlsx", "") is None
    # a leading non-numeric label wins nothing even with a pipe
    assert extract_tender_id(None, "x.xlsx", "hidrostroy_tender | note") is None
    # a date is not a tender id
    assert extract_tender_id(None, "x.xlsx", "2026-07 | label") is None
    assert extract_tender_id(None, "extract4.docx", "") is None
