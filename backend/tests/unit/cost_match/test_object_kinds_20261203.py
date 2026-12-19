"""Vocab round 2 on ``rel3000test`` (operator, 2026-12-03): "asked the price of pears, we price pears - not
stones from Mars". Measured on the bill: inside ONE object family rows that name another thing voted the
price (a plug for a coupling sleeve, a floodlight for a street luminaire, a kitchen cabinet for a switchboard).

A family may now declare KINDS - the different things it holds. Two rows of one family that both name a kind
and share none are different objects; a row that names no kind is the genus and stays compatible. Every case
below is a line of the bill or a corpus row that voted on one."""

from __future__ import annotations

import pytest

from app.modules.cost_match.gate import gate
from app.modules.cost_match.sign import sign


def _kinds(text: str) -> set[str]:
    return set(sign(text, None).object_kinds)


def _veto(a: str, b: str, unit: str | None = None) -> str | None:
    return gate(sign(a, unit), sign(b, unit)).veto


@pytest.mark.parametrize("text, family, kinds", [
    ("Доставка и монтаж на ПЕВП ел.зав.муфа 32 PN10", "coupling", {"sleeve"}),
    ("доставка и монтаж на певп ел.зав.тапа 32 pn10", "coupling", {"plug"}),
    ("Доставка и монтаж на Свободен фланец Ф 50/63 PN10", "coupling", {"flange"}),
    ("Доставка и монтаж на ПЕВП Предфланшова връзка ПФВ 63 PN10", "coupling", {"stub_end"}),
    ("Доставка и монтаж на Фланшов накрайник за РЕ100 PN10 Ø 63", "coupling", {"stub_end"}),
    ("ДОСТАВКА И МОНТАЖ НА УЛИЧНО ОСВЕТИТЕЛНО ТЯЛО LED 50W 148ml/W", "luminaire", {"street"}),
    ("Доставка и монтаж на прожекторно осветително тяло за фасадно осветление с LED 50W", "luminaire", {"flood"}),
    ("Доставка и монтаж на LED луна за вграждане Ф120", "luminaire", {"downlight"}),
    ("Монтаж на осветително тяло", "luminaire", set()),
    ("Доставка и монтаж на Табла Т1.1, по схема", "panel", {"board"}),
    ("доставка и монтаж на шкаф мивка 60см", "panel", {"furniture"}),
    ("доставка и монтаж охранителна централа", "panel", {"central"}),
    ("Доставка и монтаж на КОНЗОЛНА ТОАЛЕТНА ЧИНИЯ, Ideal Standart модел Aquablade", "toilet", {"bowl"}),
    ("доставка и монтаж клозетна чиния с фаянсово казанче", "toilet", {"bowl"}),
    ("Доставка и монтаж на КОНЗОЛЕН ПИСОАР, Ideal Standart модел Sphero", "toilet", {"urinal"}),
    ("Доставка и монтаж тоалетно клекало PVC казанче", "toilet", {"squat"}),
    ("ТСК DN40", "valve", {"curb_stop"}),
    ("доставка и монтаж ск ф40мм", "valve", {"shutoff"}),
    ("Интериорна врата 82/212 на зид 12cm", "door", {"leaf"}),
    ("Доставка и монтаж на ревизионни вратички за ревизия на ел. инсталация", "door", {"hatch"}),
    ("Доставка и монтаж на ЕДИНИЧЕН УМИВАЛНИК ЗА ХОРА С УВРЕЖДАНИЯ", "sink", {"basin"}),
    ("Мазниноуловител за ресторанта доставка и монтаж", "sink", {"grease_trap"}),
])
def test_kind_is_read(text, family, kinds):
    sig = sign(text, None)
    assert sig.object_family == family
    assert set(sig.object_kinds) == kinds


