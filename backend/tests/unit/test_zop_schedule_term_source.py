"""ЗОП package schedule: the term comes from the operator, the tender documents or the work - never
a static default - and work that does not fit a stated term is reported, never clamped.

Legal review 2026-11-17 (ЗОП чл. 101 ал. 5, ППЗОП чл. 33/39, Наредба 2/2004 чл. 10): no statutory
119-day term, 5 % weather reserve or schedule form; the schedule must rest on the real quantities,
technology and resources. Export BOQ_f43c6815 (2026-11-23) showed 98/116 activities piled onto
"Ден 106" and a workforce diagram 12x short of the schedule's own labour while the audit passed.
"""

from __future__ import annotations

import openpyxl

from app.modules.boq.tender_package import TenderPackageRequest, _term_text, write_general_linear_schedule


def _positions(n: int, labour_hours_per_unit: float, qty: float) -> list[dict]:
    out = []
    for i in range(n):
        out.append({
            "id": f"p{i}", "parent_id": None, "global_no": i + 1, "section_idx": 0, "section": "Земни работи",
            "ordinal": str(i + 1), "raw_no": i + 1, "description": f"Изкоп ръчен в земни почви участък {i + 1}",
            "unit": "м3", "quantity": qty, "unit_rate": 10.0, "total": 10.0 * qty, "norm_code": "ФА-1",
            "norm_title": "Фирмена норма", "mach_sched": [],
            "recipe": {"l_out": [["Работник", "ч.ч.", labour_hours_per_unit, 1.0, 7.5, 0.0]], "m_out": []},
        })
    return out


def _schedule(req: TenderPackageRequest, positions: list[dict]) -> TenderPackageRequest:
    wb = openpyxl.Workbook()
    write_general_linear_schedule(wb, positions, "Тест", req)
    return req


def test_defaults_are_automatic_not_119() -> None:
    req = TenderPackageRequest()
    assert req.duration_days is None
    assert req.bad_weather_pct is None


def test_computed_term_fits_the_work_exactly() -> None:
    req = _schedule(TenderPackageRequest(), _positions(6, 2.0, 400.0))  # 4,800 ч.ч. of work
    info = req._term_info
    assert info["source"] == "computed" and info["offered_days"] is None and info["fits"] is True
    assert req.duration_days == info["needed_days"] >= 10


def test_too_short_offered_term_is_reported_not_clamped() -> None:
    req = TenderPackageRequest(duration_days=12)
    req._term_source = "operator"
    req = _schedule(req, _positions(6, 8.0, 2000.0))  # far more work than 12 days can hold
    info = req._term_info
    assert info["offered_days"] == 12
    assert info["fits"] is False
    assert info["needed_days"] > 12 and req.duration_days == info["needed_days"]


def test_a_term_the_work_fits_is_kept() -> None:
    req = TenderPackageRequest(duration_days=300)
    req._term_source = "documents"
    req = _schedule(req, _positions(3, 0.5, 20.0))
    assert req._term_info["fits"] is True and req.duration_days == 300


def test_no_weather_reserve_unless_asked() -> None:
    wb = openpyxl.Workbook()
    req = TenderPackageRequest()
    write_general_linear_schedule(wb, _positions(3, 1.0, 50.0), "Тест", req)
    codes = [str(r[1] or "") for r in wb["Линеен График"].iter_rows(values_only=True) if r and len(r) > 1]
    assert not any(c.startswith("РЕЗЕРВ") for c in codes)
    wb2 = openpyxl.Workbook()
    write_general_linear_schedule(wb2, _positions(3, 1.0, 50.0), "Тест", TenderPackageRequest(bad_weather_pct=5.0))
    codes2 = [str(r[1] or "") for r in wb2["Линеен График"].iter_rows(values_only=True) if r and len(r) > 1]
    assert any(c.startswith("РЕЗЕРВ") for c in codes2)


def test_term_text_names_the_source_and_the_shortfall() -> None:
    assert "документацията за обществената поръчка" in _term_text({"source": "documents", "offered_days": 90}, 90)
    assert "предложен от участника" in _term_text({"source": "operator", "offered_days": 90}, 90)
    assert "изведен от количествата" in _term_text({"source": "computed", "offered_days": None}, 140)
    t = _term_text({"source": "operator", "offered_days": 90}, 140)
    assert "ВНИМАНИЕ" in t and "50 дни над" in t
