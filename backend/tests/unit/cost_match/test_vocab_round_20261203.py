"""Vocab round 2026-12-03: every case is a line of the 3,000-line bill ``rel3000test`` (or of КСС1) that the
dictionary read wrongly - no object family at all, another object's family, or digits read as letters.

The round's rule, measured on that bill: a word its family pattern places stops discriminating, so a new
object joins an existing family only when it is the same thing under another name; anything else gets a
narrow family of its own."""

from __future__ import annotations

import pytest

from app.modules.cost_match.bulgarian import strip_boilerplate
from app.modules.cost_match.gate import gate
from app.modules.cost_match.matcher import normalize_text
from app.modules.cost_match.sign import sign


def _family(text: str, unit: str | None = None) -> str | None:
    return sign(text, unit).object_family


def _veto(a: str, b: str) -> str | None:
    return gate(sign(a, None), sign(b, None)).veto


# ── objects the dictionary did not know ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("text, family", [
    ("Изграждане на водоустойчива предстенна общивка от двоен хидрофобен гипсокартон с дебелина 13мм", "drywall"),
    ("Гипсокартон 12,5 мм", "drywall"),
    ("Доставка и монтаж на NAYY 4x240", "cable"),
    ("Доставка и монтаж на NYIFY 3x2.5", "cable"),
    ("Доставка и монтаж на LiCY 4x0.75", "cable"),
    ("Доставка и монтаж на 2xH07V-K 70", "cable"),
    ("3х2,5мм²", "cable"),
    ("Демонтаж на УИП", "cable"),
    ("Монтаж трипроводна линия с АС 50 в равнинен терен СрН", "overhead_line"),
    ("Демонтаж на въздушна кабелна линия", "overhead_line"),
    ("Cornus alba 'Elegantissima'", "plant"),
    ("Pennisetum alopecuroides", "plant"),
    ("Доставка и монтаж на Батерия VRLA 24V 130Ah с PSU", "battery"),
    ("Доставка и монтаж на Батериен блок LiFePO4 61.44 kWh", "battery"),
    ("Доставка и монтаж на Табла Т1.1, по схема", "panel"),
    ("Доставка и монтаж на КОНЗОЛНА ТОАЛЕТНА ЧИНИЯ ЗА ХОРА С УВРЕЖДАНИЯ", "toilet"),
    ("Доставка и монтаж на КОНЗОЛЕН ПИСОАР", "toilet"),
    ("Доставка и монтаж на конзола за осветително тяло", "bracket"),
    ("Доставка и монтаж на СТРУКТУРА ЗА ТОАЛЕТНА, модел ProSys 120M", "wc_frame"),
    ("ДОСТАВКА И МОНТАЖ НА ДЪЛГО ЗАНУЛЯВАНЕ L=12М СЪС СТЕПЕН НА ЗАДЪРЖАНЕ N2", "restraint_terminal"),
    ("ДОСТАВКА И МОНТАЖ НА ЕДИНИЧЕН ТЕРМИНАЛ КЛАС Р2", "restraint_terminal"),
    ("Демонтаж, превоз на депо на съществуваща СПО", "road_restraint"),
    ("Полагане на керамичен щурц 125/6.5/12", "lintel"),
    ("Доставка и вграждане на щурцове с широчина 12 см, над вътрешни врати", "lintel"),
    ("Доставка и монтаж на ОГЛЕДАЛО 135х80см на стена", "mirror"),
    ("Направа, доставка и изграждане на изливни пилоти Ø600, L=6.00m", "pile"),
    ("Направа на хор.сондаж ф315", "boring"),
    ("Хладилен агент R410A", "refrigerant"),
    ("Доставка и монтаж на оптичен разпределител /ODF FTTX тип/", "optical_distribution"),
    ("СПЛАЙСВАНЕ НА ОПТИЧНИ ВЛАКНА", "fiber_splice"),
    ("Чугунен капак ∅800, h=100 mm", "cover"),
    ("Доставка и монтаж на капков маркуч ф16, включително фитинги", "drip_line"),
    ("Капкообразувател, компенсиращ, 2l/h", "drip_emitter"),
    ("Доставка и монтаж на Оптично-димен детектор", "fire_detector"),
    ("Доставка и монтаж на топлинен диференциален детектор", "fire_detector"),
    ("Доставка и монтаж на Бутон за ръчно известяване", "fire_detector"),
    ("Доставка и монтаж на детектор за движение", "sensor"),
    ("Доставка и монтаж на СОТ контролен панел", "control_panel"),
    ("Доставка и монтаж на въртележка", "carousel"),
    ("Доставка и монтаж на паркови маси за пикник", "picnic_table"),
    ("ДОСТАВКА И МОНТАЖ НА МИЯЛНА МАШИНА", "dishwasher"),
    ("Надземен противопожарен хидрант DN80/70", "hydrant"),
    ("Направа на облицовани окопи", "ditch"),
    ("Декинг площадки за преместваеми обекти", "decking"),
    ("Доставка и полагане на пътна основа, трамбована", "subbase"),
    ("Дейности ВОБД комплект", "traffic_management"),
    ("Доставка и монтаж на оградно пано с типоразмер 150/200 см", "fence"),
    ("Монтаж на пилон до 10 м.", "pole"),
    ("ДОСТАВКА И МОНТАЖ НА ДВОЙНА РОГАТКА L=1,20M", "pole_arm"),
    ("Доставка и монтаж на единична рогатка", "pole_arm"),
    ("Доставка и монтаж на Полиетиленов резорвоар 5м3", "tank"),
    ("Доставка и монтаж на билен елемент при нисък покрив", "roof_ridge_cap"),
    ("Измервания", "testing"),
    ("Доставка и монтаж на RACK – 15U", "it_rack"),
    ("Доставка и монтаж на лед лента за скрито осветление", "led_strip"),
    # the adjective or the complement names another thing; the object is the noun
    ("Доставка и монтаж на Потопяема сондажна помпа 4″", "pump"),
    ("Разклонител за хладилен агент Y тип", "refnet_joint"),
    ("28-портов РоЕ комутатор; 26 х Ethernet порта + 2 x SFP порта", "network_switch"),
    ("SFP оптичен модул LC конектор, Single mode, 1Gbps", "sfp_module"),
    ("Рекордер /NVR32inch/, IP канали 32, HDD 8TB", "recorder"),
    ("Доставка и монтаж на Капак за ревизионна шахта с вграждане на настилка", "cover"),
    ("Доставка и монтаж на плетена оградна мрежа 5/5см H=150см", "fence"),
])
def test_object_family(text, family):
    assert _family(text) == family