@pytest.mark.parametrize("line, row", [
    ("Доставка и монтаж на ПЕВП ел.зав.муфа 32 PN10", "доставка и монтаж на певп ел.зав.тапа 32 pn10"),
    ("МОНТАЖ НА МУФА /КОНЕКТОР/ ЗА HDPE ТРЪБА", "Доставка и монтаж фланец за PEHD тръби"),
    ("Доставка и монтаж на Свободен фланец Ф 50/63 PN10", "Доставка и монтаж на Фланшов накрайник 63"),
    ("ДОСТАВКА И МОНТАЖ НА УЛИЧНО ОСВЕТИТЕЛНО ТЯЛО LED 50W", "Доставка и монтаж на прожектор LED 50W"),
    ("ДОСТАВКА И МОНТАЖ НА УЛИЧНО ОСВЕТИТЕЛНО ТЯЛО LED 50W", "Доставка и монтаж LED плафон"),
    ("ДОСТАВКА И МОНТАЖ НА УЛИЧНО ОСВЕТИТЕЛНО ТЯЛО LED 50W", "Доставка и монтаж на LED луна за вграждане"),
    ("Доставка и монтаж на Табла Т1.1, по схема", "доставка и монтаж на шкаф мивка"),
    ("Доставка и монтаж на Табла Т1.1, по схема", "доставка и монтаж охранителна централа"),
    ("Доставка и монтаж на КОНЗОЛНА ТОАЛЕТНА ЧИНИЯ", "Доставка и монтаж на КОНЗОЛЕН ПИСОАР"),
    ("Доставка и монтаж на КОНЗОЛНА ТОАЛЕТНА ЧИНИЯ", "Доставка и монтаж тоалетно клекало"),
    ("Интериорна врата 82/212 на зид 12cm", "Доставка и монтаж на ревизионни вратички"),
    ("Доставка и монтаж на ЕДИНИЧЕН УМИВАЛНИК", "Доставка и монтаж на мазниноуловител"),
    ("ТСК DN40", "доставка и монтаж ск ф40мм"),
])
def test_another_kind_does_not_vote(line, row):
    veto = _veto(line, row)
    assert veto is not None and veto.startswith("kind_mismatch"), veto


@pytest.mark.parametrize("line, row", [
    # the same thing under another name
    ("Доставка и монтаж на нова РШ DN1000", "Доставка и монтаж на ревизионна шахта Ø1000мм"),
    ("Доставка и монтаж на СТОЯЩ СМЕСИТЕЛ ЗА УМИВАЛНИК", "Доставка и монтаж на смес. батерии за мивки"),
    ("Доставка и монтаж на ЕДИНИЧЕН УМИВАЛНИК", "Доставка и монтаж на мивка"),
    ("Доставка и монтаж на ПЕВП Предфланшова връзка ПФВ 63 PN10", "Доставка и монтаж на Фланшов накрайник за РЕ100 PN10 Ø 63"),
    ("Доставка и монтаж на КОНЗОЛНА ТОАЛЕТНА ЧИНИЯ", "доставка и монтаж клозетна чиния"),
    ("Доставка и монтаж на ТСК 2\" с шиш и гърне PN10", "Доставка и монтаж на СК 50 PN10 с шиш и гърне"),
    # a LINE that names only the family asks the genus and takes its species
    ("Монтаж на осветително тяло", "Доставка и монтаж на LED панел осветително тяло"),
    # the same word in another form, or one name inside a longer one
    ("Доставка и монтаж на скрит улук", "доставка и монтаж на улуци"),
    ("Демонтаж на съществуващи пътни знаци", "Демонтаж на съществуващ пътен знак"),
    ("ДОСТАВКА И ПОЛАГАНЕ НА ТАКТИЛНИ ПЛОЧИ 40/40/5", "Доставка и полагане настилка от тактилни тротоарни плочи"),
    ("Доставка и монтаж на Девиаторен ключ, външен монтаж", "Доставка и монтаж на ключ девиаторен"),
    # one thing under several names
    ("Доставка и монтаж на преход ф32/1\" PN10", "Доставка и монтаж на намалител 63/32"),
    ("Обозначителна лента", "Сигнална лента"),
    ("Уплътняване на обратният насип", "Уплътняване на обратна засипка на пластове"),
    ("Разкъртване на тротоар бетонен", "разбиване бетон"),
    ("Боядисване с латекс по стени и тавани", "Доставка и полагане на бяла латексова боя по окачен таван"),
    ("Доставка и монтаж СК 1\"", "Доставка и монтаж на спир.кран Ф25 без изпразнител"),
    ("Доставка и полагане на хоризонтална маркировка от бяла боя с перли",
     "Доставка и полагане на пътна маркировка от бяла боя със стъклени перли"),
    ("ДОСТАВКА И ПОЛАГАНЕ НА НАСИП ОТ ХУМУС \"ЗЕЛЕНИ ПЛОЩИ\"", "Доставка, полагане и разтилане на хумусна почва с дебелина 40 см"),
    ("Зариване и машинно трамбоване на изкоп", "Земен насип с уплътняване на пластове по 20см"),
    ("Демонтаж на СРС ЪМ", "Демонтаж на стоманорешетъчен стълб до тип ЪМ"),
    ("Доставка и монтаж на Излаз за твърда връзка", "Направа на извод за твърда връзка"),
    ("Метална контрукция за укрепване", "Временно укрепване със стоманена конструкция"),
    ("Доставка и полагане на тръба HDPE ф 63мм, PN10, за връзки шахта граница имот", "Доставка и монтаж на PЕ тръба ф63"),
    ("Удължител за СК със защитна тръба и резбово присъединяване на шиша", "телескопичен удължител за тск със защитна тръба"),
    # a row the pipe family took by material and bore alone is a pipe run
    ("Доставка и полагане на тръби PEHD DN40, вкл.фасонни части", "Доставка и полагане на HDPE Ø40"),
    # a row that lists several kinds covers each of them
    ("ДЕМОНТАЖ НА СТАРИ АПЛИЦИ", "Демонтаж на аплик/плафониера/пендел"),
])
def test_same_thing_is_not_split(line, row):
    veto = _veto(line, row)
    assert veto is None or not veto.startswith("kind_"), veto


