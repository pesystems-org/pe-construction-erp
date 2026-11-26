"""Attribute vocabulary - synonym classes for the words that name a
property of the work rather than the work itself.

Workers and norm books pick different words for the same property:
"корекция ВИСОЧИНАТА на кран" and "корекция НИВО на кран" are the same job.
Inside a class the words are synonyms; the class id is what the signature
stores, so the fold happens at sign time, not at match time.
"""

from __future__ import annotations

import re
from functools import lru_cache

# class_id -> surface forms (stems/prefixes; Cyrillic only - the fold
# handles Latin twins elsewhere).
ATTRIBUTE_CLASSES: dict[str, tuple[str, ...]] = {
    "height": ("височина", "височината", "ниво", "нивото", "кота", "котата",
               "отметка", "отметката", "елевация"),
    "width": ("ширина", "ширината", "широчина", "широчината"),
    "depth": ("дълбочина", "дълбочината"),
    "length": ("дължина", "дължината"),
    "thickness": ("дебелина", "дебелината"),
    "area": ("площ", "площта"),
    "volume": ("обем", "обема", "кубатура", "кубатурата"),
    "diameter": ("диаметър", "диаметъра"),
    "model": ("модел", "модела", "тип", "типа", "марка", "марката"),
    "color": ("цвят", "цвета", "оцветяване", "тон", "тона",
              "бял", "бяла", "бяло", "бели", "жълт", "жълта", "жълто",
              "жълти", "син", "синя", "синьо", "сини", "зелен",
              "зелена", "зелено", "зелени"),
    "strength": ("якост", "якостта"),
    "count": ("брой", "броя", "бройка", "бройката"),
    # Object state is a VALUE dimension, not a synonym class: "монтаж на
    # НОВ кран" and "корекция на СЪЩЕСТВУВАЩ кран" contradict each other.
    # The two values get separate class ids so the gate can veto a
    # state_new ask on a state_existing row (attr_conflict:state).
    "state_new": ("нов", "нова", "ново", "нови"),
    "state_existing": ("съществуващ", "съществуваща", "съществуващо",
                       "съществуващи", "съществува",
                       "стар", "стара", "старо", "стари"),
    # Measurement qualifiers - "нето обем" / "бруто обем" name the counting
    # basis, never different work. Both sides fold to the same class.
    "quantity_mode": ("нето", "бруто"),
    # Temporality is a VALUE dimension like state: "временни пътни знаци"
    # (temporary signage, usually priced by duration) and "постоянна
    # маркировка" contradict each other - same family, different scope.
    "temp_temporary": ("временен", "временна", "временно", "временни",
                       "преместваем", "преместваема", "преместваемо",
                       "преместваеми", "преносим", "преносима", "преносимо",
                       "преносими"),
    # Cargo of haul / load / fill lines - what is moved is the priced identity:
    # "Превоз на земни маси" vs "Превоз на строителни отпадъци" vs "Превоз на пясък"
    # are separate bill positions (BUGHUNT F6, 2026-11-23). Value dimension "cargo":
    # two lines conflict only when both name a cargo and none is shared.
    "cargo_soil": ("земни", "земна", "земните", "земната", "пръст", "пръстта"),
    "cargo_waste": ("отпадъци", "отпадък", "отпадъците", "смет", "сметта",
                    "боклук", "боклуци"),
    "cargo_aggregate": ("пясък", "пясъка", "чакъл", "чакъла", "трошен", "трошена",
                        "трошляк", "баластра", "баластрата"),
    "temp_permanent": ("постоянен", "постоянна", "постоянно", "постоянни",
                       "перманентен", "перманентна", "перманентно",
                       "перманентни"),
    # Substrate condition - descriptive context, never a veto: "наранени
    # участъци" (damaged spots) / "здрава основа" (sound base) describe the
    # surface repair work lands on, not the work itself. Plain classes, no
    # value dimension - damaged and sound are the same repair job's edges.
    "damaged": ("наранен", "наранена", "наранено", "наранени",
                "увреден", "увредена", "увредено", "увредени",
                "повреден", "повредена", "повредено", "повредени",
                "компрометиран", "компрометирана", "компрометирано",
                "компрометирани", "дефектен", "дефектна", "дефектно",
                "дефектни"),
    "substrate_sound": ("здрав", "здрава", "здраво", "здрави"),
    # Product-facing modifier ("каширана каменна вата" = faced board) and
    # spec-noun context ("коефициент на топлопроводност" labels the wattage
    # spec, it is not identity) - descriptive folds, never veto dimensions.
    "faced": ("каширан", "каширана", "каширано", "каширани",
              "ламиниран", "ламинирана", "ламинирано", "ламинирани"),
    "thermal_spec": ("коефициент", "коефициента", "топлопроводност",
                     "топлопроводн", "топлопроводимост", "топлопреминаване",
                     "топлопреминаването"),
    # Handedness is mirror-detail, never identity: a left-opening and a
    # right-opening door are the same product mounted mirrored - the price
    # does not care. Both morph families fold to one class (no values).
    "sidedness": ("ляв", "лява", "ляво", "ляви", "лявата", "лявото",
                  "дясн", "дясна", "дясно", "дясни", "дясната", "дясното",
                  "лявостранен", "лявостранна", "лявостранно", "лявостранни",
                  "дясностранен", "дясностранна", "дясностранно",
                  "дясностранни", "лявоотварящ", "дясноотварящ",
                  "отварящ", "отваряща", "отварящо", "отварящи",
                  "затварящ", "затваряща", "затварящо", "затварящи"),
    # Surface finish is a treatment detail on the object, not the object.
    # One plain class: a chromed and a zinc-coated row differ in coating
    # spec, and that difference is carried by material/spec evidence, not
    # by residual noun veto.
    "surface_treatment": ("хромиран", "хромирана", "хромирано", "хромирани",
                          "никелиран", "никелирана", "никелирано",
                          "никелирани", "поцинкован", "поцинкована",
                          "поцинковано", "поцинковани", "оцинкован",
                          "оцинкована", "цинкован", "цинкована",
                          "боядисан", "боядисана", "боядисано", "боядисани",
                          "лакиран", "лакирана", "лакирано", "лакирани",
                          "грундиран", "грундирана", "грундирано",
                          "грундирани", "антикорозиран", "антикорозирана",
                          "прахово", "боядисващ"),
    # Accessible-design products are a real product class - "умивалник ЗА
    # ХОРА С УВРЕЖДАНИЯ" is not the standard sink. Declared on one side it
    # reads as scope detail; the class keeps 'увреждан' OUT of 'damaged'
    # (substrate condition) - disability and damage are homograph-adjacent
    # but never the same claim.
    "accessibility": ("увреждан", "увреждания", "уврежданието", "уврежданията",
                      "инвалиден", "инвалидна", "инвалидно", "инвалидни",
                      "инвалиди", "инвалидите", "инвалидна", "инвалидната"),
    # Arity is a VALUE dimension like state: a double handrail and a single
    # handrail are different products - conflict only when both sides
    # declare different arity; a silent side proves nothing either way.
    "arity_single": ("единичен", "единична", "единично", "единични",
                     "единствен", "единствена", "единствено", "единствени"),
    "arity_double": ("двоен", "двойна", "двойно", "двойни", "двои",
                     "двоен", "двукратен", "двукратна", "двукратно"),
    # Glazed vs solid leaf is a real product difference - value split.
    "glazing_glazed": ("остъклен", "остъклена", "остъклено", "остъклени",
                       "остъклителн", "витринен", "витринна", "витринно"),
    "glazing_solid": ("пълен", "пълна", "пълно", "пълни", "слеп", "слепа",
                      "слепо", "слепи", "глух", "глуха", "глухо", "глухи"),
    # Orientation is a shape value, not identity noise.
    "orient_vertical": ("вертикален", "вертикална", "вертикално",
                        "вертикални", "вертикалният"),
    "orient_horizontal": ("хоризонтален", "хоризонтална", "хоризонтално",
                          "хоризонтални", "хоризонталният"),
    # Movable vs fixed is a product-class value (openable sash vs fixed
    # pane price differently).
    "opening_openable": ("отваряем", "отваряема", "отваряемо", "отваряеми",
                         "подвижен", "подвижна", "подвижно", "подвижни",
                         "сгъваем", "сгъваема", "сгъваемо"),
    "opening_fixed": ("фиксиран", "фиксирана", "фиксирано", "фиксирани",
                      "неподвижен", "неподвижна", "неподвижно",
                      "неподвижни", "стационарен", "стационарна",
                      "стационарно"),
    # Cornered form descriptor - only the corner side exists as a word
    # ("прав" collides with правя/прави - to make - so no straight twin).
    "cornered": ("ъглов", "ъглова", "ъглово", "ъглови", "ъгловата",
                 "ъгловият"),
    # Tender door classes are catalog product classes - "врата тип ВЕ" and
    # "врата тип ВХ" are different door products. One class per letter
    # code: same code folds away, different declared codes conflict, a
    # silent side proves nothing. The bare letter "в" is excluded (it is
    # also the preposition "in").
    "door_class_ve": ("ве", "ве1", "ве2", "ве3"),
    "door_class_vh": ("вх", "вх1", "вх2"),
    "door_class_vd": ("вд", "вд1", "вд2"),
    "door_class_vv": ("вв", "вв1"),
    "door_class_dd": ("дд", "дд1", "дд2"),
}

# Reverse index: surface form -> class id. ``_ATTR_RE`` matches whole
# words; word-boundary on both sides so "нивелиране" never reads as
# "ниво" (levelling is a work verb, not the height attribute).
_ATTR_WORD: dict[str, str] = {
    form: cls for cls, forms in ATTRIBUTE_CLASSES.items() for form in forms
}


@lru_cache(maxsize=1)
def _ATTR_RE() -> re.Pattern[str]:
    forms = sorted(_ATTR_WORD, key=len, reverse=True)
    return re.compile(r"\b(" + "|".join(re.escape(f) for f in forms) + r")\b", re.I)


def attribute_classes(text: str) -> tuple[str, ...]:
    """The attr-class ids present in ``text``, sorted, deduplicated."""
    return tuple(sorted({_ATTR_WORD[m.group(1).lower()] for m in _ATTR_RE().finditer(text)}))


def attribute_synonyms(cls: str) -> tuple[str, ...]:
    """The surface synonyms inside one attr class."""
    return ATTRIBUTE_CLASSES.get(cls, ())
