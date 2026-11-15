# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Bulgarian Construction Linear Schedule Engine (Линеен график в строителството).

Implements:
1. Technological SMR classification & sequencing (12 canonical Bulgarian stages:
   Акт 2 -> Разрушаване -> Земни работи -> Конструкции (Груб строеж / Акт 14) ->
   Зидария -> Покрив и ХИ -> Фасада и дограма -> ВиК -> Електро и СС/ОДФ ->
   ОВК -> Довършителни СМР -> Вертикална планировка и озеленяване -> Акт 15).
2. Crew (Работници / Раб.), labor-hours (Часове), machinery (Механизация),
   and technological rationale (Обосновка) derivation from BOQ quantities & norms.
3. Smart BOQ-to-Linear-Schedule grouping for both hierarchical and flat Excel BOQs
   (modes: 'auto', 'smr_phases', 'boq_sections', 'detailed').
4. Free-text Bulgarian construction schedule generator with presets & seasonality
   (Генерирай график от текстово описание).
5. Natural-language schedule refinement (Режим „Доуточняване").
6. Synchronized time-phased histograms:
   - Диаграма на работната ръка (Workforce histogram)
   - Диаграма на механизацията (Machinery histogram by equipment type)
   - График на часовете и разходите (Labor hours & EUR cashflow)
7. Styled Excel (.xlsx) Bulgarian tender export with embedded Gantt grid & charts.
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

# ── Bulgarian Public Holidays (Official non-working days) ────────────────────


def holidays_bg(year: int) -> set[date]:
    """Return official Bulgarian public holidays for ``year``."""
    fixed = {
        date(year, 1, 1),   # Нова година
        date(year, 3, 3),   # Освобождението на България
        date(year, 5, 1),   # Ден на труда
        date(year, 5, 6),   # Гергьовден
        date(year, 5, 24),  # Ден на българската просвета и култура
        date(year, 9, 6),   # Съединението на България
        date(year, 9, 22),  # Ден на Независимостта
        date(year, 12, 24), # Бъдни вечер
        date(year, 12, 25), # Коледа
        date(year, 12, 26), # Коледа
    }
    # Orthodox Easter (Julian Meeus algorithm + 13 days for 1900..2099)
    a = year % 4
    b = year % 7
    c = year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month = (d + e + 114) // 31
    day = ((d + e + 114) % 31) + 1
    easter_julian = date(year, month, day)
    easter_greg = easter_julian + timedelta(days=13)
    fixed.update(
        {
            easter_greg - timedelta(days=2),  # Разпети петък
            easter_greg - timedelta(days=1),  # Велика събота
            easter_greg,                      # Великден
            easter_greg + timedelta(days=1),  # Велики понеделник
        }
    )
    return fixed


# ── Bulgarian Unit Normalization & Production Rates ──────────────────────────

BG_UNIT_ALIASES: dict[str, str] = {
    "м2": "m2",
    "м²": "m2",
    "кв.м": "m2",
    "кв.м.": "m2",
    "кв. м": "m2",
    "кв. м.": "m2",
    "м3": "m3",
    "м³": "m3",
    "куб.м": "m3",
    "куб.м.": "m3",
    "куб. м": "m3",
    "куб. м.": "m3",
    "м": "m",
    "м.": "m",
    "л.м": "m",
    "л.м.": "m",
    "м.л": "m",
    "м.л.": "m",
    "мл": "m",
    "м.д": "m",
    "м.д.": "m",
    "мд": "m",
    "м'": "m",
    "бр": "pcs",
    "бр.": "pcs",
    "брой": "pcs",
    "броя": "pcs",
    "излаз": "pcs",
    "точка": "pcs",
    "к-т": "set",
    "к-т.": "set",
    "кт": "set",
    "компл": "set",
    "компл.": "set",
    "комплект": "set",
    "т": "t",
    "т.": "t",
    "тон": "t",
    "тона": "t",
    "кг": "kg",
    "кг.": "kg",
    "ч.ч": "lh",
    "ч.ч.": "lh",
    "чч": "lh",
    "човекочас": "lh",
    "мсм": "shift",
    "м.см": "shift",
    "м.см.": "shift",
    "машиносмяна": "shift",
    "дк": "m2",
    "дка": "m2",
}

# Labor-hours per 1 unit by normalized unit (used when norm hours are absent)
BG_PRODUCTION_RATES_LH: dict[str, float] = {
    "m3": 3.2,
    "m2": 0.65,
    "m": 0.35,
    "kg": 0.025,
    "t": 14.0,
    "pcs": 0.9,
    "set": 4.0,
    "lh": 1.0,
    "shift": 8.0,
    "lsum": 16.0,
}


# ── 12 Canonical Bulgarian Technological SMR Phases ──────────────────────────


@dataclass(frozen=True)
class SmrPhaseSpec:
    code: str
    order: int
    wbs_prefix: str
    title_bg: str
    short_bg: str
    default_crew_role: str
    default_workers: int
    default_machinery: tuple[tuple[str, int], ...]
    rationale_bg: str
    overlap_ratio: float  # SS lag as fraction of predecessor phase duration
    keywords_re: re.Pattern[str]


SMR_PHASES: tuple[SmrPhaseSpec, ...] = (
    SmrPhaseSpec(
        code="phase_01_prep",
        order=1,
        wbs_prefix="01",
        title_bg="Част: Подготвителни работи и временно строителство",
        short_bg="Подготвителни работи",
        default_crew_role="Монтажници временно строителство",
        default_workers=4,
        default_machinery=(("АВТОКРАН", 1), ("БОРДОВИ АВТОМОБИЛ", 1)),
        rationale_bg=(
            "Откриване на строителна площадка (Акт обр. 2), временно ограждане, "
            "геодезическо трасиране и временно захранване преди започване на основните СМР."
        ),
        overlap_ratio=0.5,
        keywords_re=re.compile(
            r"мобилизац|временно\s+строителство|временна\s+ограда|геодез|"
            r"трасиране\s+на\s+(трасет|обект|плана|оси)|"
            r"информационна\s+табела|строителна\s+площадка|акт\s*2\b|битово\s+помещ",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_02_demolition",
        order=2,
        wbs_prefix="02",
        title_bg="Част: Разрушителни и демонтажни работи",
        short_bg="Демонтажни работи",
        default_crew_role="Работници разрушаване и демонтаж",
        default_workers=6,
        default_machinery=(("БАГЕР С ХИДРОЧУК", 1), ("САМОСВАЛ", 2)),
        rationale_bg=(
            "Демонтаж на съществуващи елементи, разбиване на настилки/зидове и "
            "извозване на строителни отпадъци до депо за освобождаване на фронта за работа."
        ),
        overlap_ratio=0.4,
        keywords_re=re.compile(
            r"разруш|демонтаж|разбиван|къртен|фрезован|свалян|извозване\s+на\s+строит|"
            r"строителни\s+отпадъци|натоварване\s+и\s+транспорт\s+на\s+отпад",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_03_earthworks",
        order=3,
        wbs_prefix="03",
        title_bg="Част: Земни работи, изкопи и насипи",
        short_bg="Земни работи",
        default_crew_role="Земни работници",
        default_workers=6,
        default_machinery=(("БАГЕР", 1), ("БУЛДОЗЕР", 1), ("ВАЛЯК ДО 10Т", 1), ("САМОСВАЛ", 2)),
        rationale_bg=(
            "Масов и траншеен изкоп, укрепване на откоси, пясъчна/чакълена подложка и "
            "обратен насип с уплътняване преди фундаменти и подземни мрежи."
        ),
        overlap_ratio=0.45,
        keywords_re=re.compile(
            r"земни\s+работи|изкоп|насип|хумус|баластр|трошен\s+камък|пясъчна\s+подложка|"
            r"дренаж|укрепване\s+на\s+изкоп|уплътняване\s+на\s+зем|чакъл|"
            r"шурф|засип|подложк|подложен\s+сло|регулиране\s+на\s+терен|равняване|"
            r"отводнител|трамбован|уплътн|почва|терен",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_04_structure",
        order=4,
        wbs_prefix="04",
        title_bg="Част: Конструкции — Кофраж, армировка и бетон (Груб строеж)",
        short_bg="Конструктивни работи",
        default_crew_role="Кофражисти, арматуристи и бетонджии",
        default_workers=10,
        default_machinery=(("АВТОКРАН / КУЛОКРАН", 1), ("БЕТОНПОМПА", 1), ("ВИБРАТОР ИГЛЕН", 2)),
        rationale_bg=(
            "Изпълнение на фундаменти, колони, шайби, греди, плочи и метални конструкции "
            "по технологичен ред със спазване на сроковете за набиране на якост на бетона (до Акт 14)."
        ),
        overlap_ratio=0.5,
        keywords_re=re.compile(
            r"конструкц|кофраж|армировк|арматур|бетон\b|бетонов|стоманобетон|фундамент|"
            r"подложен\s+бетон|колон[аи]|шайб[аи]|гред[аи]|плоч[аи]|метална\s+конструкция|"
            r"стоманена\s+конструкция|анкер|фиксатор",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_05_masonry",
        order=5,
        wbs_prefix="05",
        title_bg="Част: Зидарски работи и преградни стени",
        short_bg="Зидарски работи",
        default_crew_role="Зидари",
        default_workers=8,
        default_machinery=(("ПОДЕМНИК СТРОИТЕЛЕН", 1), ("МИКСЕР ЗА РАЗТВОР", 1)),
        rationale_bg=(
            "Изграждане на външни ограждащи и вътрешни преградни тухлени/газобетонни зидове "
            "след декофриране на етажните плочи."
        ),
        overlap_ratio=0.45,
        keywords_re=re.compile(
            r"зидар|тухл|газобетон|итонг|ytong|poroterm|поротерм|щурц|коминни\s+тела|преградни\s+зид",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_06_roof_wp",
        order=6,
        wbs_prefix="06",
        title_bg="Част: Покривни работи и хидроизолации",
        short_bg="Покривни и ХИ работи",
        default_crew_role="Хидроизолатори и покривни специалисти",
        default_workers=6,
        default_machinery=(("ПОДЕМНИК СТРОИТЕЛЕН", 1), ("ГОРЕЛКА ГАЗОВА", 2)),
        rationale_bg=(
            "Изпълнение на покривна конструкция, паро-, топло- и хидроизолация и "
            "отводняване за осигуряване на водоплътност преди вътрешните довършителни работи."
        ),
        overlap_ratio=0.5,
        keywords_re=re.compile(
            r"покрив|хидроизолац|пароизолац|керемид|битумн|мембран|улук|улуци|"
            r"водосточн|обшивк|надулучн|подулучн|геотекстил",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_07_facade_joinery",
        order=7,
        wbs_prefix="07",
        title_bg="Част: Фасада, топлоизолация и дограма",
        short_bg="Фасада и дограма",
        default_crew_role="Фасадна бригада и монтажници дограма",
        default_workers=8,
        default_machinery=(("ФАСАДНО СКЕЛЕ", 1), ("АВТОВИШКА", 1)),
        rationale_bg=(
            "Монтаж на външна PVC/Al дограма, фасадно скеле и интегрирана топлоизолационна "
            "система (EPS/XPS/каменна вата и структурна мазилка) при подходящи температури."
        ),
        overlap_ratio=0.45,
        keywords_re=re.compile(
            r"фасад|дограм|прозор|врат[аи]|топлоизолац|eps\b|xps\b|каменна\s+вата|"
            r"минерална\s+вата|скеле|силикатн|силиконов|подпрозореч|стъклопакет",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_08_vik",
        order=8,
        wbs_prefix="08",
        title_bg="Част: ВиК — Водопровод, канализация и площ. мрежи",
        short_bg="Част ВиК",
        default_crew_role="ВиК монтажници",
        default_workers=6,
        default_machinery=(("БАГЕР КОМБИНИРАН", 1), ("АПАРАТ ЗА ЗАВАРКА НА ТРЪБИ", 2)),
        rationale_bg=(
            "Монтаж на вътрешни и площадкови водопроводни и канализационни клонове, шахти, "
            "сифони, арматура и хидравлични проби за непропускливост преди затваряне на стени и настилки."
        ),
        overlap_ratio=0.5,
        keywords_re=re.compile(
            r"\bвик\b|водопровод|канализац|кация|ппр\b|ppr\b|певп|pe-?100|тръб[аи]|"
            r"сифон|\bhl\s*\d+|шахт[аи]|кран\b|водомер|санитар|мивк|тоалетн|душ|"
            r"мазнинозадържател|мазнино\s+задържател|водна\s+проба|видеоинспекц",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_09_electro",
        order=9,
        wbs_prefix="09",
        title_bg="Част: Електро и Слаботокови инсталации (СС, ПИС, ОДФ)",
        short_bg="Част Електро и СС",
        default_crew_role="Електромонтажници и слаботокови техници",
        default_workers=6,
        default_machinery=(("КАБЕЛНА ЛЕБЕДКА", 1), ("СПЛАЙСЕР И ИЗМЕРВАТЕЛЕН ПРИБОР", 1)),
        rationale_bg=(
            "Полагане на кабелни трасета, гофрирани тръби, монтаж на ел. табла, осветителни тела, "
            "мълниезащита, пожароизвестяване (ПИС), оптични кабели (ОДФ) и контролни измервания."
        ),
        overlap_ratio=0.4,
        keywords_re=re.compile(
            r"електро|кабел|проводник|осветит|табл[ао]|прекъсвач|контакт|ключ\s+освет|"
            r"зазем|мълниезащит|пожароизвест|сигнално|видеонаблюден|оптич|\bодф\b|\bodf\b|"
            r"сплайс|патч|розетк|слаботок",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_10_hvac",
        order=10,
        wbs_prefix="10",
        title_bg="Част: ОВК — Отопление, вентилация и климатизация",
        short_bg="Част ОВК",
        default_crew_role="ОВК монтажници",
        default_workers=6,
        default_machinery=(("ПОДЕМНА ПЛАТФОРМА", 1), ("ВАКУУМ ПОМПА И МАНОМЕТРИ", 1)),
        rationale_bg=(
            "Монтаж на въздуховоди, регулиращи и противопожарни клапи, вентилатори, "
            "климатични/термопомпени агрегати и пусково-наладъчни работи по ОВК."
        ),
        overlap_ratio=0.4,
        keywords_re=re.compile(
            r"\bовк?\b|вентилац|отоплен|климатиз|климатик|термопомп|въздуховод|клап[аи]|"
            r"вентилатор|решетк[аи]|радиатор|конвектор|котел|абонатна|топлозахран",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_11_finishes",
        order=11,
        wbs_prefix="11",
        title_bg="Част: Вътрешни довършителни работи (мазилки, замазки, настилки, боя)",
        short_bg="Вътрешни довършителни работи",
        default_crew_role="Мазачи, гипсокартонджии, плочкаджии и бояджии",
        default_workers=10,
        default_machinery=(("МАШИНА ЗА МАЗИЛКА И ЗАМАЗКА", 1), ("ШЛИФОВЪЧНА МАШИНА", 2)),
        rationale_bg=(
            "Изпълнение на мазилки, циментови замазки, предстенни обшивки и окачени тавани от ГК, "
            "облицовки (фаянс/теракот/гранитогрес), шпакловка, боядисване и технологично оборудване."
        ),
        overlap_ratio=0.5,
        keywords_re=re.compile(
            r"довършителн|мазилк|замазк|шпакловк|гипсокартон|предстенн|окачен\s+таван|"
            r"боядисван|латекс|грунд|фаянс|теракот|гранитогрес|плочк|настилк|облицовк|"
            r"паркет|перваз|стъклокерамик|плот\b|хладилник|фризер|мивка\s+неръжд",
            re.IGNORECASE,
        ),
    ),
    SmrPhaseSpec(
        code="phase_12_landscaping",
        order=12,
        wbs_prefix="12",
        title_bg="Част: Вертикална планировка, паркоустройство и озеленяване",
        short_bg="Вертикална планировка и озеленяване",
        default_crew_role="Пътни работници и озеленители",
        default_workers=6,
        default_machinery=(("АСФАЛТОРАЗТИЛАЧ", 1), ("ВАЛЯК САМОХОДЕН", 1), ("МИНИ ЧЕЛЕН ТОВАРАЧ", 1)),
        rationale_bg=(
            "Полагане на бордюри, тротоарни и пътни настилки, ограда, парково обзавеждане, "
            "затревяване, засаждане на растителност и финално почистване за Акт обр. 15."
        ),
        overlap_ratio=0.5,
        keywords_re=re.compile(
            r"вертикална\s+планировка|паркоустройство|озеленяван|затревяван|засаждан|"
            r"храст|дърв|трев|бордюр|тротоар|паваж|асфалт|оград[аи]|пейк|кошче|"
            r"километричн|пътн[аи]\s+знак|пътни\s+знаци|маркировк|пътна\s+настилка",
            re.IGNORECASE,
        ),
    ),
)

SMR_PHASE_BY_CODE: dict[str, SmrPhaseSpec] = {p.code: p for p in SMR_PHASES}


def classify_smr_phase(text: str, section_hint: str = "") -> SmrPhaseSpec:
    """Classify a Bulgarian BOQ line or section header into one of the 12 SMR phases."""
    # First check the position's own work description so e.g. earthworks or masonry
    # inside a general "Част Конструкции / СМР" section still lands in its true phase.
    if text:
        for phase in SMR_PHASES:
            if phase.keywords_re.search(text):
                return phase
    if section_hint:
        for phase in SMR_PHASES:
            if phase.keywords_re.search(section_hint):
                return phase
    # Default fallback to interior finishes / general SMR (Phase 11)
    return SMR_PHASE_BY_CODE["phase_11_finishes"]


def is_flat_boq_header(pos: dict[str, Any]) -> bool:
    """Return True if a BOQ position in a flat import is a section/phase header."""
    meta = pos.get("metadata_") or {}
    if meta.get("is_header") is True or meta.get("row_type") in ("header", "section", "title"):
        return True
    desc = (pos.get("description") or "").strip()
    if not desc:
        return True
    try:
        qty = float(pos.get("quantity") or 0)
    except (TypeError, ValueError):
        qty = 0.0
    unit = (pos.get("unit") or "").strip()
    if qty <= 0 and not unit:
        return True
    # Explicit section header prefixes with zero quantity
    if qty <= 0 and re.match(
        r"^(?:част|етап|раздел|подобект|сграда|[ivx]+\.|[0-9]+\.\s+[А-ЯA-Z\s\-]{4,}$)",
        desc,
        re.IGNORECASE,
    ):
        return True
    return False


def derive_task_crew_and_machinery(
    description: str,
    unit: str | None,
    quantity: float,
    duration_days: int,
    pos_meta: dict[str, Any] | None = None,
    phase: SmrPhaseSpec | None = None,
    hours_per_day: float = 8.0,
) -> dict[str, Any]:
    """Compute realistic Bulgarian crew count, labor hours, machinery list, and rationale.

    Returns a dict with:
        - ``workers_count`` (int): number of workers assigned per day (Раб.)
        - ``labor_hours`` (float): total man-hours (Часове)
        - ``machinery`` (list[dict]): ``[{"name": "БАГЕР", "count": 1, "shifts": ...}]``
        - ``machinery_label`` (str): MS Project / Bulgarian style e.g. ``Работник[6]; БАГЕР[1]``
        - ``crew_label`` (str): e.g. ``Работник[6] (Земни работници)``
        - ``resources`` (list[dict]): ``ActivityResource`` compatible dicts
        - ``rationale`` (str): technological explanation for the schedule row
    """
    meta = pos_meta or {}
    if phase is None:
        phase = classify_smr_phase(description)

    norm_u = BG_UNIT_ALIASES.get((unit or "").strip().lower(), (unit or "").strip().lower())
    hpd = hours_per_day if hours_per_day > 0 else 8.0
    work_days = max(1, int(duration_days or 1))

    # 1. Total labor hours
    explicit_lh = 0.0
    try:
        explicit_lh = float(meta.get("labor_hours") or 0) * max(quantity, 1.0)
    except (TypeError, ValueError):
        explicit_lh = 0.0

    if explicit_lh <= 0:
        rate_lh = BG_PRODUCTION_RATES_LH.get(norm_u, 0.8)
        if norm_u == "lsum" or quantity <= 0:
            explicit_lh = max(work_days * phase.default_workers * hpd * 0.6, 16.0)
        else:
            explicit_lh = max(8.0, quantity * rate_lh)

    # 2. Workers per day (Раб.)
    raw_workers = round(explicit_lh / max(work_days * hpd, 1.0))
    workers_count = max(2, min(28, raw_workers if raw_workers >= 2 else phase.default_workers))
    # Reconcile labor_hours with workers * work_days * hpd so the table and histogram match
    labor_hours = round(workers_count * work_days * hpd, 1)

    # 3. Machinery list (tailored to item keywords + phase defaults)
    low = description.lower()
    machinery_pairs: list[tuple[str, int]] = []
    if any(k in low for k in ("изкоп", "транше", "обратен насип", "земни")):
        machinery_pairs = [("БАГЕР", 1), ("САМОСВАЛ", 1)]
        if "уплътн" in low or "насип" in low or "баластр" in low or "трошен" in low:
            machinery_pairs.append(("ВАЛЯК ДО 10Т", 1))
    elif any(k in low for k in ("асфалт", "пътна настилка", "плътна асфалтобетон")):
        machinery_pairs = [("АСФАЛТОРАЗТИЛАЧ", 1), ("ВАЛЯК САМОХОДЕН", 2), ("АВТОГУДРОНАТОР", 1)]
    elif any(k in low for k in ("бетон", "плоча", "фундамент", "колон", "шайб")):
        machinery_pairs = [("БЕТОНПОМПА", 1), ("АВТОКРАН", 1), ("ВИБРАТОР ИГЛЕН", 2)]
    elif any(k in low for k in ("кофраж", "армировк", "арматур", "метална конструкц")):
        machinery_pairs = [("АВТОКРАН / КУЛОКРАН", 1), ("АРМАТУРЕН ДВОР", 1)]
    elif any(k in low for k in ("фасад", "скеле", "топлоизолац")):
        machinery_pairs = [("ФАСАДНО СКЕЛЕ", 1), ("ПОДЕМНИК", 1)]
    elif any(k in low for k in ("мазилк", "замазк")):
        machinery_pairs = [("МАШИНА ЗА МАЗИЛКА/ЗАМАЗКА", 1)]
    elif any(k in low for k in ("оптич", "одф", "odf", "сплайс", "кабел")):
        machinery_pairs = [("СПЛАЙСЕР И OTDR", 1), ("КАБЕЛНА ЛЕБЕДКА", 1)]
    elif any(k in low for k in ("канализац", "водопровод", "певп", "ppr", "ппр", "тръб")):
        machinery_pairs = [("АПАРАТ ЗА ЗАВАРКА НА ТРЪБИ", 1), ("ПОМПА ЗА ВОДНА ПРОБА", 1)]
    else:
        machinery_pairs = list(phase.default_machinery[:2])

    machinery_items: list[dict[str, Any]] = []
    for m_name, m_count in machinery_pairs:
        machinery_items.append(
            {
                "name": m_name,
                "count": m_count,
                "shifts": round(work_days * m_count * 0.75, 1),
            }
        )

    # Format MS Project / Bulgarian style resource label (like Image 5: "Работник[4];БАГЕР[1]")
    mach_parts = [f"Работник[{workers_count}]"] + [
        f"{m['name']}[{m['count']}]" for m in machinery_items
    ]
    machinery_label = "; ".join(mach_parts)
    crew_label = f"Работник[{workers_count}] ({phase.default_crew_role})"

    resources: list[dict[str, Any]] = [
        {
            "name": f"Работник ({phase.default_crew_role})",
            "type": "labor",
            "allocation_pct": float(workers_count * 100),
        }
    ]
    for m in machinery_items:
        resources.append(
            {
                "name": m["name"],
                "type": "equipment",
                "allocation_pct": float(m["count"] * 100),
            }
        )

    return {
        "workers_count": workers_count,
        "labor_hours": labor_hours,
        "machinery": machinery_items,
        "machinery_label": machinery_label,
        "crew_label": crew_label,
        "resources": resources,
        "rationale": phase.rationale_bg,
        "smr_phase_code": phase.code,
        "smr_phase_title": phase.title_bg,
        "smr_phase_order": phase.order,
    }


def group_boq_positions_for_linear_schedule(
    positions: list[dict[str, Any]],
    grouping_mode: str = "auto",
) -> list[dict[str, Any]]:
    """Transform BOQ positions into hierarchical sections + tasks for ``generate_from_boq``.

    Modes:
      - ``"auto"``:
          * If any position has ``parent_id != None``, keep the explicit parent/child tree.
          * Otherwise (flat Excel BOQ import): if ``<= 80`` leaf positions, group under
            detected section headers or SMR phases; if ``> 80`` leaf positions (e.g.
            1,171 rows in ``аааааааа.xlsx``), group into the 12 canonical SMR phases with
            consolidated sub-activities so the linear schedule has 25–65 clean, readable
            Bulgarian construction tasks (like Images 1 & 3).
      - ``"smr_phases"``: Always group into the 12 technological SMR phases + consolidated tasks.
      - ``"boq_sections"``: Group under explicit BOQ header rows, keeping every leaf position.
      - ``"detailed"``: Keep every leaf position as an individual task under its section/phase.
    """
    has_parent_tree = any(p.get("parent_id") is not None for p in positions)

    # 1. Explicit parent_id hierarchy in DB and mode == "auto" -> preserve exact behavior
    if has_parent_tree and grouping_mode == "auto":
        top_level = [p for p in positions if p.get("parent_id") is None]
        child_map: dict[str, list[dict[str, Any]]] = {}
        for p in positions:
            if p.get("parent_id") is not None:
                pid = str(p["parent_id"])
                child_map.setdefault(pid, []).append(p)

        sections: list[dict[str, Any]] = []
        for pos in top_level:
            pid = str(pos["id"])
            children = child_map.get(pid, [])
            phase = classify_smr_phase(pos.get("description") or "")
            sec_total = (
                sum(_safe_float(c.get("total")) for c in children)
                if children
                else _safe_float(pos.get("total"))
            )
            sections.append(
                {
                    "name": (pos.get("description") or f"Section {pos.get('ordinal')}")[:255],
                    "ordinal": pos.get("ordinal") or "",
                    "total": sec_total,
                    "parent_position": pos,
                    "children": children if children else [pos],
                    "is_leaf": not children,
                    "smr_phase": phase,
                }
            )
        return sections

    # 2. Flat BOQ (parent_id is None on all rows) or explicit grouping mode
    leaf_rows: list[tuple[str, dict[str, Any]]] = []
    current_header = ""
    for p in positions:
        if is_flat_boq_header(p):
            desc = (p.get("description") or "").strip()
            if desc:
                current_header = desc
            continue
        leaf_rows.append((current_header, p))

    # Fallback if all rows had qty == 0 (unquantified template)
    if not leaf_rows:
        leaf_rows = [("", p) for p in positions if (p.get("description") or "").strip()]

    effective_mode = grouping_mode
    if effective_mode == "auto":
        effective_mode = "smr_phases" if len(leaf_rows) > 60 else "boq_sections"

    if effective_mode == "boq_sections" or effective_mode == "detailed":
        # Group by explicit BOQ header (or SMR phase if no headers exist)
        by_header: dict[str, list[dict[str, Any]]] = {}
        header_order: list[str] = []
        for hdr, p in leaf_rows:
            phase = classify_smr_phase(p.get("description") or "", hdr)
            key = hdr if hdr else phase.title_bg
            if key not in by_header:
                by_header[key] = []
                header_order.append(key)
            by_header[key].append(p)

        sections = []
        for idx, hdr_name in enumerate(header_order, start=1):
            children = by_header[hdr_name]
            phase = classify_smr_phase(hdr_name, children[0].get("description") or "")
            sec_total = sum(_safe_float(c.get("total")) for c in children)
            sections.append(
                {
                    "name": hdr_name[:255],
                    "ordinal": f"{idx:02d}",
                    "total": sec_total,
                    "parent_position": children[0],
                    "children": children,
                    "is_leaf": False,
                    "smr_phase": phase,
                }
            )
        # Sort sections by technological SMR order when no explicit numbering forces otherwise
        sections.sort(key=lambda s: (s["smr_phase"].order, s["ordinal"]))
        return sections

    # 3. Technological SMR Phase grouping with smart sub-activity consolidation
    # Ideal for large Bulgarian KCC workbooks (100..3,000 rows) -> produces 10..12 sections
    # and 30..65 consolidated trade activities (just like 1.png & 3.jpg).
    by_phase: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for hdr, p in leaf_rows:
        phase = classify_smr_phase(p.get("description") or "", hdr)
        by_phase.setdefault(phase.code, []).append((hdr, p))

    sections = []
    for phase in sorted(SMR_PHASES, key=lambda ph: ph.order):
        items = by_phase.get(phase.code, [])
        if not items:
            continue

        # Sub-cluster items inside this phase into up to 6 logical sub-activities
        sub_clusters = _consolidate_phase_items(phase, items)
        sec_total = sum(_safe_float(c.get("total")) for c in sub_clusters)
        sections.append(
            {
                "name": phase.title_bg,
                "ordinal": phase.wbs_prefix,
                "total": sec_total,
                "parent_position": sub_clusters[0],
                "children": sub_clusters,
                "is_leaf": False,
                "smr_phase": phase,
            }
        )

    return sections


def _safe_float(val: Any) -> float:
    try:
        return float(val or 0)
    except (TypeError, ValueError):
        return 0.0


_SUBTRADE_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("Демонтажни работи и извозване на отпадъци", re.compile(r"демонтаж|разбиван|къртен|фрезован|извозван", re.I)),
    ("Масов и траншеен изкоп", re.compile(r"изкоп|откоп|хумус", re.I)),
    ("Обратен насип, трошен камък и уплътняване", re.compile(r"насип|уплътн|баластр|трошен|чакъл|пясъч", re.I)),
    ("Подложен бетон и фундаменти", re.compile(r"подложен|фундамент|ростверк|пилот", re.I)),
    ("Кофражни работи", re.compile(r"кофраж|декофрир", re.I)),
    ("Армировъчни работи (заготовка и монтаж)", re.compile(r"армировк|арматур|мрежа\s+завар|стомана\s+b500", re.I)),
    ("Бетонови работи (колони, шайби, греди и плочи)", re.compile(r"бетон|плоч[аи]|колон|шайб|гред", re.I)),
    ("Метални конструкции и профили", re.compile(r"металн|стоманен\s+профил|заварк", re.I)),
    ("Тухлена и газобетонна зидария", re.compile(r"зидар|тухл|газобетон|ytong|итонг|poroterm|щурц", re.I)),
    ("Покривна конструкция и отводняване", re.compile(r"покрив|керемид|улук|водосточ|обшивк", re.I)),
    ("Хидроизолационни и пароизолационни работи", re.compile(r"хидроизолац|пароизолац|мембран|битум", re.I)),
    ("Фасадна топлоизолация и мазилки", re.compile(r"фасад|топлоизолац|eps|xps|скеле|вата", re.I)),
    ("Доставка и монтаж на прозорци и врати (дограма)", re.compile(r"дограм|прозор|врат[аи]|стъклопакет", re.I)),
    ("Водопроводна мрежа и арматура", re.compile(r"водопровод|ппр|ppr|певп|pe-?100|кран|водомер", re.I)),
    ("Канализационна мрежа, шахти и сифони", re.compile(r"канализац|кация|пвц|pvc|шахт|сифон|hl\s*\d+|проба", re.I)),
    ("Санитарни прибори и аксесоари", re.compile(r"санитар|мивк|тоалет|душ|батерия|бойлер", re.I)),
    ("Кабелни трасета и ел. табла", re.compile(r"кабел|проводник|табл[ао]|гофр|зазем|мълниезащит", re.I)),
    ("Осветителни тела, ключове и контакти", re.compile(r"осветит|ламп|прожектор|контакт|ключ", re.I)),
    ("Слаботокови системи, ПИС, видеонаблюдение и ОДФ", re.compile(r"пожароизвест|сигнал|видео|оптич|одф|odf|сплайс|слаботок", re.I)),
    ("Въздуховодна мрежа, клапи и вентилатори", re.compile(r"въздуховод|клап[аи]|вентилатор|решетк", re.I)),
    ("Отоплителни и климатични съоръжения", re.compile(r"климати|термопомп|отопл|радиатор|конвектор|абонат", re.I)),
    ("Вътрешни мазилки и циментови замазки", re.compile(r"мазилк|замазк", re.I)),
    ("Гипсокартон, предстенни обшивки и окачени тавани", re.compile(r"гипсокартон|предстен|окачен\s+таван|аквапанел|aquapanel", re.I)),
    ("Подови настилки и стенни облицовки (фаянс, гранитогрес)", re.compile(r"фаянс|теракот|гранитогрес|плочк|настилк|облицовк|паркет|перваз", re.I)),
    ("Шпакловка и боядисване по стени и тавани", re.compile(r"шпаклов|боядис|латекс|грунд", re.I)),
    ("Технологично и обзавеждащо оборудване", re.compile(r"плот|хладилник|фризер|оборудван|мебел", re.I)),
    ("Бордюри, тротоарни и пътни настилки", re.compile(r"бордюр|тротоар|паваж|асфалт|алеи", re.I)),
    ("Паркоустройство, ограда и озеленяване", re.compile(r"озеленяв|затревяв|засажд|храст|дърв|оград|парк", re.I)),
]


def _consolidate_phase_items(
    phase: SmrPhaseSpec,
    items: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Consolidate leaf BOQ positions within a phase into readable sub-activities."""
    if len(items) <= 6:
        out: list[dict[str, Any]] = []
        for idx, (_hdr, p) in enumerate(items, start=1):
            cp = dict(p)
            cp["ordinal"] = f"{phase.wbs_prefix}.{idx:02d}"
            cp["boq_position_ids"] = [str(p["id"])]
            out.append(cp)
        return out

    buckets: dict[str, list[dict[str, Any]]] = {}
    bucket_order: list[str] = []
    bucket_rule_rank: dict[str, int] = {}
    for hdr, p in items:
        desc = p.get("description") or ""
        matched_label = None
        matched_rank: int | None = None
        for rank, (label, rx) in enumerate(_SUBTRADE_RULES):
            if rx.search(desc):
                matched_label = label
                matched_rank = rank
                break
        if not matched_label:
            matched_label = hdr[:120] if hdr else f"{phase.short_bg} — общи СМР"
        if matched_label not in buckets:
            buckets[matched_label] = []
            bucket_order.append(matched_label)
            # Unmatched/header-derived labels sort after every rule bucket,
            # preserving their first-seen order among themselves.
            bucket_rule_rank[matched_label] = (
                matched_rank if matched_rank is not None else len(_SUBTRADE_RULES)
            )
        buckets[matched_label].append(p)

    # Technological order, never KCC order: _SUBTRADE_RULES already runs
    # демонтаж → изкоп → насип → фундаменти → кофраж → армировка → бетон →
    # зидария → покрив → ХИ → фасада → дограма → ВиК → Ел/СС → ОВК →
    # мазилки/замазки → ГК → плочки/настилки → шпакловка/боя → оборудване →
    # бордюри → озеленяване. Emitting buckets in first-seen order could
    # schedule боядисване before the замазка it covers - the classic
    # 'плочки преди покрив' defect. Sort by rule rank so the schedule
    # always honors construction technology.
    bucket_order.sort(key=lambda lbl: bucket_rule_rank[lbl])

    consolidated: list[dict[str, Any]] = []
    for idx, label in enumerate(bucket_order, start=1):
        rows = buckets[label]
        total_cost = sum(_safe_float(r.get("total")) for r in rows)
        total_qty = sum(_safe_float(r.get("quantity")) for r in rows)
        # Pick dominant unit
        unit_counts: dict[str, float] = {}
        for r in rows:
            u = (r.get("unit") or "").strip()
            if u:
                unit_counts[u] = unit_counts.get(u, 0.0) + max(_safe_float(r.get("quantity")), 1.0)
        dom_unit = max(unit_counts.items(), key=lambda kv: kv[1])[0] if unit_counts else "м2"

        # Aggregate labor hours from norms/production rates across all constituent positions
        agg_lh = 0.0
        for r in rows:
            rmeta = r.get("metadata_") or {}
            q = _safe_float(r.get("quantity"))
            ru = BG_UNIT_ALIASES.get((r.get("unit") or "").strip().lower(), (r.get("unit") or "").strip().lower())
            lh_unit = _safe_float(rmeta.get("labor_hours"))
            if lh_unit > 0 and q > 0:
                agg_lh += lh_unit * q
            elif q > 0:
                agg_lh += q * BG_PRODUCTION_RATES_LH.get(ru, 0.65)
            else:
                agg_lh += 8.0

        consolidated.append(
            {
                "id": rows[0]["id"],
                "boq_position_ids": [str(r["id"]) for r in rows],
                "parent_id": None,
                "ordinal": f"{phase.wbs_prefix}.{idx:02d}",
                "description": f"{label} ({len(rows)} поз. КСС)" if len(rows) > 1 else (rows[0].get("description") or label),
                "unit": dom_unit,
                "quantity": str(round(total_qty, 2)),
                "unit_rate": str(round(total_cost / max(total_qty, 1.0), 2)),
                "total": str(round(total_cost, 2)),
                "metadata_": {
                    "labor_hours": round(agg_lh / max(total_qty, 1.0), 4) if total_qty > 0 else round(agg_lh, 2),
                    "aggregated_labor_hours": round(agg_lh, 1),
                    "positions_count": len(rows),
                    "smr_phase_code": phase.code,
                },
            }
        )
    return consolidated


# ── Text-to-Schedule Generator (Генерирай график от текстово описание) ───────

_MONTHS_BG: dict[str, int] = {
    "януари": 1,
    "февруари": 2,
    "март": 3,
    "април": 4,
    "май": 5,
    "юни": 6,
    "юли": 7,
    "август": 8,
    "септември": 9,
    "октомври": 10,
    "ноември": 11,
    "декември": 12,
}

TEXT_SCHEDULE_PRESETS: dict[str, dict[str, Any]] = {
    "new_house": {
        "title_bg": "Нова къща",
        "prompt_bg": (
            "Двуетажна еднофамилна къща 180 кв.м., монолитна стоманобетонна конструкция, "
            "скатен покрив, фасадна топлоизолация 10 см, вътрешни ВиК, Електро и ОВК инсталации, "
            "довършителни работи и вертикална планировка, започваме април, срок 8 месеца, района на София."
        ),
        "default_months": 8,
        "default_area_m2": 180.0,
    },
    "apartment_renovation": {
        "title_bg": "Ремонт на апартамент / сграда",
        "prompt_bg": (
            "Основен вътрешен ремонт и преустройство на обект 120 кв.м. — демонтажни работи, "
            "подмяна на ВиК и Електро инсталации, гипсокартон, замазки, шпакловка, боядисване, "
            "фаянс и гранитогрес, монтаж на врати и оборудване, срок 3 месеца."
        ),
        "default_months": 3,
        "default_area_m2": 120.0,
    },
    "residential_building": {
        "title_bg": "Жилищна / Обществена сграда",
        "prompt_bg": (
            "Нова многофамилна жилищна/обществена сграда с РЗП 1800 кв.м. на 5 етажа със сутерен, "
            "монолитна конструкция, тухлена зидария, покривна хидроизолация, фасадна система, "
            "пълен комплекс ВиК, Електро, ОДФ/Слаботокови и ОВК инсталации и благоустрояване, срок 14 месеца."
        ),
        "default_months": 14,
        "default_area_m2": 1800.0,
    },
    "infrastructure_vik": {
        "title_bg": "Инженерна инфраструктура / ВиК и Пътна част",
        "prompt_bg": (
            "Реконструкция на улична водопроводна и канализационна мрежа и възстановяване на пътна "
            "и тротоарна асфалтова настилка с дължина 850 м, ревизионни шахти, сградни отклонения, "
            "хидравлични изпитвания и видеоинспекция, срок 5 месеца."
        ),
        "default_months": 5,
        "default_area_m2": 850.0,
    },
}


def parse_text_schedule_prompt(
    description: str,
    preset: str | None = None,
    explicit_start_date: str | None = None,
    explicit_total_days: int | None = None,
) -> dict[str, Any]:
    """Parse a free-text Bulgarian construction prompt into structured schedule parameters."""
    preset_info = TEXT_SCHEDULE_PRESETS.get(preset or "", {})
    text = (description or preset_info.get("prompt_bg") or "").strip()
    low = text.lower()

    # 1. Extract area (кв.м. / м2) or length (м)
    area_m2 = float(preset_info.get("default_area_m2") or 250.0)
    m_area = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м|м2|м²|m2)", low)
    if m_area:
        area_m2 = float(m_area.group(1).replace(",", "."))
    else:
        m_len = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:л\.?\s*м|м\.?\s*л|метра|м\b)", low)
        if m_len:
            area_m2 = float(m_len.group(1).replace(",", "."))

    # 2. Extract duration (месеца / дни / седмици)
    total_calendar_days = explicit_total_days
    if not total_calendar_days:
        m_months = re.search(r"(\d+)\s*месец", low)
        m_days = re.search(r"(\d+)\s*(?:календарни\s+|работни\s+)?дни", low)
        m_weeks = re.search(r"(\d+)\s*седмиц", low)
        if m_days:
            total_calendar_days = max(14, int(m_days.group(1)))
        elif m_months:
            total_calendar_days = max(20, int(m_months.group(1)) * 30)
        elif m_weeks:
            total_calendar_days = max(14, int(m_weeks.group(1)) * 7)
        else:
            total_calendar_days = int(preset_info.get("default_months", 6)) * 30

    # 3. Extract start date
    start_dt = date.today()
    if explicit_start_date:
        try:
            start_dt = date.fromisoformat(explicit_start_date[:10])
        except ValueError:
            pass
    else:
        for m_name, m_num in _MONTHS_BG.items():
            if m_name in low:
                yr = date.today().year
                candidate = date(yr, m_num, 1)
                if candidate < date.today() - timedelta(days=60):
                    candidate = date(yr + 1, m_num, 1)
                start_dt = candidate
                break

    # 4. Determine project archetype
    if preset in TEXT_SCHEDULE_PRESETS:
        archetype = preset
    elif any(k in low for k in ("водопровод", "канализац", "асфалт", "улиц", "инфраструктур", "трасе")):
        archetype = "infrastructure_vik"
    elif any(k in low for k in ("апартамент", "вътрешен ремонт", "преустройство")) and "нова" not in low:
        archetype = "apartment_renovation"
    elif area_m2 >= 600 or any(k in low for k in ("многофамил", "етажа", "обществен", "корпус", "сграда")):
        archetype = "residential_building"
    else:
        archetype = "new_house"

    return {
        "text": text,
        "archetype": archetype,
        "area_m2": area_m2,
        "total_calendar_days": total_calendar_days,
        "start_date": start_dt,
    }


def build_template_positions_from_text(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    """Build synthetic BOQ-compatible phase/task definitions for ``generate_from_text``."""
    archetype = parsed["archetype"]
    area = max(50.0, float(parsed["area_m2"]))
    scale = max(0.4, min(6.0, area / 200.0))

    if archetype == "apartment_renovation":
        selected_phases = [
            ("phase_01_prep", [
                ("Обезопасяване на обекта и временно захранване", "к-т", 1, 800, 12),
            ]),
            ("phase_02_demolition", [
                ("Демонтаж на стари настилки, облицовки, врати и санитария", "м2", area, 18, 95),
                ("Извозване на строителни отпадъци до депо", "м3", round(area * 0.12, 1), 45, 40),
            ]),
            ("phase_05_masonry", [
                ("Изграждане на нови преградни зидове и отвори", "м2", round(area * 0.25, 1), 38, 55),
            ]),
            ("phase_08_vik", [
                ("Подмяна на водопроводна (ППР) и канализационна (PVC) разводка и водна проба", "м", round(area * 0.45, 1), 28, 70),
                ("Монтаж на санитарни прибори, смесители и сифони", "бр.", max(6, round(area / 18)), 145, 36),
            ]),
            ("phase_09_electro", [
                ("Полагане на нови кабелни линии СВТ, ел. табло и слаботокова мрежа", "м", round(area * 2.8, 1), 8.5, 85),
                ("Монтаж на ключове, контакти и LED осветителни тела", "бр.", max(25, round(area * 0.45)), 24, 48),
            ]),
            ("phase_10_hvac", [
                ("Монтаж на климатични сплит системи и вентилация бани", "бр.", max(3, round(area / 35)), 680, 32),
            ]),
            ("phase_11_finishes", [
                ("Направа на изравнителна циментова замазка и мазилки", "м2", area, 22, 80),
                ("Монтаж на гипсокартон по стени и окачени тавани с вата", "м2", round(area * 0.85, 1), 34, 95),
                ("Облицовка с фаянс и настилка с гранитогрес и ламинат", "м2", area, 42, 120),
                ("Фина шпакловка, грундиране и боядисване с латекс", "м2", round(area * 2.6, 1), 11.5, 90),
                ("Монтаж на интериорни врати и финално предаване", "бр.", max(4, round(area / 22)), 340, 32),
            ]),
        ]
    elif archetype == "infrastructure_vik":
        length_m = max(100.0, area)
        selected_phases = [
            ("phase_01_prep", [
                ("Откриване на строителна площадка (Акт 2), ВОБД и геодезическо трасиране", "к-т", 1, 3500, 32),
            ]),
            ("phase_02_demolition", [
                ("Рязане и разбиване на съществуваща асфалтова и тротоарна настилка", "м2", round(length_m * 2.2, 1), 16, round(length_m * 0.45)),
            ]),
            ("phase_03_earthworks", [
                ("Машинен и ръчен траншеен изкоп за тръбопроводи с укрепване", "м3", round(length_m * 2.8, 1), 19, round(length_m * 0.85)),
                ("Пясъчна подложка 15 см и обратен насип с трошен камък на пластове с уплътняване", "м3", round(length_m * 2.4, 1), 28, round(length_m * 0.75)),
            ]),
            ("phase_08_vik", [
                ("Доставка и полагане на тръби ПЕВП PE100 и PVC канализационни тръби", "м", length_m, 68, round(length_m * 1.1)),
                ("Монтаж на ревизионни шахти, спирателни кранове, хидранти и сградни отклонения", "бр.", max(10, round(length_m / 35)), 620, round(length_m * 0.5)),
                ("Хидравлично изпитване на непропускливост, дезинфекция и видеоинспекция", "м", length_m, 12, round(length_m * 0.3)),
            ]),
            ("phase_12_landscaping", [
                ("Възстановяване на пътна основа от несортиран трошен камък и бетонови бордюри", "м2", round(length_m * 2.2, 1), 26, round(length_m * 0.55)),
                ("Полагане на битумен разлив, неплътна и плътна асфалтобетонова смес", "м2", round(length_m * 2.2, 1), 44, round(length_m * 0.65)),
            ]),
        ]
    else:
        # New house or multi-storey residential/public building
        selected_phases = [
            ("phase_01_prep", [
                ("Откриване на строителна площадка с Акт 2, временна ограда и геодезия", "к-т", 1, round(2800 * scale), round(32 * scale)),
            ]),
            ("phase_03_earthworks", [
                ("Масов и фундаментен изкоп, извозване на земни маси и уплътняване на легло", "м3", round(area * 1.4, 1), 16, round(80 * scale)),
                ("Дренажен слой от трошен камък и обратен насип около фундаменти", "м3", round(area * 0.6, 1), 28, round(56 * scale)),
            ]),
            ("phase_04_structure", [
                ("Подложен бетон, кофраж, армировка и бетон за фундаменти и основи", "м3", round(area * 0.35, 1), 210, round(160 * scale)),
                ("Кофраж, армировка и бетон за вертикални елементи (колони и шайби)", "м3", round(area * 0.22, 1), 265, round(180 * scale)),
                ("Кофраж, армировка и бетон за етажни плочи, греди и стълбища (до Акт 14)", "м3", round(area * 0.42, 1), 245, round(240 * scale)),
            ]),
            ("phase_05_masonry", [
                ("Външна и вътрешна тухлена зидария Poroterm 25 см и 12 см с щурцове", "м2", round(area * 1.35, 1), 44, round(190 * scale)),
            ]),
            ("phase_06_roof_wp", [
                ("Покривна конструкция, пароизолация, топлоизолация XPS и хидроизолация", "м2", round(area * 0.55, 1), 78, round(140 * scale)),
                ("Монтаж на улуци, водосточни тръби, воронки и покривни обшивки", "м", round(area * 0.3, 1), 36, round(56 * scale)),
            ]),
            ("phase_07_facade_joinery", [
                ("Доставка и монтаж на PVC/Al дограма със стъклопакет и подпрозоречни поли", "м2", round(area * 0.22, 1), 240, round(96 * scale)),
                ("Монтаж на фасадно скеле, топлоизолационна система EPS 10 см и мазилка", "м2", round(area * 1.15, 1), 54, round(180 * scale)),
            ]),
            ("phase_08_vik", [
                ("Вътрешна водопроводна (ППР) и канализационна (PVC) инсталация и водна проба", "м", round(area * 0.9, 1), 29, round(110 * scale)),
                ("Монтаж на санитарно оборудване, сифони HL и водомерни възли", "бр.", max(8, round(area / 20)), 165, round(64 * scale)),
            ]),
            ("phase_09_electro", [
                ("Силова електроинсталация, кабелни скари, ел. табла и мълниезащита", "м", round(area * 3.5, 1), 9.5, round(130 * scale)),
                ("Слаботокова инсталация, ПИС, видеонаблюдение, ОДФ и осветителни тела", "бр.", max(30, round(area * 0.5)), 48, round(96 * scale)),
            ]),
            ("phase_10_hvac", [
                ("Отоплителна, вентилационна и климатична инсталация (въздуховоди, клапи, агрегати)", "м2", area, 46, round(110 * scale)),
            ]),
            ("phase_11_finishes", [
                ("Вътрешни варо-циментови мазилки и армирана циментова замазка", "м2", round(area * 2.1, 1), 21, round(160 * scale)),
                ("Предстенни обшивки и окачени тавани от гипсокартон и Aquapanel", "м2", round(area * 0.9, 1), 36, round(120 * scale)),
                ("Настилки от гранитогрес/паркет, стенни облицовки, шпакловка и латекс", "м2", round(area * 2.4, 1), 32, round(200 * scale)),
                ("Монтаж на интериорни и входни врати", "бр.", max(6, round(area / 20)), 360, round(56 * scale)),
            ]),
            ("phase_12_landscaping", [
                ("Вертикална планировка, тротоарни настилки, ограда и озеленяване (до Акт 15)", "м2", round(area * 0.6, 1), 52, round(96 * scale)),
            ]),
        ]

    positions: list[dict[str, Any]] = []
    sec_idx = 0
    for phase_code, tasks in selected_phases:
        sec_idx += 1
        phase = SMR_PHASE_BY_CODE[phase_code]
        # Header row
        positions.append(
            {
                "id": f"hdr-{sec_idx:02d}",
                "parent_id": None,
                "ordinal": f"{sec_idx:02d}",
                "description": phase.title_bg,
                "unit": "",
                "quantity": "0",
                "unit_rate": "0",
                "total": "0",
                "metadata_": {"is_header": True, "smr_phase_code": phase.code},
            }
        )
        for t_idx, (t_name, t_unit, t_qty, t_rate, t_lh) in enumerate(tasks, start=1):
            tot = round(float(t_qty) * float(t_rate), 2)
            positions.append(
                {
                    "id": f"task-{sec_idx:02d}-{t_idx:02d}",
                    "parent_id": None,
                    "ordinal": f"{sec_idx:02d}.{t_idx:02d}",
                    "description": t_name,
                    "unit": t_unit,
                    "quantity": str(t_qty),
                    "unit_rate": str(t_rate),
                    "total": str(tot),
                    "metadata_": {
                        "labor_hours": round(float(t_lh) / max(float(t_qty), 1.0), 4),
                        "aggregated_labor_hours": float(t_lh),
                        "smr_phase_code": phase.code,
                    },
                }
            )
    return positions


# ── Natural-Language Schedule Refinement (Режим „Доуточняване") ─────────────

_REFINE_TARGET_MAP: list[tuple[str, re.Pattern[str], re.Pattern[str]]] = [
    ("зидар", re.compile(r"зидар|тухл|газобетон|преград", re.I), re.compile(r"зидар|тухл|газобетон|преград|05", re.I)),
    ("земни", re.compile(r"земн|изкоп|насип", re.I), re.compile(r"земн|изкоп|насип|03", re.I)),
    ("конструкц", re.compile(r"конструкц|бетон|кофраж|армиров|груб\s+строеж", re.I), re.compile(r"конструкц|бетон|кофраж|армир|фундамент|04", re.I)),
    ("покрив", re.compile(r"покрив|хидроизолац", re.I), re.compile(r"покрив|хидроизолац|улук|06", re.I)),
    ("фасад", re.compile(r"фасад|дограм|топлоизолац|скеле", re.I), re.compile(r"фасад|дограм|прозор|топлоизол|07", re.I)),
    ("вик", re.compile(r"\bвик\b|водопровод|канализац|тръб", re.I), re.compile(r"\bвик\b|водопровод|канализац|сифон|шахт|08", re.I)),
    ("електро", re.compile(r"електро|кабел|слаботок|одф|освет", re.I), re.compile(r"електро|кабел|табл|освет|слаботок|одф|09", re.I)),
    ("овк", re.compile(r"\bовк?\b|вентилац|отоплен|климат", re.I), re.compile(r"\bовк?\b|вентилац|отопл|климат|въздуховод|10", re.I)),
    ("довършителни", re.compile(r"довършит|мазилк|замазк|гипсокартон|боя|настилк|плочк", re.I), re.compile(r"довършит|мазилк|замазк|гипсокартон|боя|шпаклов|фаянс|гранитогрес|11", re.I)),
    ("озеленяване", re.compile(r"озелен|паркоустр|вертикална|асфалт|тротоар", re.I), re.compile(r"озелен|паркоустр|вертикалн|асфалт|бордюр|тротоар|12", re.I)),
    ("демонтаж", re.compile(r"демонтаж|разруш|разбиван", re.I), re.compile(r"демонтаж|разруш|разбиван|02", re.I)),
]


def parse_refinement_instruction(instruction: str) -> dict[str, Any]:
    """Parse a Bulgarian/English schedule refinement instruction into an executable action."""
    text = (instruction or "").strip()
    low = text.lower()

    # Target activity filter
    target_rx: re.Pattern[str] | None = None
    target_label = "всички задачи"
    for label, prompt_rx, act_rx in _REFINE_TARGET_MAP:
        if prompt_rx.search(low):
            target_rx = act_rx
            target_label = label
            break

    # Extract numeric value
    m_pct = re.search(r"([+-]?\d+(?:[.,]\d+)?)\s*%", low)
    m_days = re.search(r"([+-]?\d+)\s*(?:работни\s+|календарни\s+)?(?:дни|ден|days?|d\b)", low)
    m_workers = re.search(r"([+-]?\d+)\s*(?:работник|работници|човека|бр\.?\s*работ)", low)

    is_decrease = any(w in low for w in ("намали", "съкрати", "свий", "извади", "ускори", "reduce", "shorten", "decrease"))
    is_increase = any(w in low for w in ("увеличи", "удължи", "добави", "разшири", "increase", "extend", "add"))
    is_shift = any(w in low for w in ("измести", "премести", "отложи", "shift", "move", "delay"))

    if m_workers:
        delta_w = int(m_workers.group(1))
        if is_decrease and delta_w > 0:
            delta_w = -delta_w
        return {
            "action": "adjust_workers",
            "delta_workers": delta_w,
            "target_rx": target_rx,
            "target_label": target_label,
            "instruction": text,
        }

    if is_shift and m_days:
        delta_d = int(m_days.group(1))
        if any(w in low for w in ("назад", "по-рано", "earlier")) and delta_d > 0:
            delta_d = -delta_d
        return {
            "action": "shift_dates",
            "delta_days": delta_d,
            "target_rx": target_rx,
            "target_label": target_label,
            "instruction": text,
        }

    if m_pct:
        pct = float(m_pct.group(1).replace(",", "."))
        if is_decrease and pct > 0:
            pct = -pct
        return {
            "action": "scale_duration_pct",
            "pct": pct,
            "target_rx": target_rx,
            "target_label": target_label,
            "instruction": text,
        }

    if m_days:
        val_d = int(m_days.group(1))
        if any(w in low for w in ("до ", "общо ", "срок ")) and target_rx is None:
            return {
                "action": "fit_total_days",
                "total_days": max(5, abs(val_d)),
                "target_rx": None,
                "target_label": "целия график",
                "instruction": text,
            }
        if is_decrease and val_d > 0:
            val_d = -val_d
        return {
            "action": "adjust_duration_days",
            "delta_days": val_d,
            "target_rx": target_rx,
            "target_label": target_label,
            "instruction": text,
        }

    # Default: if user said "ускори" / "съкрати" without number -> -15%, else +2 days
    if is_decrease:
        return {
            "action": "scale_duration_pct",
            "pct": -15.0,
            "target_rx": target_rx,
            "target_label": target_label,
            "instruction": text,
        }
    return {
        "action": "adjust_duration_days",
        "delta_days": 2,
        "target_rx": target_rx,
        "target_label": target_label,
        "instruction": text,
    }


# ── Synchronized Histograms & Linear Schedule Analytics ─────────────────────


def compute_linear_schedule_analytics(
    activities: list[Any],
    bucket: str = "week",
    work_days_set: set[int] | None = None,
) -> dict[str, Any]:
    """Compute time-phased Workforce, Machinery, Labor-Hours, and EUR Cost histograms.

    Powers both the interactive ``Линеен график`` UI (``4.webp`` & ``5.jpg``) and
    the multi-sheet Bulgarian Tender Excel export.
    """
    w_days = work_days_set or {0, 1, 2, 3, 4}
    leaf_tasks = []
    all_starts: list[date] = []
    all_ends: list[date] = []

    for a in activities:
        atype = getattr(a, "activity_type", None) or (a.get("activity_type") if isinstance(a, dict) else "task")
        s_str = str(getattr(a, "start_date", None) or (a.get("start_date") if isinstance(a, dict) else ""))[:10]
        e_str = str(getattr(a, "end_date", None) or (a.get("end_date") if isinstance(a, dict) else ""))[:10]
        try:
            sd = date.fromisoformat(s_str)
            ed = date.fromisoformat(e_str)
        except ValueError:
            continue
        if ed < sd:
            ed = sd
        all_starts.append(sd)
        all_ends.append(ed)
        if atype == "task":
            leaf_tasks.append((a, sd, ed))

    if not all_starts or not all_ends:
        today = date.today()
        return {
            "bucket": bucket,
            "start_date": today.isoformat(),
            "end_date": today.isoformat(),
            "calendar_days": 0,
            "working_days": 0,
            "peak_workers": 0,
            "avg_workers": 0.0,
            "total_labor_hours": 0.0,
            "peak_machinery": 0,
            "total_machinery_shifts": 0.0,
            "total_cost_eur": 0.0,
            "critical_tasks_count": 0,
            "compliance_score_pct": 100.0,
            "compliance_checks": [],
            "periods": [],
        }

    min_start = min(all_starts)
    max_end = max(all_ends)
    cal_days = (max_end - min_start).days + 1

    # Auto-pick bucket granularity if needed so we have 8..45 columns (like 4.webp)
    effective_bucket = bucket
    if effective_bucket == "auto":
        if cal_days <= 45:
            effective_bucket = "day"
        elif cal_days <= 240:
            effective_bucket = "week"
        else:
            effective_bucket = "month"

    # Build period windows: list of (idx, label, short_label, p_start, p_end)
    periods_meta: list[tuple[int, str, str, date, date]] = []
    cur = min_start
    p_idx = 0
    while cur <= max_end:
        p_idx += 1
        if effective_bucket == "day":
            p_end = cur
            d_s = (cur - min_start).days + 1
            lbl = f"Ден {d_s}"
            short_lbl = f"Д{d_s}"
        elif effective_bucket == "month":
            p_end = min(max_end, cur + timedelta(days=29))
            d_s = (cur - min_start).days + 1
            d_e = (p_end - min_start).days + 1
            lbl = f"Месец {p_idx} (Ден {d_s}–{d_e})"
            short_lbl = f"М{p_idx}"
        else:
            # week (7 days)
            p_end = min(max_end, cur + timedelta(days=6))
            d_s = (cur - min_start).days + 1
            d_e = (p_end - min_start).days + 1
            lbl = f"Седмица {p_idx} (Ден {d_s}–{d_e})"
            short_lbl = f"С{p_idx} (Д{d_s}-{d_e})"
        periods_meta.append((p_idx, lbl, short_lbl, cur, p_end))
        cur = p_end + timedelta(days=1)

    # Pre-extract per-task daily demand
    task_demands: list[dict[str, Any]] = []
    total_lh_all = 0.0
    total_cost_all = 0.0
    total_mach_shifts_all = 0.0

    for a, sd, ed in leaf_tasks:
        meta = (getattr(a, "metadata_", None) or getattr(a, "metadata", None) or (a.get("metadata") if isinstance(a, dict) else {}) or {})
        name = getattr(a, "name", None) or (a.get("name") if isinstance(a, dict) else "")
        dur = int(getattr(a, "duration_days", None) or (a.get("duration_days") if isinstance(a, dict) else 1) or 1)
        cost_raw = getattr(a, "cost_planned", None)
        if cost_raw is None and isinstance(a, dict):
            cost_raw = a.get("cost_planned")
        if cost_raw is None:
            cost_raw = meta.get("cost_planned_eur", 0.0)
        cost_val = _safe_float(cost_raw)

        # Count working days in [sd, ed]
        w_dates: list[date] = []
        d_cur = sd
        while d_cur <= ed:
            if d_cur.weekday() in w_days:
                w_dates.append(d_cur)
            d_cur += timedelta(days=1)
        if not w_dates:
            w_dates = [sd]
        n_wd = len(w_dates)

        # Derive or read workers, labor_hours, machinery
        workers = int(meta.get("workers_count") or 0)
        lh = _safe_float(meta.get("labor_hours_total") or meta.get("aggregated_labor_hours"))
        machinery = meta.get("machinery")
        if workers <= 0 or not machinery:
            derived = derive_task_crew_and_machinery(
                description=name,
                unit=meta.get("unit"),
                quantity=_safe_float(meta.get("quantity") or 1),
                duration_days=max(dur, n_wd),
                pos_meta=meta,
            )
            if workers <= 0:
                workers = derived["workers_count"]
            if lh <= 0:
                lh = derived["labor_hours"]
            if not machinery:
                machinery = derived["machinery"]

        if lh <= 0:
            lh = round(workers * n_wd * 8.0, 1)

        mach_per_day = sum(int(m.get("count") or 1) for m in (machinery or []))
        mach_by_type = {str(m.get("name")): int(m.get("count") or 1) for m in (machinery or []) if m.get("name")}

        total_lh_all += lh
        total_cost_all += cost_val
        total_mach_shifts_all += mach_per_day * n_wd

        task_demands.append(
            {
                "work_dates": set(w_dates),
                "n_wd": n_wd,
                "workers": workers,
                "lh_per_day": lh / n_wd,
                "cost_per_day": cost_val / n_wd,
                "mach_per_day": mach_per_day,
                "mach_by_type": mach_by_type,
            }
        )

    # Walk day-by-day across [min_start, max_end] to compute exact daily totals
    daily_workers: dict[date, int] = {}
    daily_mach: dict[date, int] = {}
    total_work_days = 0
    d_cursor = min_start
    while d_cursor <= max_end:
        if d_cursor.weekday() in w_days:
            total_work_days += 1
        w_sum = 0
        m_sum = 0
        for td in task_demands:
            if d_cursor in td["work_dates"]:
                w_sum += td["workers"]
                m_sum += td["mach_per_day"]
        daily_workers[d_cursor] = w_sum
        daily_mach[d_cursor] = m_sum
        d_cursor += timedelta(days=1)

    # Aggregate into period buckets
    periods_out: list[dict[str, Any]] = []
    cum_cost = 0.0
    for p_idx, lbl, short_lbl, ps, pe in periods_meta:
        p_workers_days: list[int] = []
        p_mach_days: list[int] = []
        p_lh = 0.0
        p_cost = 0.0
        p_mach_shifts = 0.0
        p_mach_types: dict[str, float] = {}

        dc = ps
        while dc <= pe:
            if daily_workers.get(dc, 0) > 0:
                p_workers_days.append(daily_workers[dc])
            if daily_mach.get(dc, 0) > 0:
                p_mach_days.append(daily_mach[dc])
            for td in task_demands:
                if dc in td["work_dates"]:
                    p_lh += td["lh_per_day"]
                    p_cost += td["cost_per_day"]
                    p_mach_shifts += td["mach_per_day"]
                    for m_name, m_cnt in td["mach_by_type"].items():
                        p_mach_types[m_name] = round(p_mach_types.get(m_name, 0.0) + m_cnt, 1)
            dc += timedelta(days=1)

        cum_cost += p_cost
        avg_w = round(sum(p_workers_days) / len(p_workers_days), 1) if p_workers_days else 0.0
        peak_w = max(p_workers_days) if p_workers_days else 0
        peak_m = max(p_mach_days) if p_mach_days else 0

        periods_out.append(
            {
                "index": p_idx,
                "label": lbl,
                "short_label": short_lbl,
                "start_date": ps.isoformat(),
                "end_date": pe.isoformat(),
                "workers_avg": avg_w,
                "workers_peak": peak_w,
                "labor_hours": round(p_lh, 1),
                "machinery_peak": peak_m,
                "machinery_shifts": round(p_mach_shifts, 1),
                "machinery_by_type": p_mach_types,
                "planned_cost_eur": round(p_cost, 2),
                "cumulative_cost_eur": round(cum_cost, 2),
            }
        )

    active_worker_days = [v for v in daily_workers.values() if v > 0]
    peak_workers = max(active_worker_days) if active_worker_days else 0
    avg_workers = round(sum(active_worker_days) / len(active_worker_days), 1) if active_worker_days else 0.0
    active_mach_days = [v for v in daily_mach.values() if v > 0]
    peak_mach = max(active_mach_days) if active_mach_days else 0

    crit_count = sum(
        1
        for a, _, _ in leaf_tasks
        if bool(getattr(a, "is_critical", False) or (a.get("is_critical") if isinstance(a, dict) else False))
    )

    # Schedule quality / compliance checks (like Image 11: Sensei Schedule Analyzer)
    zero_dur_count = sum(1 for a, _, _ in leaf_tasks if (getattr(a, "duration_days", 0) or 0) <= 0)
    unlinked_count = 0
    for a, _, _ in leaf_tasks:
        deps = getattr(a, "dependencies", None) or (a.get("dependencies") if isinstance(a, dict) else []) or []
        if not deps:
            unlinked_count += 1
    # First root task is allowed to have 0 predecessors
    orphan_tasks = max(0, unlinked_count - 1)
    overload_Ratio = (peak_workers / max(avg_workers, 1.0)) if avg_workers > 0 else 1.0
    checks = [
        {
            "code": "valid_durations",
            "title_bg": "Валидна технологична продължителност (> 0 дни)",
            "passed": zero_dur_count == 0,
            "detail_bg": f"{len(leaf_tasks) - zero_dur_count}/{len(leaf_tasks)} задачи с валидна продължителност",
        },
        {
            "code": "network_logic",
            "title_bg": "Технологична обвързаност (FS / SS зависимости)",
            "passed": orphan_tasks <= max(1, len(leaf_tasks) // 5),
            "detail_bg": f"{len(leaf_tasks) - orphan_tasks}/{len(leaf_tasks)} обвързани задачи в мрежата",
        },
        {
            "code": "workforce_balance",
            "title_bg": "Равномерност на работната ръка (Пик / Средно <= 2.5x)",
            "passed": overload_Ratio <= 2.5,
            "detail_bg": f"Пик {peak_workers} раб. / Средно {avg_workers} раб. ({overload_Ratio:.2f}x)",
        },
        {
            "code": "critical_path",
            "title_bg": "Изчислен Критичен път (CPM) и ресурсна обезпеченост",
            "passed": len(leaf_tasks) > 0,
            "detail_bg": f"{crit_count} критични задачи, {round(total_lh_all)} ч.ч., {round(total_mach_shifts_all)} мсм",
        },
    ]
    passed_cnt = sum(1 for c in checks if c["passed"])
    compliance_pct = round((passed_cnt / len(checks)) * 100.0, 1)

    return {
        "bucket": effective_bucket,
        "start_date": min_start.isoformat(),
        "end_date": max_end.isoformat(),
        "calendar_days": cal_days,
        "working_days": total_work_days,
        "peak_workers": peak_workers,
        "avg_workers": avg_workers,
        "total_labor_hours": round(total_lh_all, 1),
        "peak_machinery": peak_mach,
        "total_machinery_shifts": round(total_mach_shifts_all, 1),
        "total_cost_eur": round(total_cost_all, 2),
        "critical_tasks_count": crit_count,
        "compliance_score_pct": compliance_pct,
        "compliance_checks": checks,
        "periods": periods_out,
    }


# ── Styled Bulgarian Tender Excel (.xlsx) Export ────────────────────────────


def build_linear_schedule_xlsx(
    schedule_name: str,
    project_name: str,
    activities: list[Any],
    analytics: dict[str, Any],
) -> bytes:
    """Generate a two-sheet Bulgarian Tender Excel workbook:
    1. ``Линеен График`` (Table + colored Gantt cells + bottom resource rows + Legend)
    2. ``Работна ръка и Механизация`` (Period table + native BarCharts for Workforce, Machinery & Hours)
    """
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Линеен График"

    periods = analytics.get("periods") or []
    fixed_cols = 10  # №, Код, СМР / Дейност, Дни, Начало, Край, Раб., Часове, Механизация, Стойност EUR
    total_cols = fixed_cols + len(periods)

    thin = Side(border_style="thin", color="CBD5E1")
    border_all = Border(left=thin, right=thin, top=thin, bottom=thin)

    fill_title = PatternFill("solid", fgColor="0F172A")
    fill_hdr = PatternFill("solid", fgColor="1E293B")
    fill_summary_row = PatternFill("solid", fgColor="F1F5F9")
    fill_summary_bar = PatternFill("solid", fgColor="1E293B")
    fill_crit_bar = PatternFill("solid", fgColor="DC2626")
    fill_task_bar = PatternFill("solid", fgColor="2563EB")
    fill_ms_bar = PatternFill("solid", fgColor="F59E0B")
    fill_footer = PatternFill("solid", fgColor="EFF6FF")

    font_title = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    font_hdr = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    font_summary = Font(name="Calibri", size=10, bold=True, color="0F172A")
    font_task = Font(name="Calibri", size=10, bold=False, color="0F172A")
    font_bar = Font(name="Calibri", size=8, bold=True, color="FFFFFF")

    # Determine min_start so we can render relative Day numbers (Ден 1 .. Ден N) instead of calendar dates
    all_s_dates: list[date] = []
    for act in activities:
        is_d = isinstance(act, dict)
        ss = str((act.get("start_date") if is_d else getattr(act, "start_date", "")) or "")[:10]
        try:
            all_s_dates.append(date.fromisoformat(ss))
        except ValueError:
            pass
    base_d0 = min(all_s_dates) if all_s_dates else date.today()
    cal_days_tot = int(analytics.get("calendar_days") or 120)

    def _rel_day_num(iso_str: str) -> int:
        try:
            d_obj = date.fromisoformat(str(iso_str)[:10])
            return max(1, (d_obj - base_d0).days + 1)
        except ValueError:
            return 1

    # Row 1: Title Banner (no calendar dates — relative Ден 1 ÷ Ден N)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(total_cols, 12))
    c_title = ws.cell(
        row=1,
        column=1,
        value=(
            f'ОБЕКТ: "{project_name or schedule_name}"   —   ЛИНЕЕН КАЛЕНДАРЕН ГРАФИК '
            f'(Ден 1 ÷ Ден {cal_days_tot}, '
            f'Общ срок: {cal_days_tot} кал. дни, '
            f'Средно {analytics.get("avg_workers", 0)} раб. / Пик {analytics.get("peak_workers", 0)} раб.)'
        ),
    )
    c_title.fill = fill_title
    c_title.font = font_title
    c_title.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 28

    # Row 2: Column Headers
    headers = [
        "ID",
        "Код",
        "СМР / Наименование на дейността",
        "Дни",
        "Начало",
        "Край",
        "Раб. (бр.)",
        "Часове",
        "Механизация и Бригада",
        "Стойност (EUR)",
    ] + [p["short_label"] for p in periods]

    ws.row_dimensions[2].height = 24
    for col_i, h_text in enumerate(headers, start=1):
        cell = ws.cell(row=2, column=col_i, value=h_text)
        cell.fill = fill_hdr
        cell.font = font_hdr
        cell.alignment = Alignment(horizontal="center" if col_i != 3 else "left", vertical="center", wrap_text=True)
        cell.border = border_all

    # Activity Rows
    row_cursor = 3
    for idx, act in enumerate(activities, start=1):
        is_dict = isinstance(act, dict)
        atype = (act.get("activity_type") if is_dict else getattr(act, "activity_type", "task")) or "task"
        name = (act.get("name") if is_dict else getattr(act, "name", "")) or ""
        wbs = (act.get("wbs_code") if is_dict else getattr(act, "wbs_code", "")) or str(idx)
        s_str = str((act.get("start_date") if is_dict else getattr(act, "start_date", "")) or "")[:10]
        e_str = str((act.get("end_date") if is_dict else getattr(act, "end_date", "")) or "")[:10]
        dur = int((act.get("duration_days") if is_dict else getattr(act, "duration_days", 0)) or 0)
        is_crit = bool((act.get("is_critical") if is_dict else getattr(act, "is_critical", False)))
        meta = (
            (act.get("metadata_") or act.get("metadata"))
            if is_dict
            else (getattr(act, "metadata_", None) or getattr(act, "metadata", None))
        ) or {}
        workers = int(meta.get("workers_count") or 0)
        lh = _safe_float(meta.get("labor_hours_total") or meta.get("aggregated_labor_hours"))
        mach_lbl = str(meta.get("machinery_label") or "")
        raw_cost = (act.get("cost_planned") if is_dict else getattr(act, "cost_planned", None))
        cost_val = _safe_float(raw_cost if raw_cost is not None else meta.get("cost_planned_eur") or 0.0)
        if atype == "task" and (workers <= 0 or not mach_lbl):
            derived_cm = derive_task_crew_and_machinery(name, None, max(1.0, cost_val / 50.0), max(1, dur), meta)
            if workers <= 0:
                workers = int(derived_cm["workers_count"])
            if lh <= 0:
                lh = float(derived_cm["labor_hours"])
            if not mach_lbl:
                mach_lbl = str(derived_cm["machinery_label"])

        is_sum = atype == "summary"
        is_ms = atype == "milestone"
        row_font = font_summary if is_sum else font_task

        s_day = _rel_day_num(s_str)
        e_day = max(s_day, _rel_day_num(e_str))
        cal_dur = 0 if is_ms else (e_day - s_day + 1)

        vals = [
            idx,
            wbs,
            name if is_sum or is_ms else f"   {name}",
            cal_dur,
            f"Ден {s_day}",
            f"Ден {e_day}",
            f"Средно {workers}" if is_sum and workers > 0 else (workers if workers > 0 else ""),
            round(lh, 1) if lh > 0 else "",
            mach_lbl,
            round(cost_val, 2) if cost_val > 0 else "",
        ]
        ws.row_dimensions[row_cursor].height = 20
        for col_i, val in enumerate(vals, start=1):
            c = ws.cell(row=row_cursor, column=col_i, value=val)
            c.font = row_font
            c.border = border_all
            if is_sum:
                c.fill = fill_summary_row
            if col_i in (1, 2, 4, 5, 6, 7):
                c.alignment = Alignment(horizontal="center", vertical="center")
            elif col_i in (8, 10):
                c.alignment = Alignment(horizontal="right", vertical="center")
                if col_i == 10 and isinstance(val, (int, float)):
                    c.number_format = "#,##0.00"
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

        # Color Gantt Period Cells
        try:
            act_s = date.fromisoformat(s_str)
            act_e = date.fromisoformat(e_str)
        except ValueError:
            act_s = act_e = None

        for p_offset, p in enumerate(periods):
            p_col = fixed_cols + 1 + p_offset
            gc = ws.cell(row=row_cursor, column=p_col, value="")
            gc.border = border_all
            if is_sum:
                gc.fill = fill_summary_row
            if act_s and act_e:
                ps = date.fromisoformat(p["start_date"])
                pe = date.fromisoformat(p["end_date"])
                if act_s <= pe and act_e >= ps:
                    if is_ms:
                        gc.fill = fill_ms_bar
                        gc.value = "◆"
                        gc.font = font_bar
                        gc.alignment = Alignment(horizontal="center", vertical="center")
                    elif is_sum:
                        gc.fill = fill_summary_bar
                    elif is_crit:
                        gc.fill = fill_crit_bar
                        if workers > 0:
                            gc.value = workers
                            gc.font = font_bar
                            gc.alignment = Alignment(horizontal="center", vertical="center")
                    else:
                        gc.fill = fill_task_bar
                        if workers > 0:
                            gc.value = workers
                            gc.font = font_bar
                            gc.alignment = Alignment(horizontal="center", vertical="center")

        row_cursor += 1

    # Bottom Summary Rows (like 4.webp: Работници, Часове, Механизация, Разходи)
    footer_specs = [
        ("Работници (Пик бр./ден)", "workers_peak", analytics.get("peak_workers", 0), "#,##0"),
        ("Трудови часове (ч.ч.)", "labor_hours", analytics.get("total_labor_hours", 0.0), "#,##0.0"),
        ("Механизация (мсм)", "machinery_shifts", analytics.get("total_machinery_shifts", 0.0), "#,##0.0"),
        ("Планирани разходи (EUR)", "planned_cost_eur", analytics.get("total_cost_eur", 0.0), "#,##0.00"),
    ]
    for f_label, f_key, f_tot, num_fmt in footer_specs:
        ws.row_dimensions[row_cursor].height = 20
        for col_i in range(1, fixed_cols + 1):
            fc = ws.cell(row=row_cursor, column=col_i, value="")
            fc.fill = fill_footer
            fc.font = font_summary
            fc.border = border_all
        ws.cell(row=row_cursor, column=3, value=f_label)
        tot_cell = ws.cell(row=row_cursor, column=10, value=f_tot)
        tot_cell.number_format = num_fmt
        tot_cell.alignment = Alignment(horizontal="right", vertical="center")
        for p_offset, p in enumerate(periods):
            p_col = fixed_cols + 1 + p_offset
            pc = ws.cell(row=row_cursor, column=p_col, value=p.get(f_key, 0))
            pc.fill = fill_footer
            pc.font = font_summary
            pc.border = border_all
            pc.number_format = num_fmt
            pc.alignment = Alignment(horizontal="center", vertical="center")
        row_cursor += 1

    # Legend Row (like 3.jpg: ЛЕГЕНДА: Задача | Критичен път | Събитие | Етап)
    row_cursor += 1
    ws.cell(row=row_cursor, column=2, value="ЛЕГЕНДА:").font = font_summary
    legend_items = [
        (3, "Задача (СМР)", fill_task_bar),
        (5, "Критичен път (CPM)", fill_crit_bar),
        (7, "Етап / Част СМР", fill_summary_bar),
        (9, "Събитие (Акт 2/14/15) ◆", fill_ms_bar),
    ]
    for l_col, l_text, l_fill in legend_items:
        lc = ws.cell(row=row_cursor, column=l_col, value=l_text)
        lc.fill = l_fill
        lc.font = font_bar
        lc.alignment = Alignment(horizontal="center", vertical="center")

    # Column widths
    col_widths = {1: 5, 2: 9, 3: 48, 4: 8, 5: 12, 6: 12, 7: 11, 8: 11, 9: 34, 10: 15}
    for col_i, w in col_widths.items():
        ws.column_dimensions[get_column_letter(col_i)].width = w
    for p_offset in range(len(periods)):
        ws.column_dimensions[get_column_letter(fixed_cols + 1 + p_offset)].width = 6.5

    # ── Sheet 2: Диаграма на работната ръка и механизацията ──────────────────
    ws2 = wb.create_sheet(title="Работна ръка и Механизация")
    ws2_headers = [
        "Период",
        "Начало",
        "Край",
        "Работници Средно (бр.)",
        "Работници Пик (бр.)",
        "Трудови часове (ч.ч.)",
        "Механизация Пик (бр.)",
        "Механизация (мсм)",
        "Разходи за периода (EUR)",
        "Натрупани разходи (EUR)",
    ]
    for col_i, h_text in enumerate(ws2_headers, start=1):
        c = ws2.cell(row=1, column=col_i, value=h_text)
        c.fill = fill_hdr
        c.font = font_hdr
        c.border = border_all
        ws2.column_dimensions[get_column_letter(col_i)].width = 20

    for r_i, p in enumerate(periods, start=2):
        p_s_day = _rel_day_num(p["start_date"])
        p_e_day = _rel_day_num(p["end_date"])
        row_vals = [
            p["label"],
            f"Ден {p_s_day}",
            f"Ден {p_e_day}",
            p["workers_avg"],
            p["workers_peak"],
            p["labor_hours"],
            p["machinery_peak"],
            p["machinery_shifts"],
            p["planned_cost_eur"],
            p["cumulative_cost_eur"],
        ]
        for col_i, val in enumerate(row_vals, start=1):
            c = ws2.cell(row=r_i, column=col_i, value=val)
            c.font = font_task
            c.border = border_all

    if len(periods) >= 1:
        max_r = 1 + len(periods)
        cats = Reference(ws2, min_col=1, min_row=2, max_row=max_r)

        # Chart 1: Диаграма на работната ръка (Workforce Histogram)
        chart_w = BarChart()
        chart_w.type = "col"
        chart_w.title = "Диаграма на работната ръка (бр. работници)"
        chart_w.y_axis.title = "Работници (бр.)"
        chart_w.x_axis.title = "Период"
        data_w = Reference(ws2, min_col=4, max_col=5, min_row=1, max_row=max_r)
        chart_w.add_data(data_w, titles_from_data=True)
        chart_w.set_categories(cats)
        chart_w.width = 22
        chart_w.height = 11
        ws2.add_chart(chart_w, "L2")

        # Chart 2: Диаграма на механизацията (Machinery Histogram)
        chart_m = BarChart()
        chart_m.type = "col"
        chart_m.title = "Диаграма на механизацията (мсм и пик машини)"
        chart_m.y_axis.title = "Машиносмени / Машини"
        chart_m.x_axis.title = "Период"
        data_m = Reference(ws2, min_col=7, max_col=8, min_row=1, max_row=max_r)
        chart_m.add_data(data_m, titles_from_data=True)
        chart_m.set_categories(cats)
        chart_m.width = 22
        chart_m.height = 11
        ws2.add_chart(chart_m, "L24")

    # ── Sheet 3: Дневен Гант (като в програмата) ───────────────────────────
    # Continuous day-scale timeline: month merge row + day-number row +
    # one colored cell per calendar day — the continuous view the UI shows
    # (Sheet 1 fills whole period buckets; this one mirrors screen 1:1).
    ws3 = wb.create_sheet(title="График (UI)")
    try:
        g_d0 = date.fromisoformat(str(analytics.get("start_date", ""))[:10])
        g_d1 = date.fromisoformat(str(analytics.get("end_date", ""))[:10])
    except ValueError:
        g_d0 = g_d1 = None
    if g_d0 and g_d1 and g_d1 >= g_d0:
        g_days = min((g_d1 - g_d0).days + 1, 400)
    elif periods:
        g_d0 = date.fromisoformat(periods[0]["start_date"])
        g_d1 = date.fromisoformat(periods[-1]["end_date"])
        g_days = min((g_d1 - g_d0).days + 1, 400)
    else:
        g_days = 0
    day_list = [g_d0 + timedelta(days=i) for i in range(g_days)]

    g_fixed = 5  # № | Дейност | Дни | Начало | Край
    g_total = g_fixed + g_days
    if g_days:
        # Title banner (relative Ден 1 ÷ Ден N)
        ws3.merge_cells(start_row=1, start_column=1,
                        end_row=1, end_column=max(g_total, 10))
        c3 = ws3.cell(
            row=1, column=1,
            value=(f'ОБЕКТ: "{project_name or schedule_name}"   —   '
                   f'ГРАФИК ПО ДНИ (Ден 1 ÷ Ден {g_days} — {g_days} календарни дни)'))
        c3.fill = fill_title
        c3.font = font_title
        c3.alignment = Alignment(horizontal="left", vertical="center")
        ws3.row_dimensions[1].height = 26

        # Fixed-col headers (merged over month + day rows)
        g_hdrs = ["№", "Дейност", "Дни", "Начало", "Край"]
        for col_i, h in enumerate(g_hdrs, start=1):
            ws3.merge_cells(start_row=2, start_column=col_i,
                            end_row=3, end_column=col_i)
            c = ws3.cell(row=2, column=col_i, value=h)
            c.fill = fill_hdr
            c.font = font_hdr
            c.alignment = Alignment(horizontal="center",
                                    vertical="center", wrap_text=True)
            c.border = border_all

        # 30-day Month tier (Месец 1 (Ден 1-30), Месец 2 (Ден 31-60), ...)
        m_start = 0
        m_idx = 0
        while m_start < g_days:
            m_idx += 1
            m_end = min(g_days - 1, m_start + 29)
            c0, c1 = g_fixed + 1 + m_start, g_fixed + 1 + m_end
            if c1 > c0:
                ws3.merge_cells(start_row=2, start_column=c0,
                                end_row=2, end_column=c1)
            mc = ws3.cell(row=2, column=c0,
                          value=f"Месец {m_idx} (Ден {m_start + 1}–{m_end + 1})")
            mc.fill = fill_hdr
            mc.font = font_hdr
            mc.alignment = Alignment(horizontal="center", vertical="center")
            for cc in range(c0, c1 + 1):
                ws3.cell(row=2, column=cc).border = border_all
                ws3.cell(row=2, column=cc).fill = fill_hdr
            m_start = m_end + 1

        # Day-number tier (1 .. g_days)
        for i, _d in enumerate(day_list):
            dc = ws3.cell(row=3, column=g_fixed + 1 + i, value=i + 1)
            dc.fill = fill_hdr
            dc.font = Font(name="Calibri", size=7, bold=True, color="FFFFFF")
            dc.alignment = Alignment(horizontal="center", vertical="center")
            dc.border = border_all
            ws3.column_dimensions[get_column_letter(g_fixed + 1 + i)].width = 2.8
        ws3.row_dimensions[2].height = 16
        ws3.row_dimensions[3].height = 14

        # Activity rows — one filled cell per calendar day in span
        g_row = 4
        for idx, act in enumerate(activities, start=1):
            is_dict = isinstance(act, dict)
            atype = (act.get("activity_type") if is_dict
                     else getattr(act, "activity_type", "task")) or "task"
            name = (act.get("name") if is_dict
                    else getattr(act, "name", "")) or ""
            s_str = str((act.get("start_date") if is_dict
                         else getattr(act, "start_date", "")) or "")[:10]
            e_str = str((act.get("end_date") if is_dict
                         else getattr(act, "end_date", "")) or "")[:10]
            dur = int((act.get("duration_days") if is_dict
                       else getattr(act, "duration_days", 0)) or 0)
            is_crit = bool((act.get("is_critical") if is_dict
                            else getattr(act, "is_critical", False)))
            is_sum = atype == "summary"
            is_ms = atype == "milestone"
            try:
                a_s, a_e = date.fromisoformat(s_str), date.fromisoformat(e_str)
            except ValueError:
                a_s = a_e = None

            s_d_num = _rel_day_num(s_str)
            e_d_num = max(s_d_num, _rel_day_num(e_str))
            cal_dur_g = 0 if is_ms else (e_d_num - s_d_num + 1)

            row_font = font_summary if is_sum else font_task
            for col_i, val in enumerate(
                    [idx, (name if is_sum or is_ms else f"   {name}"),
                     cal_dur_g, f"Ден {s_d_num}", f"Ден {e_d_num}"], start=1):
                c = ws3.cell(row=g_row, column=col_i, value=val)
                c.font = row_font
                c.border = border_all
                c.alignment = Alignment(
                    horizontal="left" if col_i == 2 else "center",
                    vertical="center")
                if is_sum:
                    c.fill = fill_summary_row
            ws3.row_dimensions[g_row].height = 16

            if a_s and a_e:
                bar_fill = (fill_ms_bar if is_ms else fill_summary_bar
                            if is_sum else fill_crit_bar if is_crit
                            else fill_task_bar)
                labeled = False
                for i, d in enumerate(day_list):
                    if a_s <= d <= a_e:
                        gc = ws3.cell(row=g_row,
                                      column=g_fixed + 1 + i)
                        gc.fill = bar_fill
                        gc.border = border_all
                        if is_ms:
                            gc.value = "◆"
                            gc.font = font_bar
                            gc.alignment = Alignment(horizontal="center",
                                                     vertical="center")
                        elif not labeled:
                            gc.value = f"{dur}д"
                            gc.font = font_bar
                            gc.alignment = Alignment(horizontal="center",
                                                     vertical="center")
                            labeled = True
            g_row += 1

        # Column widths for fixed block
        for col_i, w in {1: 5, 2: 46, 3: 7, 4: 11, 5: 11}.items():
            ws3.column_dimensions[get_column_letter(col_i)].width = w
        ws3.freeze_panes = "F4"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