@pytest.mark.parametrize("line, row, reason", [
    # operator, 2026-12-03: no more than 5% of the votes may name the object otherwise - the proof is strict.
    # A line that names a kind takes only rows that name it:
    ("ДОСТАВКА И МОНТАЖ НА УЛИЧНО ОСВЕТИТЕЛНО ТЯЛО LED 50W", "Доставка и монтаж на осветително тяло LED 50W", "kind_unproven"),
    ("Доставка и монтаж СК 1\"", "Доставка и монтаж на кран за пълнене и източване 1\"", "kind_unproven"),
    ("Доставка и полагане на кабел UTP/FTP", "Изтегляне кабел 12x1,5mm2", "kind_unproven"),
    # where the dictionary knows no kind, the rows must name the thing with the same words:
    ("Доставка и монтаж на чешма №1", "Доставка и монтаж на пейка", "name_mismatch"),
    ("Cornus alba 'Elegantissima'", "Pennisetum alopecuroides", "name_mismatch"),
    ("Монтаж на пилон до 10 м.", "Монтаж на стълб", "kind_unproven"),
    # a line that names only the family takes a species only when the row carries the line's own words
    ("Монтаж на осветително тяло", "Доставка и монтаж на прожектор LED 50W", "name_mismatch"),
    # head word decides in earthwork: a fill is no dig, hauling neither
    ("Направа на обратен насип на кабелно трасе", "Механизиран изкоп в земни почви за направа на кабелно трасе", "kind_mismatch"),
    ("Неукрепен изкоп ш.1.0 м, дълб. 1.5 м", "Отстраняване на хумусен пласт", "kind_mismatch"),
    ("Направа на ръкохватка към стена по външна рампа", "Доставка и монтаж на иноксов парапет с двойна ръкохватка", "kind_mismatch"),
    ("Доставка и монтаж на Сигнална лента", "Доставка и монтаж на Детекторна лента", "kind_mismatch"),
])
def test_strict_proof_of_the_object(line, row, reason):
    veto = _veto(line, row)
    assert veto is not None and veto.startswith(reason), veto


def test_a_part_of_the_thing_is_not_its_kind():
    """Measured false splits: a luminaire "с LED лампа" is no lamp, a valve's "предпазно гърне" no safety valve."""
    assert _kinds("Доставка и монтаж на осветително тяло с LED лампа 1х32W, IP21") == set()
    assert _kinds("Доставка и монтаж на ЛЕД лампа") == {"lamp"}
    assert _kinds("Доставка и монтаж на СК фланшов DN50 комплект с предпазно гърне") == {"shutoff", "curb_stop"}
    assert _veto("Укрепване на гърне за СК", "Укрепване на гърне за ТСК") is None
    assert sign("Доставка и монтаж на градински съдове за смет - фигурални апликации", None).object_family != "luminaire"


