# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""Unit tests for Bulgarian Construction Linear Schedule (Линеен график в строителството)."""

from datetime import date
import io
from openpyxl import load_workbook

from app.modules.schedule.linear_bg import (
    build_linear_schedule_xlsx,
    build_template_positions_from_text,
    classify_smr_phase,
    compute_linear_schedule_analytics,
    derive_task_crew_and_machinery,
    group_boq_positions_for_linear_schedule,
    holidays_bg,
    parse_refinement_instruction,
    parse_text_schedule_prompt,
)


def test_holidays_bg_includes_official_and_orthodox_easter():
    h2026 = holidays_bg(2026)
    assert date(2026, 3, 3) in h2026
    assert date(2026, 5, 1) in h2026
    assert date(2026, 5, 6) in h2026
    assert date(2026, 5, 24) in h2026
    assert date(2026, 9, 6) in h2026
    assert date(2026, 9, 22) in h2026
    # Orthodox Easter 2026 is April 12
    assert date(2026, 4, 10) in h2026  # Good Friday
    assert date(2026, 4, 12) in h2026  # Easter Sunday
    assert date(2026, 4, 13) in h2026  # Easter Monday


def test_classify_smr_phase_orders_technological_sequence():
    p_prep = classify_smr_phase("Откриване на строителна площадка с Акт 2 и временна ограда")
    p_demo = classify_smr_phase("Разбиване на бетонова настилка и демонтаж")
    p_earth = classify_smr_phase("Масов и траншеен изкоп за фундаменти и обратен насип")
    p_struct = classify_smr_phase("Кофраж, армировка и бетон за фундаментна плоча C25/30")
    p_mason = classify_smr_phase("Тухлена зидария от керамични блокове Poroterm 25 см")
    p_roof = classify_smr_phase("Покривна хидроизолация и пароизолация")
    p_facade = classify_smr_phase("Фасадна топлоизолация EPS 10 см и монтаж на PVC дограма")
    p_vik = classify_smr_phase("Доставка и монтаж на ПЕВП водопровод, подов сифон HL80 и водна проба")
    p_el = classify_smr_phase("Монтаж на ОДФ за 4 оптични влакна и силови кабели СВТ")
    p_hvac = classify_smr_phase("Клапи регулиращи уплътнени ф160 и вентилационни въздуховоди")
    p_fin = classify_smr_phase("Вътрешна варо-циментова мазилка, замазка и настилка от гранитогрес")
    p_land = classify_smr_phase("Вертикална планировка, паркоустройство и засаждане на храсти")

    assert p_prep.order < p_demo.order < p_earth.order < p_struct.order
    assert p_struct.order < p_mason.order < p_roof.order < p_facade.order
    assert p_facade.order < p_vik.order < p_el.order < p_hvac.order < p_fin.order < p_land.order


def test_derive_task_crew_and_machinery_populates_workers_machinery_and_rationale():
    info = derive_task_crew_and_machinery(
        description="Машинен изкоп за траншея и обратен насип с уплътняване",
        unit="м3",
        quantity=450.0,
        duration_days=12,
    )
    assert info["workers_count"] >= 2
    assert info["labor_hours"] > 0
    assert "Работник[" in info["machinery_label"]
    assert "БАГЕР" in info["machinery_label"]
    assert len(info["rationale"]) > 20
    assert len(info["resources"]) >= 2


def test_group_flat_boq_positions_into_smr_phases():
    flat_positions = [
        {
            "id": "hdr-1",
            "parent_id": None,
            "ordinal": "I",
            "description": "Част: Конструкции",
            "unit": "",
            "quantity": "0",
            "unit_rate": "0",
            "total": "0",
            "metadata_": {"is_header": True},
        },
        {
            "id": "pos-1",
            "parent_id": None,
            "ordinal": "1",
            "description": "Изкоп за фундаменти с багер",
            "unit": "м3",
            "quantity": "120",
            "unit_rate": "18",
            "total": "2160",
            "metadata_": {},
        },
        {
            "id": "pos-2",
            "parent_id": None,
            "ordinal": "2",
            "description": "Кофраж, армировка и бетон C25/30 за фундаменти",
            "unit": "м3",
            "quantity": "85",
            "unit_rate": "210",
            "total": "17850",
            "metadata_": {},
        },
        {
            "id": "pos-3",
            "parent_id": None,
            "ordinal": "3",
            "description": "Тухлена зидария Poroterm 25 см",
            "unit": "м2",
            "quantity": "240",
            "unit_rate": "44",
            "total": "10560",
            "metadata_": {},
        },
    ]
    sections = group_boq_positions_for_linear_schedule(flat_positions, grouping_mode="smr_phases")
    assert len(sections) == 3
    assert [s["smr_phase"].code for s in sections] == [
        "phase_03_earthworks",
        "phase_04_structure",
        "phase_05_masonry",
    ]