# ── the parse faults behind lines that read no object at all ─────────────────────────────────────
def test_cores_by_section_keeps_its_digits():
    """"3х4мм2" was folded to the letters "зхчмм2": the size left the line and a non-word entered it."""
    assert "зхч" not in normalize_text("Кабел 3х4мм2")
    assert dict(sign("3х4мм²", "м").specs)["section"] == ("4",)
    # the lookalike fold itself still works where a digit really stands for a letter
    assert "без" in normalize_text("БЕ3 доставка")


def test_inclusion_bracket_in_mid_line_does_not_cut_the_object():
    text = "Доставка и монтаж (включително крепежни елементи) на ТАВАН ХИДРОФОБЕН ГИПСОКАРТОН, ДВОЕН"
    sig = sign(text, "м2")
    assert sig.object_family == "drywall"
    assert "ceiling" in sig.locations
    assert sig.op_class == "BOTH"
    # an inclusion that already ends the line stays where it is
    tail = "Доставка и монтаж на таван от гипсокартон (включително крепежни елементи)"
    assert strip_boilerplate(tail) == tail


def test_room_lists_are_not_dimensions():
    """"пом.4- 03/ 04; 8-01/ 02" says where in the building, and read as the pairs 3x4 and 1x2."""
    with_rooms = sign("Доставка и монтаж на ОГЛЕДАЛО 135х80см на стена, пом.4-03/ 04; 8-01/ 02", "бр.")
    plain = sign("Доставка и монтаж на ОГЛЕДАЛО 135х80см на стена", "бр.")
    assert dict(with_rooms.specs) == dict(plain.specs) == {"dim_pair": ("135x80",)}
    assert _veto("Доставка и монтаж на ОГЛЕДАЛО 135х80см на стена, пом.4-03/ 04; 8-01/ 02",
                 "Доставка и монтаж на ОГЛЕДАЛО 135х80см на стена, пом.14-01") is None


def test_glued_words_split():
    assert _family("Доставка и монтаж наТабло метално 800x600x200") == "panel"
    assert strip_boilerplate("монтаж на кВт електромер") == "монтаж на кВт електромер"


# ── a new object in its own family no longer takes the whole neighbouring family as its price ────
@pytest.mark.parametrize("line, other", [
    ("Надземен противопожарен хидрант DN80", "Спирателен кран DN80"),
    ("Доставка и монтаж на двойна рогатка", "Доставка и монтаж на стоманотръбен стълб"),
    ("Изграждане на въздушна кабелна линия с УИП 2х16мм2", "Изграждане на подземна кабелна линия САВТ 2х16мм2"),
    ("Доставка и монтаж на КОНЗОЛНА ТОАЛЕТНА ЧИНИЯ", "Доставка и монтаж на конзола за осветително тяло"),
    ("Декинг площадки", "Асфалтова настилка"),
    ("Доставка и монтаж на щурц над врата", "Доставка и монтаж на интериорна врата"),
])
def test_different_objects_do_not_vote_for_each_other(line, other):
    veto = _veto(line, other)
    assert veto is not None and veto.startswith(("family_mismatch", "family_unproven"))


def test_tap_called_battery_stays_a_tap():
    assert _family("Доставка и монтаж на смесителна батерия за умивалник") == "mixer_tap"