def test_what_a_row_only_bundles_is_not_its_object():
    """A pipe line that includes its insulation voted the price of a line asking the insulation of pipes."""
    line = "ДОСТАВКА И МОНТАЖ НА ТОПЛОИЗОЛАЦИЯ НА ТРЪБИ ф 20"
    veto = _veto(line, "Доставка и монтаж на тръбопровод за топла вода РР20, включително топлоизолация", "м")
    assert veto is not None and veto.startswith("family_mismatch"), veto
    pipe_insulation = "Доставка и монтаж на тръбна топлоизолация Ф 20"
    assert sign(pipe_insulation, "м").object_family == "insulation"
    assert _veto(line, pipe_insulation, "м") is None


def test_kinds_never_cross_families():
    """A kind belongs to its family: a pole "за улично осветление" carries no luminaire kind."""
    assert "street" not in _kinds("Доставка и монтаж на стоманотръбен стълб за улично осветление")


# ── reading faults found by the same measurement ─────────────────────────────────────────────────
def test_bare_cores_by_section_is_a_cable_size():
    """"NYY 3x1.0" was read as the dimension pair 3x1, so every cable of any size voted its price."""
    specs = dict(sign("Доставка и монтаж на NYY 3x1.0", "м").specs)
    assert specs.get("section") == ("1",)
    assert "dim_pair" not in specs
    veto = _veto("Доставка и монтаж на NYY 3x1.0", "доставка и монтаж на кабел тип: nyy-3х1.5мм²", "м")
    assert veto is not None and veto.startswith("spec_conflict"), veto
    # a pair that is no cable section stays a pair
    assert "dim_pair" in dict(sign("Доставка и монтаж на кабел в канал 40x40", "м").specs)


@pytest.mark.parametrize("text, family", [
    ("направа на лампен/контактен излаз до 8 м с кабел", "outlet"),
    ("Доставка и монтаж под мивка на СИФОН ЗА УМИВАЛНИК ХРОМ", "siphon"),
    ("ПОЛАГАНЕ НА ЛЕНТА \"ВНИМАНИЕ СЪОБЩИТЕЛЕН/ОПТИЧЕН КАБЕЛ\"", "warning_tape"),
    ("Доставка и монтаж на ПХ 70/80", "hydrant"),
    ("ВКЛ НН с УИП 3х35+54,6", "overhead_line"),
    ("Монтаж на силов тр-р", "transformer"),
    ("Лампен (контактен) излаз открит до 10 m", "outlet"),
    ("Демонтаж ламперия по стени", "cladding"),
    # placing verb + place + "на" + object: the object is what "на" introduces
    ("Доставка и полагане под мазилка по стени и тавани на трудногорима ПВЦ тръба Ø16мм", "pipe"),
    ("ДОСТАВКА И ВКОПАВАНЕ ПОД МАЗИЛКА НА КАБЕЛ ТИП СВТ 5х6", "cable"),
    ("Доставка и монтаж върху бетонов фундамент на табло за общи нужди", "panel"),
    ("Полагане под мазилка или над окачен таван на гофрирана тръба Ф16-23 mm", "pipe"),
    # a participle names the state of the thing, not the thing
    ("Доставка и монтаж на прахово боядисана метална врата", "door"),
    ("Боядисване на метална врата", "paint"),
    ("Импрегниране на дървена конструкция", "paint"),
    ("Направа, доставка и монтаж върху изправен стълб на нова едностранна горещо-поцинкована прахово "
     "боядисана стоманотръбна конзола Тип 2 с дължина на рамото 0,6 м от края на стълба", "bracket"),
    # ... but a genitive of the place, or a place with no placing verb, changes nothing
    ("Полагане на маслоустойчиво покритие в 3 слоя върху фундаментите на силовите трансформатори", "foundation"),
    ("Обръщане около отвори на врати и дограма", "opening"),
    ("Дренажен слой от чакъл 10-15см - под дъно басейн и компенсаторно", "subbase"),
    # an object that only says WHERE keeps its place when nothing else is named
    ("Изкоп под настилка", "earthwork"),
    ("Доставка и монтаж на врата за шахта", "door"),
])
def test_object_family_reading(text, family):
    assert sign(text, None).object_family == family