def test_parse_text_schedule_prompt_and_template_generation():
    parsed = parse_text_schedule_prompt(
        "Двуетажна еднофамилна къща 180 кв.м., монолитна конструкция, започваме април, срок 8 месеца, района на София"
    )
    assert parsed["area_m2"] == 180.0
    assert parsed["total_calendar_days"] == 240
    assert parsed["archetype"] == "new_house"
    assert parsed["start_date"].month == 4

    positions = build_template_positions_from_text(parsed)
    assert len(positions) >= 20
    sections = group_boq_positions_from_template = group_boq_positions_for_linear_schedule(
        positions, grouping_mode="boq_sections"
    )
    assert len(sections) >= 8


def test_parse_refinement_instruction_bulgarian():
    r1 = parse_refinement_instruction("увеличи всички зидарийни задачи с 3 дни")
    assert r1["action"] == "adjust_duration_days"
    assert r1["delta_days"] == 3
    assert r1["target_label"] == "зидар"

    r2 = parse_refinement_instruction("добави 2 работници на кофраж и бетон")
    assert r2["action"] == "adjust_workers"
    assert r2["delta_workers"] == 2
    assert r2["target_label"] == "конструкц"

    r3 = parse_refinement_instruction("съкрати довършителните работи с 15%")
    assert r3["action"] == "scale_duration_pct"
    assert r3["pct"] == -15.0
    assert r3["target_label"] == "довършителни"


def test_linear_schedule_analytics_and_xlsx_export():
    sample_activities = [
        {
            "id": "sum-1",
            "name": "Част: Конструкции",
            "wbs_code": "04",
            "activity_type": "summary",
            "start_date": "2026-05-04",
            "end_date": "2026-05-22",
            "duration_days": 15,
            "is_critical": True,
            "cost_planned": 25000.0,
            "dependencies": [],
            "metadata": {"workers_count": 8, "labor_hours_total": 960.0},
        },
        {
            "id": "task-1",
            "name": "Кофраж, армировка и бетон за фундаменти",
            "wbs_code": "04.01",
            "activity_type": "task",
            "start_date": "2026-05-04",
            "end_date": "2026-05-15",
            "duration_days": 10,
            "is_critical": True,
            "cost_planned": 15000.0,
            "dependencies": [],
            "metadata": {
                "workers_count": 8,
                "labor_hours_total": 640.0,
                "machinery": [{"name": "БЕТОНПОМПА", "count": 1}, {"name": "АВТОКРАН", "count": 1}],
                "machinery_label": "Работник[8]; БЕТОНПОМПА[1]; АВТОКРАН[1]",
            },
        },
        {
            "id": "task-2",
            "name": "Кофраж, армировка и бетон за плоча кота +0.00",
            "wbs_code": "04.02",
            "activity_type": "task",
            "start_date": "2026-05-18",
            "end_date": "2026-05-22",
            "duration_days": 5,
            "is_critical": True,
            "cost_planned": 10000.0,
            "dependencies": [{"activity_id": "task-1", "type": "FS", "lag_days": 0}],
            "metadata": {
                "workers_count": 8,
                "labor_hours_total": 320.0,
                "machinery": [{"name": "БЕТОНПОМПА", "count": 1}],
                "machinery_label": "Работник[8]; БЕТОНПОМПА[1]",
            },
        },
    ]

    analytics = compute_linear_schedule_analytics(sample_activities, bucket="week")
    assert analytics["peak_workers"] == 8
    assert analytics["total_labor_hours"] == 960.0
    assert analytics["total_cost_eur"] == 25000.0
    assert analytics["compliance_score_pct"] >= 75.0
    assert len(analytics["periods"]) >= 2

    xlsx_bytes = build_linear_schedule_xlsx(
        schedule_name="Линеен График СМР",
        project_name="Жилищна сграда София",
        activities=sample_activities,
        analytics=analytics,
    )
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert "Линеен График" in wb.sheetnames
    assert "Работна ръка и Механизация" in wb.sheetnames
    ws1 = wb["Линеен График"]
    assert "ЛИНЕЕН КАЛЕНДАРЕН ГРАФИК" in str(ws1.cell(1, 1).value)
    ws2 = wb["Работна ръка и Механизация"]
    assert len(ws2._charts) == 2