@pytest.mark.parametrize("text, not_family", [
    ("Доставка и монтаж на ламперия от дървен материал", "luminaire"),
    ("доставка и полагане pvc тр ф160 sn 4", "cable"),
    ("ТР-РТ ОТПАДЪЦИ: 0,30Евро/ткм*2,40т/м3 за 20км", "transformer"),
    ("Превоз на тр камък от кариера - от 55км", "cable"),
])
def test_not_this_family(text, not_family):
    assert sign(text, None).object_family != not_family


# ── the votes read by hand (fixed-step sample of the rel3000test voters, 2026-12-03) ─────────────────
@pytest.mark.parametrize("line, row, reason", [
    # a row in the family only by its material proves the line's object only when the line states it
    ("ДОСТАВКА И ПОЛАГАНЕ НА ТАКТИЛНИ ПЛОЧИ 40/40/5", "доставка и полагане винилови плочи по под", "kind_"),
    ("ДОСТАВКА И ПОЛАГАНЕ НА ТАКТИЛНИ ПЛОЧИ 40/40/5", "Доставка и полагане на ламинат, вкл. материал и монтаж", "kind_"),
    ("Доставка и полагане на плочки за тротоари", "Доставка и монтаж на гранитогрес (вкл. всички необходими СМР)", "name_unproven"),
    # asphalt layers are different mixes
    ("Доставка и полагане на Плътен асфалтобетон - 4см, E=1200 MPa",
     "Доставка и полагане на неплътен асфалтобетон /биндер/ с дебелина 4 см", "kind_mismatch"),
    ("ДОСТАВКА И ПОЛАГАНЕ НА АСФАЛТОВА СМЕС ЗА ИЗНОСВАЩ ПЛАСТ НА ТРОТОАРИ, УЛИЦИ И ССП (АС изн.А)",
     "Доставка и полагане на асфалтобетон за долен пласт (АС 20 биндер 50/70) с дебелина в уплътнено състояние 6см.", "kind_mismatch"),
    ("ДОСТАВКА И ПОЛАГАНЕ НА ТАКТИЛНИ ПЛОЧИ 40/40/5",
     "доставка и полагане на износващ пласт /плътен асфалтобетон/, тип а, с дебелина в уплътнено състояние 5 cm", "kind_"),
    # a panic bar is not a lever handle
    ('Доставка и монтаж на ДРЪЖКА ТИП НАТИСКАЩА СЕ ЩАНГА "ПУШ БАР" 87cm стомана, ЗА ЕВАКУАЦИОННИ ВРАТИ',
     "Доставка и монтаж на ДРЪЖКА стомана, HORMANN модел D-310, ЗА ВСИЧКИ ВРАТИ", "kind_mismatch"),
    # a word in a purpose phrase says what the thing is for - it does not name it
    ("Жично дистанционно управление",
     "Доставка и монтаж на EРВ (EEV kit) за управление към топлообменниците на камерата", "name_"),
    # two families that only name each other are two things, unless they can be one work
    ("ДОСТАВКА И МОНТАЖ НА ТОПЛОИЗОЛАЦИЯ НА ТРЪБИ ф 20",
     "Доставка и монтаж на тръба PPR Ø20x2.8 комплект с фасони части, топлоизолация от микропореста гума за тръби", "family_mismatch"),
    ("Монтаж бетонни бордюри", "Доставка и полагане на бетон В15 за бордюри", "family_mismatch"),
    # ... and a row of another family never proves a kind the line names
    ("Разкъртване на асфалтова настилка", "Фрезоване на съществуваща асфалтова настилка", "kind_mismatch"),
    ("Фрезоване на съществуваща асфалтова настилка", "Разкъртване на асфалтова настилка", "kind_unproven"),
    ("Табелки за врати с диспечерското наименование на трафопостта", "Доставка и монтаж на врата с две крила 1,40х 2,00м", "name_mismatch"),
    ("Доставка и монтаж на стойка за кабел", "Доставка и полагане на кабел НН в изкоп", "name_mismatch"),
    # the uniform sample of votes (340 read by hand): a corrugated conduit is no smooth pipe, a signal cable
    # no power cable, a tray T-piece no reducer
    ("Доставка и полагане на тръби PEHD DN40, вкл.фас. части към резервоари", "доставка и монтаж на инст. гофр. двуслойна ø40 HDPE", "kind_mismatch"),
    ("Тръба DN50 PVC", "pvc гофрирана тръба ф50", "kind_mismatch"),
    ("Гофрирана тръба 23мм", "Тръба Рех-Аl-Рех ø16х2 с гофриран шлаух син", "kind_mismatch"),
    ("Доставка, изтегляне и свързване на RS485 кабел Li2YCY-2х2х0,5", "Доставка и монтаж на кабел NYY 5х2,5mm2", "kind_mismatch"),
    ("Доставка и монтаж на Т-преход 100x60", "Доставка и монтаж на намалител Ø160/140", "name_mismatch"),
    # the second uniform sample (317 fresh votes): a thing IN or OVER the object is not the object
    ("Доставка и монтаж на Контролна кутия",
     "доставка и монтаж на механичен брояч на мълнии 52x50x30мм ip66 в контролно-ревизионна кутия", "name_mismatch"),
    ("Интериорна врата 102/212 на зид 25cm", "Доставка и монтаж на козирка над входна врата", "name_mismatch"),
    ("Доставка и полагане на тръба HDPE", "ИЗТЕГЛЯНЕ НА OK 4 OF/SM В HDPE ТРЪБА", "name_mismatch"),
    ("Направа на защитно еласто-пластично УВ-устойчиво покритие",
     "финишно покритие - доставка и полагане на латекс двукратно по тавани", "kind_mismatch"),
    ("72-часови проби", "Хидравлична проба на котелна инсталация.", "kind_unproven"),
    ("Разкъртване на паважна настилка", "Разкъртване на асфалтова настилка с дебелина до 20 см", "material_uncovered"),
])
def test_votes_read_by_hand_are_refused(line, row, reason):
    veto = _veto(line, row)
    assert veto is not None and veto.startswith(reason), veto


@pytest.mark.parametrize("line, row", [
    ("Настилка от ламиниран паркет", "ПАРКЕТ ЛАМИНИРАН"),
    ("Настилка от теракот", "теракот по под"),
    ("Армировъчна стомана В500B", "Стомана B500 за армировка Ф6-12 мм"),
    ("ПХ DN80", "надземен противопожарен хидрант dn80"),
    ("Доставка и полагане на Плътен асфалтобетон - 4см", "доставка и полагане на плътна асфалтова смес за износващ слой с деб.4см"),
    ("РАЗРУШАВАНЕ НА АСФАЛТОБЕТОНОВА НАСТИЛКА НА ПЪТНОТО ПЛАТНО", "разкъртване на асфалтова настилка"),
    # demolition is a work: a row that reads as the thing it is done to carries the work in its operations
    ("Разкъртване на асфалтова настилка", "РАЗРУШАВАНЕ НА СЪЩЕСТВУВАЩА АСФАЛТОВА НАСТИЛКА, ВКЛЮЧИТЕЛНО ИЗКОПАВАНЕ, НАТОВАРВАНЕ, ТРАНСПОРТИРАНЕ"),
    ("Фрезоване на съществуваща асфалтова настилка", "Студено фрезоване на съществуваща асфалтова настилка"),
    # a material before "за" names no other thing
    ("ДОСТАВКА И ПОЛАГАНЕ НА НЕФРАКЦИОНИРАН СКАЛЕН МАТЕРИАЛ ПРИ ЛИПСА НА ТРОТОАР", "Доставка и полагане на нефракциониран скален материал за тротоари"),
    ("Изпитания на водоплътност за водопровод по участъци", "Изпитване на водопровод"),
    ("Направа подложка за кабел с пясък и покриване с тухли - за един кабел", "Направа подложка за кабел с пясък и покриване с тухли за повече от един кабел"),
    ("Стенна облицовка от фаянсови плочки в мокри помещения", "Фаянсова облицовка мокри помещения"),
])
def test_votes_read_by_hand_are_kept(line, row):
    veto = _veto(line, row)
    assert veto is None or not veto.startswith(("kind_", "name_", "family_")), veto


@pytest.mark.parametrize("text, family, kinds", [
    # "в" is a place preposition like "под": the cable is pulled INTO the pipe
    ("Доставка и изтегляне в тръба Ø100mm на кабел тип NAYY 4x50мм²", "cable", {"power_al"}),
    ("доставка и изтегляне в тръби на кабел тип свт 5х6мм²", "cable", {"power"}),
    ("Доставка и полагане на HDPE кабелни тръби Ф63", "pipe", {"run"}),
    ("Доставка и монтаж на 2xH07V-K 70", "cable", {"wire"}),
    ("ДОСТАВКА И ПОЛАГАНЕ НА ИЗНОСВАЩ ПЛАСТ /ПЛЪТЕН АСФАЛТОБЕТОН/ ТИП А", "flooring", {"wearing"}),
    ("Фрезоване на съществуваща асфалтобетонова настилка", "flooring", {"mill"}),
    ('Доставка и монтаж на ДРЪЖКА ТИП НАТИСКАЩА СЕ ЩАНГА "ПУШ БАР", ЗА ЕВАКУАЦИОННИ ВРАТИ', "door_hardware", {"panic_bar"}),
    ("Доставка и монтаж на врата с каса, брава и дръжка", "door", {"leaf"}),
    # words of the operator's other bills (kcc / stuff), each read line by line
    ("демонтаж на клякало", "toilet", {"squat"}),
    ("Доставка и полагане на хумус с дебелина 20см. за направа на зелени площи", "earthwork", {"topsoil"}),
    ("Превоз з. маси /3 х 0.13 х 1.8/", "earthwork", {"haul"}),
    ("Студено фрезоване, вкл. всички свързани с това разходи(технологичен проект)", "flooring", {"mill"}),
    ("Знак А23-I- ви типоразмер", "road_sign", set()),
    ("АВТОМАТИЧНИ ВЪЗДУШНИЦИ 1/2\"", "air_valve", set()),
    ("Доставка и монтаж на дефектнотокова защита 32А, 4Р, 400V, 300mA", "switchgear", set()),
    ("Лента сигнална за кабелна линия", "warning_tape", {"warning"}),
])
def test_reading_after_the_hand_sample(text, family, kinds):
    s = sign(text, None)
    assert s.object_family == family
    assert set(s.object_kinds) == kinds


@pytest.mark.parametrize("line, row, reason", [
    # a family word in a purpose phrase behind another thing names what that thing is FOR
    ("Стойка за стълб за камери до 10 кг.", "Доставка и монтаж на стълбове стоманени/стойки/ ф60мм", "name_mismatch"),
    ("ДОСТАВКА И МОНТАЖ НА УПЛЪТНИТЕЛ ЗА ШАХТА РР DN315", "Доставка и монтаж на PP РШ DN 315 от сглобяеми елементи", "name_mismatch"),
    ("ДОСТАВКА И ПОЛАГАНЕ БЕТОНОВИ БОРДЮРИ С РАЗМЕР 15/25/50",
     "Доставка и полагане на бетонени ивици за борд на пясъчници, с включен подложен бетон 40см", "name_mismatch"),
    ("Монтаж на пилон до 10 м.", "Монтажна стойка за пилон", "name_mismatch"),
    # loading alone is not hauling; the frame of a bowl is not the bowl
    ("Извозване на изкопани маси на депо необходими за обратно засипване, вкл.всички необходими разходи",
     "Натоварване на изкопани земни и скални маси от депо на транспорт за обратен насип", "kind_mismatch"),
    ("Структури за вграждане на конзолна тоалетна чиния", "Детска Тоалетна чиния със структура за вграждане", "family_mismatch"),
])
def test_a_thing_for_the_object_is_not_the_object(line, row, reason):
    veto = _veto(line, row)
    assert veto is not None and veto.startswith(reason), veto


@pytest.mark.parametrize("line, row", [
    ("Стойка за стълб за камери до 10 кг.", "Доставка и монтаж на стойка за монтаж на стълб на камера"),
    # a head of operations and materials only names no other thing: the material IS the object
    ("Доставка и полагане на пясък за пясъчна подложка под плочопътеки", "Направа на пясъчна подложка под плочопътеки"),
    ("Доставка и полагане на материал за насип на пластове земни почви", "Доставка и полагане на насип от земни почви"),
])
def test_purpose_phrase_keeps_its_like(line, row):
    veto = _veto(line, row)
    assert veto is None or not veto.startswith(("kind_", "name_", "family_")), veto


@pytest.mark.parametrize("text, family", [
    # the generic word "фитинг" yields to the fitting named after it
    ("Компресионен фитинг PE100 PN16; Коляно 90° ∅25", "elbow"),
    ("Прес фитинг тройник ф54", "tee"),
    ("Компресионен фитинг PE100 PN16; Редукция ∅40/∅25", "reducer"),
    ("ФИТИНГИ Ф 20", "fitting"),
    ("Доставка и монтаж на фитинги за PPR тръба", "fitting"),
    ("Доставка и монтаж на PVC тръби ф110 вкл. фитинги", "pipe"),
])
def test_generic_fitting_word(text, family):
    assert sign(text, None).object_family == family


# ── a generic row for a more specific line (operator: "Да, продължи", 2026-12-03) ───────────────────
@pytest.mark.parametrize("line, row, reason", [
    ("Spiraea billardii", "Spiraea x Vanhouttey", "name_mismatch"),
    ('Доставка и полагане на настилка от тактилни плочи за "информация" 40/40/4см', "Направа настилка от бетонни плочи", "kind_unproven"),
    ("Доставка и монтаж на кръгъл въздуховод ø200mm", "Доставка и монтаж на правоъгълни въздуховоди 200/200 мм", "kind_mismatch"),
    ("Направа на облицовани окопи", "Направа на земен окоп", "kind_mismatch"),
    ("ДОСТАВКА И МОНТАЖ НА ДВОЙНА РОГАТКА L=1,20M", "Доставка и монтаж на рогатка", "kind_unproven"),
    ("Дренажна призма", "дренаж", "kind_unproven"),
    ("доставка и монтаж на дървена ъглова пергола 190/190/200 с пейка", "Доставка и монтаж на дървени пейки", "kind_mismatch"),
    ("Доставка и монтаж на площадков линеен отводнител", "Дост. и монтаж на отводнителна тръба PVC ф50 в замазка", "family_mismatch"),
    ("Доставка и монтаж на осветител, LED 40W, таванен монтаж", "Доставка и монтаж на осветителен стълб", "family_mismatch"),
])
def test_a_generic_row_does_not_vote_for_a_specific_line(line, row, reason):
    veto = _veto(line, row)
    assert veto is not None and veto.startswith(reason), veto


@pytest.mark.parametrize("line, row", [
    # ... but a row that says the same thing with fewer words keeps its vote
    ("Доставка и монтаж на осветително тяло с LED лампа 1х32W, IP21", "доставка и монтаж на led осв. тяло, 32w"),
    ("Настилка от ламиниран паркет", "ламиниран паркет"),
    ('Доставка и полагане на настилка от тактилни плочи за "информация"', "Доставка и полагане настилка от тактилни тротоарни плочи"),
    ("Доставка и монтаж на кръгъл въздуховод ø200mm", "Доставка и монтаж на спиро въздуховод с размер Ø200mm"),
    ("Spiraea billardii", "Spiraea billardii 40-50cm"),
])
def test_the_same_thing_in_fewer_words_keeps_its_vote(line, row):
    veto = _veto(line, row)
    assert veto is None or not veto.startswith(("kind_", "name_", "family_")), veto


def test_saddle_is_a_branch_connection():
    """Operator, 2026-12-03: "седло" = седлово отклонение (a PP saddle branch 300/200)."""
    assert sign("ДОСТАВКА И МОНТАЖ НА СЕДЛО Ф300/200", None).object_family == "branch_connection"
