"""Deterministic Bulgarian work identity, independent of lexical confidence."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from app.modules.cost_match.work_catalog import (
    catalog, concept_patterns, extra_object_patterns, material_covers, notation,
)
from app.modules.cost_match.vocab.operations_bg import op_families

_BG = re.compile(r"[А-Яа-я]")
_HEADER = re.compile(
    r"^(?:смр\s*[-–:]?\s*разпределение\b|разпределение\s+кота\b|"
    r"(?:част|раздел|глава|подраздел)\s*[:\d]|(?:общо|всичко|междинна сума)\b|"
    r"строително[- ]монтажни работи\s*$)", re.I,
)
# Administrative divider rows: bill part/section markers, notes lead-ins and
# catch-all buckets. They name no work at any position in the document.
_TITLE_ADMIN = re.compile(
    r"^\s*(?:други\s*$|част\b|раздел\b|глава\b|подраздел\b|забележк\w*|бележк\w*|"
    r"други\b|приложени\w*|съдържани\w*|сметка\b|смр\b)\s*\S?",
    re.I,
)
# Outline numbering (``1.``, ``1.1.``) names a subsection, not a priced line,
# unless material vocabulary shows it is a shoppable family header.
_TITLE_NUMBERED = re.compile(r"^\s*(?:\d+(?:\.\d+)*|[IVXLCDM]+)[.)]\s+\S")
# A trailing colon introduces the rows below (``Сертификат за контрол ... за:``);
# lines that also carry object or material vocabulary are context headers for
# dimension fragments and must stay unmarked so ``effective_work`` inherits.
_TITLE_TRAILING = re.compile(r":\s*$")
_TITLE_SPEC = re.compile(r"[\d²³№]")
_CAPS_LETTER = re.compile(r"[А-ЯA-Z]")
_LOWER_LETTER = re.compile(r"[а-яa-z]")
_TAIL = re.compile(
    r"(?<!на\s)(?<!еднофазна\s)(?<!трифазна\s)\b(?:"
    r"вкл\.(?!\s*(?:нн|срн|\d))"
    r"|вкл\b(?!\s*(?:нн|срн|до\s+\d|от\s+\d|за\s+захранване|за\s+междустълбие|\d+\s*[xх×]))"
    r"|включително|включва\w*|съгласно)\b",
    re.I,
)
_EXCLUDE = re.compile(r"\b(?:без|не\s+включва\w*)\b([^.;]*)", re.I)
_BOILERPLATE = frozenset(
    [
        "вкл", "включително", "включва", "включващ", "включваща", "включващи",
        "съгласно", "всички", "свързани", "свързаните", "съпътстващи", "съпътстващите",
        "съпътстващ", "с", "със", "това", "разходи", "разходите", "необходими",
        "необходимите", "необходим", "присъщи", "присъщите", "изисквания",
        "изискванията", "на", "за", "и", "от", "до", "в", "по", "при", "след",
        "тс", "техническата", "спецификация", "техническите", "спецификации",
        "проект", "проекта", "крайна", "цена", "крайната", "цената",
        "изкопаване", "натоварване", "транспортиране", "транспорт", "превоз",
        "превозване", "извозване", "разтоварване", "складиране", "депониране",
        "оформяне", "оформянето", "му", "им", "материал", "материали",
        "материалите", "отпадък", "отпадъци", "отпадъците", "строителни",
        "строителен", "регламентирано", "нерегламентирано", "определено",
        "разстояние", "депо", "сметище", "дейности", "работи", "операции",
        "манипулации", "км", "km", "м", "бдс", "en", "iso", "дин", "din",
        "зуо", "збутр", "писмр", "част", "части", "чл", "ал", "всичко",
        "необходимо", "крепежни", "елементи", "консумативи", "аксесоари",
    ]
)
_BOILERPLATE_NUM_RE = re.compile(r"^\d+(?:[.,]\d+)?(?:m|km|cm|mm|м|км|см|мм)?$", re.I)


def _is_boilerplate_clause(clause: str) -> bool:
    words = clause.split()
    if not words:
        return True
    non_num = {w for w in words if not _BOILERPLATE_NUM_RE.match(w)}
    return bool(non_num) and non_num <= _BOILERPLATE
def _grouped_concept_res(pairs) -> tuple[tuple[str, re.Pattern[str]], ...]:
    by_val: dict[str, list[str]] = {}
    for val, pat in pairs:
        by_val.setdefault(val, []).append(f"(?:{pat})")
    return tuple((val, re.compile("|".join(pats), re.I)) for val, pats in by_val.items())


_OP_RES = _grouped_concept_res(concept_patterns('operations'))

# Each noun phrase names a priced entity, not merely a related trade.
_OBJECT_RES = _grouped_concept_res(extra_object_patterns())
_MATERIAL_RES = _grouped_concept_res(concept_patterns('materials'))
_ANY_OP_RE = re.compile("|".join(f"(?:{p})" for _, p in concept_patterns('operations')), re.I)
_ANY_MATERIAL_RE = re.compile("|".join(f"(?:{p})" for _, p in concept_patterns('materials')), re.I)
_ANY_OBJECT_RE = re.compile("|".join(f"(?:{p})" for _, p in extra_object_patterns()), re.I)
_LOCATION_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Surface nouns count wherever they stand - "мазилка стени" puts the
    # wall in the same place as "мазилка по стени".
    ('wall', re.compile(r'\b(?:по|на|и)\s+(?:стен|зид)\w*|\b(?:стен|зид)\w*', re.I)),
    ('ceiling', re.compile(r'\b(?:по|на|и)\s+таван\w*|\bтаван\w*', re.I)),
    ('floor', re.compile(r'\b(?:по|на|за|и)\s+под(?:а|ове|овете)?\b|\b(?:пода|подове|подовете|подова|подови|подово)\b', re.I)),
    ('column', re.compile(r'\b(?:по|на|и)\s+колон\w*|\bколон\w*', re.I)),
    ('roof', re.compile(r'\b(?:по|на|и)\s+покрив\w*|\bпокрив\w*', re.I)),
    ('plinth', re.compile(r'\bцокъл\w*', re.I)),
    ('staircase', re.compile(r'\bстълби\w*', re.I)),
    ('basement', re.compile(r'\b(?:сутерен\w*|мазе\w*)', re.I)),
    # Storey nouns (партерна врата, етажен коридор, надземна част) are
    # placement context like walls - the level a thing sits on, never the
    # thing itself.
    ('storey', re.compile(r'\b(?:партер\w*|етаж\w*|надземн\w*)', re.I)),
    ('underground', re.compile(r'\bподземн\w*', re.I)),
    # Haul-destination context: "извоз на депо до 10 км" names where the
    # load goes, not what the work is.
    ('depot', re.compile(r'\bдепо\w*', re.I)),
    ('facade', re.compile(r'\b(?:фасад\w*|външн\w*)', re.I)),
    ('interior', re.compile(r'\b(?:вътрешн\w*|интериор\w*|закрит\w*)\b', re.I)),
    ('wet_zone', re.compile(r'\b(?:басе[ий]н\w*|джакуз\w*|саун\w*|солариум\w*|парн\w*\s+бан\w*|хамам\w*|балнео\w*|водолечеб\w*|къпалн\w*|аква\s?парк\w*|аквапарк\w*|спа\b|спа-цент\w*|физиотерап\w*|подводн\w*|санитар\w*\s+(?:въз\w*|помещ\w*|кабин\w*|клет\w*)|санузел\w*|бан\w*|душ\w*|тоалет\w*|w\.?\s?c\.?\b|с\.\s*в\.?|компенсаторн\w*|резервоар\w*|прелив\w*|уле[ий]\w*|плувн\w*)', re.I)),
    # Hospitality/rehab facilities name WHERE the work lands (the same
    # context class as rooms) - a sauna built inside a hotel is still a
    # sauna; the facility itself is never the priced work.
    ('facility', re.compile(r'\b(?:хотел\w*|хоспис\w*|санаториум\w*|рехабилитацион\w*\s+цент\w*|почивн\w*\s+(?:станц\w*|дом\w*)|база\s+за\s+отдих|ваканцион\w*\s+сел\w*|спа-комплекс\w*)', re.I)),
    ('technical', re.compile(r'\b(?:техническ\w*|котелн\w*\s+помещ|помпен\w*\s+помещ|филтърн\w*(?:\s+помещ\w*)?|филтрационн\w*\s+станц\w*|дозаторн\w*\s+станц\w*|машинн\w*\s+помещ|помещ\w*\s+химикал\w*|химикал\w*)', re.I)),
    ('entrance', re.compile(r'\b(?:централ\w*|главн\w*)\s+(?:вход|изход)\w*|\b(?:вход|изход)\s+(?:на|за|към|от)\s+\w+|\bвход\s+на\s+сград\w*', re.I)),
    ('kitchen', re.compile(r'\b(?:кухн\w*|бистр\w*|бюфет\w*|заведен\w*|консумаци\w*)', re.I)),
    ('outdoor', re.compile(r'\b(?:двор\w*|градин\w*|улица\w*|парк(?:инг)?\w*|махал\w*|терен\w*|външ\w*(?!\s+(?:диамет\w*|размер|отвор|обем|дължин\w*|ф\s*\d))|паркур\w*)', re.I)),
    ('trench', re.compile(r'\b(?:в|във)\s+(?:открит\w*\s+)?(?:изкоп\w*|транше\w*)', re.I)),
    ('sidewalk', re.compile(r'\bтротоар\w*|\bпешеходн\w*\s+зон\w*', re.I)),
    ('site', re.compile(r'\bплощадк\w*', re.I)),
    # Generic scope/area nouns ("наранени участъци", "в зоната") name WHERE
    # work lands, never the work itself - context evidence like walls.
    ('area', re.compile(r'\b(?:участ[ъкц]\w*|зон\w*|територ\w*|урбанизиран\w*|площ\b)', re.I)),
    # Basin-bottom, edge and directional placements: "по дъно и стени",
    # "тераси отдолу", "обходни пътеки" are WHERE the work lands - the same
    # class as wall/roof. A place noun never differentiates the priced work.
    ('floor', re.compile(r'\bдън\w*', re.I)),
    ('underneath', re.compile(r'\b(?:отдолу|долу|отгоре|отстрани|долен|долн\w*)\b', re.I)),
    ('terrace', re.compile(r'\bтерас\w*', re.I)),
    ('walkway', re.compile(r'\b(?:обход\w*|п[ъу]тек\w*|але[яий]\w*)\b', re.I)),
    ('hall', re.compile(r'\b(?:зал\w*|хол\w*|коридор\w*|фоа[йи]е\w*)\b', re.I)),
    ('room', re.compile(r'\b(?:ста[яий]\w*|килер\w*|гардероб\w*)\b', re.I)),
    ('bay', re.compile(r'\b(?:еркер\w*|ниш\w*|козирк\w*)\b', re.I)),
    # Corners name where the bead/trim lands - placement context, the same
    # class as wall edges; 'ъгли на басейна' is never the priced work.
    ('corner', re.compile(r'\bъг[лъ]\w*\b', re.I)),
    ('reveal', re.compile(r'\bстрани\w*\s+(?:прозор\w*|врат\w*|отвор\w*)|\b(?:откос\w*|лаг\w*)\b', re.I)),
    # The substrate the finish lands on ("почистване на основата") names the
    # place, not the work - but only when a preposition marks it as the
    # landing surface: a bare "основна мазилка" is the base COAT qualifier,
    # a real work-type word that must keep minting residual.
    ('substrate', re.compile(r'\b(?:на|по|върху|от|в|във)\s+основ\w*', re.I)),
    ('sport', re.compile(r'\b(?:фитнес\w*|баскетбол\w*|вол[еи][ий]бол\w*|тенис\w*)\b', re.I)),
    # Served-utility purpose: "за приток на свеж въздух", "за водоснабдяване"
    # names the system the work serves - destination context like a room
    # name, never the priced action. Object-destinations (за тръба/помпа)
    # stay demanded: an opening FOR a pump is a different scope.
    ('purpose', re.compile(r'\bза\s+[^,;\-–—()]{0,45}?\b(?:приток|отток|въздух|вентилаци|електричеств|захранване|водоснабдяване|водопровод|отоплени|канализаци|инсталаци|комуникаци|осветлени|пречистване|дрениране|отводняване|пожарогасене|обдуш\w*|влизан\w*|достъп\w*|преглед\w*|вода\b|водата\b)\w*(?:\s+(?:на|от|за|към|до)\s+\w+(?:\s+\w+)?|\s+и\s+\w+)*', re.I)),
)
_SURFACE_LOCS = frozenset({'wall', 'ceiling', 'floor', 'column', 'roof', 'plinth', 'staircase'})
# по/върху <phrase> marks the surface work lands on; a material minted
# inside that phrase is substrate, not supply. Adjective gap ≤2 words.
_SUBSTRATE_PREP_RE = re.compile(r"(?:по|върху)(?:\s+\w+){0,2}\s*$")
_EXPOSURE_LOCS = frozenset({'facade', 'interior', 'outdoor'})
# Object-type locations: an ADJECTIVAL surface/exposure qualifier is part of
# WHAT the object is, not where the work lands - "покривни сифон" is a roof
# siphon, a different product than "подови сифон"; "стенна решетка" is a
# wall grille. Prepositional/noun forms ("сифони по покриви", "шпакловка по
# тавани") stay plain ``locations`` - substrate context the gate ignores.
# Only adjectival paradigms are listed, so a bare place noun can never mint
# an object location. Ceiling/staircase/column have no living adjectival
# form in BOQ language and are absent by construction.
_OBJECT_LOCATION_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('roof', re.compile(r'\bпокрив(?:ен|на|но|ни)\b', re.I)),
    ('floor', re.compile(r'\bподов(?:а|о|и)?\b', re.I)),
    ('wall', re.compile(r'\b(?:стенен|стенна|стенно|стенни)\b', re.I)),
    ('plinth', re.compile(r'\b(?:цокълен|цокълна|цокълно|цокълни)\b', re.I)),
    # Exterior = facade for object identity ("външна мазилка" == "фасадна мазилка");
    # interior is its own value, so "вътрешни зидове" vs "фасадни зидове" and
    # "вътрешна" vs "външна канализация" no longer pass on silence (BUGHUNT F6, 2026-11-23).
    ('facade', re.compile(r'\b(?:фасад(?:ен|на|но|ни)|външ(?:ен|на|но|ни|ния|ната|ното|ните))\b', re.I)),
    ('interior', re.compile(r'\bвътреш(?:ен|на|но|ни|ния|ната|ното|ните)\b', re.I)),
)

# Abbreviation / merge repair for corpus and BOQ text. Seed descriptions
# arrive compressed ("доставкаи монтаж", "Дост.и монт.", "доставка и
# монтажна аплик", "осветителнатяло") - parsing and lexical search both do
# better on the expanded form, so this runs inside ``parse_work`` and
# ``search_text_terms`` (stored signatures/search_text stay clean at mint)
# and on the ingest paths that store a row's display description.
#
# Every entry is a REVIEWED, unambiguous rewrite - no dictionary splitting:
# "монтажна основа" (mounting base) is a legitimate adjective and survives
# because ``монтажна`` is only rewritten after ``доставка``; legit compounds
# (безцветна, стъклопакет, полипропилен, бормашина) are simply absent from
# the table. Replacements are fixed-point - expanded output never matches a
# rule again, so the transform is idempotent.
def _abbr(replacement: str):
    """Replace keeping the original's case shape (leading cap or ALL CAPS),
    and insert the space a glued abbreviation dropped: "осв.тяло" ->
    "осветително тяло". Backref replacements (``\\1``) expand through the
    match; everything else is a literal."""
    def repl(match: re.Match[str]) -> str:
        out = (match.expand(replacement) if '\\' in replacement
               else replacement[:1].upper() + replacement[1:]
               if match.group(0)[:1].isupper() else replacement)
        if match.group(0).isupper():
            out = out.upper()
        nxt = match.string[match.end():match.end() + 1]
        if nxt.isalnum():
            out += ' '
        return out
    return repl


def _build_fast_deabbrev(rules_raw: tuple[tuple[str, str], ...]):
    exact_map: dict[str, Any] = {}
    exact_words: list[str] = []
    dotted_rules: list[tuple[re.Pattern[str], Any]] = []
    other_rules: list[tuple[re.Pattern[str], Any]] = []
    simple_word_re = re.compile(r"^\\b([А-Яа-яA-Za-z0-9]+)\\b$")
    for pat_str, repl_str in rules_raw:
        m = simple_word_re.match(pat_str)
        if m and "\\" not in repl_str:
            w = m.group(1)
            exact_words.append(re.escape(w))
            exact_map[w.lower()] = _abbr(repl_str)
        elif r"\." in pat_str and r"\.?" not in pat_str and "|" not in pat_str:
            dotted_rules.append((re.compile(pat_str, re.I), _abbr(repl_str)))
        else:
            other_rules.append((re.compile(pat_str, re.I), _abbr(repl_str)))
    exact_re = (
        re.compile(r"\b(?:" + "|".join(sorted(exact_words, key=len, reverse=True)) + r")\b", re.I)
        if exact_words
        else None
    )

    def _exact_sub(match: re.Match[str]) -> str:
        fn = exact_map.get(match.group(0).lower())
        return fn(match) if fn is not None else match.group(0)

    return exact_re, _exact_sub, tuple(dotted_rules), tuple(other_rules)


_RAW_DEABBREV_PAIRS: tuple[tuple[str, str], ...] = (
        # ── the "доставка и монтаж" family ──
        (r'\bдост\.?\s*и\b', 'доставка и'),                    # "Дост.и" / "Дост. и"
        (r'\bдоставкаи\b', 'доставка и'),                      # и glued to доставка
        (r'\bоствака(?=\s+и\s+монтаж)', 'доставка'),           # leading д eaten
        (r'\bд\s*[+\/]\s*м\b', 'доставка и монтаж'),   # "Д+М" / "д/м" = доставка и монтаж
        # Hyphen / dot bill abbreviations (BUGHUNT F8, 2026-11-23; meanings checked on live
        # corpus rows: м-ж 455 rows 'доставка и м-ж на филтър', д-ка 61, д-ж 8 'д-ж водост.тръби',
        # полаг. 9, зем. 60 'изкоп с багер зем.почви', у-вия 34 / ут. 118 'при 2 ут.у-вия').
        # Unexpanded, a 'Д-КА И М-Ж X' line signed NO operation and could not vote with its
        # spelled-out twin 'Доставка и монтаж на X'.
        (r'\bд-ка\b', 'доставка'),
        (r'\bм-ж\b', 'монтаж'),
        (r'\bд-ж\b', 'демонтаж'),
        (r'\bполаг\.', 'полагане'),
        (r'\bзем\.\s*(?=маси|почв)', 'земни'),
        (r'\bут\.\s*(?=у-ви|услов)', 'утежнени'),
        (r'\bнорм\.\s*(?=у-ви|услов)', 'нормални'),
        (r'\bу-вия\b', 'условия'),
        (r'\bу-вие\b', 'условие'),
        (r'\bдаставка\b', 'доставка'),
        (r'\bдосавка\b', 'доставка'),
        (r'\bдоствка\b', 'доставка'),
        (r'\bдостав\.', 'доставка'),
        (r'\bдост\.', 'доставка'),
        (r'\bопт\.', 'оптични'),
        (r'\b(?:одф|odf)\b', 'оптичен разпределител odf'),
        (r'\bокоплектован\s+компектован\b', 'комплект'),
        (r'\bкация\b', 'канализация'),
        (r'\bвидеоинспекция\b', 'видеонаблюдение'),
        (r'\bвъстановяване\b', 'възстановяване'),
        # монт./мнтаж expand before the phrase rules below so a fully-compressed
        # "дост. монт. X" still lands the missing и.
        (r'\bмонт\.', 'монтаж'),
        (r'\bмнтаж\b', 'монтаж'),
        (r'\bмонатаж\b', 'монтаж'),
        # Bare truncations AFTER the dotted forms above - "дост.и монт на" /
        # "дост и монтаж" carry no dots, so they reach this late phase.
        (r'\bмонт(?!\.)\b', 'монтаж'),
        (r'\bдост(?!\.)\b', 'доставка'),
        (r'\bремонт\.', 'ремонт'),
        (r'\b(hl\s*\d+\w*)\b', r'подов сифон \1'),
        (r'\bвод\.\s*ш\.?', 'водомерна шахта'),
        (r'\bсво\b', 'сградно водопроводно отклонение'),
        (r'\bксо\b', 'канализационно сградно отклонение'),
        # "з.м." / "з.м" = земни маси — the standard bill abbrev; the \b after
        # the optional dot keeps "з. мазилка" (word-initial м) out.
        (r'\bз\.\s*м\.?(?=\s|$|[,.;:])', 'земни маси'),
        (r'\bотвод\.', 'отводняване'),
        (r'\bмазнино\s+задържател\b', 'мазнинозадържател'),
        (r'\bраб\.\s*плот\b', 'работен плот'),
        (r'\bр\s*-\s*ри\b', 'размери'),
        # "Доставка [и] монтажна X" = "доставка и монтаж на X"; the bare pair
        # "доставка монтаж X" is the и-template with и dropped. ``монтажна``
        # elsewhere ("монтажна основа") is a legitimate adjective - untouched.
        (r'\b(доставка\s+)(?:и\s+)?монтажна\b', r'\1и монтаж на'),
        (r'\b(доставка\s+)(?:и\s+)?монтаж\b', r'\1и монтаж'),
        (r'\bмонтажметална\b', 'монтаж метална'),
        (r'\bмонтажрамка\b', 'монтаж рамка'),
        # ── reviewed dotted abbreviations ──
        (r'\bполипроп\.', 'полипропиленови'),
        (r'\bмин\.\s*вата', 'минерална вата'),
        (r'\bтоплоизол\.', 'топлоизолация'),
        (r'\bпомещ\.', 'помещение'),
        (r'\bокач\.', 'окачен'),
        (r'\bпоц\.', 'поцинкована'),           # тръба/шина/скара contexts are feminine
        (r'\bкаб\.', 'кабелна'),               # каб. скара/трасета dominant
        (r'\bосвет\.', 'осветително'),         # осв./освет. тяло dominant
        (r'\bосв\.', 'осветително'),
        (r'\bел\.', 'електрически'),
        (r'\bмод\.', 'модулен'),
        (r'\bвкл\.', 'включително'),
        (r'\bарх\.', 'архитектурен'),
        (r'\bкомпл\.', 'комплект'),
        # KSS tariff compression: "Разв.на X" is "разваляне на X" in the
        # bills (operator-confirmed). The ``на`` guard keeps bare ``разв.``
        # (разводка, разделение) from minting demolition - only the glued
        # or spaced demolition shape expands, so the op layer can veto it.
        (r'\bразв\.\s*на\b', 'разваляне на'),
        (r'\bдеб\.', 'дебелина'),
        (r'\bсимв\.', 'символ'),
        (r'\bрег\.', 'регулируем'),
        (r'\bстр\.', 'строителни'),            # стр. отпадъци dominant
        (r'\bконстр\.', 'конструкция'),
        (r'\bнеутр\.', 'неутрална'),
        (r'\bдр\.', 'други'),
        (r'\bнапр\.', 'например'),
        (r'\bтр\.', 'тръба'),
        (r'\bвънш\.', 'външен'),
        (r'\bпожароизв\.', 'пожароизвестителен'),
        (r'\bсъгл\.', 'съгласно'),
        (r'\bлумин\.', 'луминесцентно'),
        (r'\bалумин\.', 'алуминиев'),
        (r'\bгарн\.', 'гарнитура'),
        (r'\bохр\.', 'охранителна'),
        (r'\bчун\.', 'чугунена'),
        (r'\bкомуникац\.', 'комуникационен'),
        (r'\bмоноф\.', 'монофазен'),
        (r'\bстб\.', 'стълбищна'),
        (r'\bоблиц\.', 'облицовка'),
        (r'\b([IVX]{1,4})ст\.', r'\1 степен'),  # "IIст." = worker class "II степен"
        # ── reviewed glue-merges (both halves observed as corpus words) ──
        (r'\bосветителнатяло\b', 'осветителна тяло'),
        (r'\bелектрическаинсталация\b', 'електрическа инсталация'),
        (r'\bсилнотоковаинстала\b', 'силнотокова инсталация'),
        (r'\bелектрическатабло\b', 'електрическо табло'),
        (r'\bелектрическабо[ий]лер\b', 'електрически бо[ий]лер'),
        (r'\bелектрическаконвектор\b', 'електрически конвектор'),
        (r'\bелектрическавентилатор\b', 'електрически вентилатор'),
        (r'\bелектрическанагревател\b', 'електрически нагревател'),
        (r'\bелектрическауред\b', 'електрически уред'),
        (r'\bелектрическаключове\b', 'електрически ключове'),
        (r'\bелектрическаконтакти\b', 'електрически контакти'),
        (r'\bкабелнаканал\b', 'кабелен канал'),
        (r'\bкабелнашахта\b', 'кабелна шахта'),
        (r'\bкабелнаскара\b', 'кабелна скара'),
        (r'\bламаринакръгли\b', 'ламарина кръгли'),
        (r'\bредуцирвентил\b', 'редуцир вентил'),
        (r'\bбетонпраг\b', 'бетон праг'),
        (r'\bбетонтухли\b', 'бетон тухли'),
        (r'\bбетонконтакт\b', 'бетон контакт'),
        (r'\bвграденбо[ий]лер\b', 'вграден бо[ий]лер'),
        (r'\bтухленастени\b', 'тухлена стени'),
        (r'\bстоманенатръби\b', 'стоманена тръби'),
        (r'\bдървенаврата\b', 'дървена врата'),
        (r'\bалуминиеваврата\b', 'алуминиева врата'),
        (r'\bалуминиевапроводник\b', 'алуминиев проводник'),
        (r'\bдебелинанад\b', 'дебелина над'),
        (r'\bдълбочинадо\b', 'дълбочина до'),
        (r'\bвътрешнабасейн\b', 'вътрешен басейн'),
        (r'\bвътрешнавход\b', 'вътрешен вход'),
        (r'\bпраховобоядисана\b', 'прахово боядисана'),
        (r'\bсиликонмодифицирана\b', 'силиконово модифицирана'),
        # включително is an adverb - it can never legitimately continue into
        # a suffix, so a word boundary failure here is always a merge.
        (r'\bвключително(?=\w)', 'включително'),
        (r'\bPVCтр\b', 'PVC тръба'),
        (r'\bтрошонокаменна\b', 'трошенокаменна'),
        (r'\bсьгл\.', 'съгласно'),
        (r'\bхор\.', 'хоризонтален'),
        (r'\bразл\.\s*шир\.', 'различна ширина'),
        (r'\bсъщ\.', 'съществуваща'),
        (r'\bемуслия\b', 'емулсия'),
        (r'\bзав\.(?=\w)', 'заваряема '),
        (r'\bзав\.', 'заваряема'),
        (r'\bфланец\s+глух\b', 'фланец заглушен'),
        (r'\bфланец\s+рез\.?\s*нам\.?', 'редуциращ фланец'),
        (r'\bполиур\.', 'полиуретанов'),
        (r'\bдоставака\b', 'доставка'),
        (r'\bпрозиводство\b', 'производство'),
        (r'\bхидрозиолац', 'хидроизолац'),
        (r'\bкомпроментир', 'компрометир'),
        (r'\bвъшни\b', 'външни'),
        (r'\bвъшно\b', 'външно'),
        (r'\bск(?=\s+(?:pp|ppr|pe|pvc|пвц|пп|певп|\d|[фø∅]|dn|дн)\b)', 'спирателен кран'),
        (r'\bтск(?=\s+(?:pp|ppr|pe|pvc|пвц|пп|певп|\d|[фø∅]|dn|дн)\b)', 'тротоарен спирателен кран'),
        (r'\bрчк\b', 'ръчно колело'),
        (r'\bфас\.\s*части\b', 'фасонни части'),
        (r'\b[фf]\s*0\s*[/\-–]\s*(\d+)\s*(?:мм|mm)?\b', r'0-\1мм'),
        (r'\(\s*0\s*[-–/]\s*(\d+)\s*\)\s*(?:мм|mm)?', r'0-\1мм'),
        (r'(\b(?:зърнометр\w*|фракц\w*)\s*(?:с\s+размери\s+)?(?:d\s*=\s*|до\s+)?)(\d+)\s*[/]\s*(\d+)', r'\1\2-\3'),
        (r'(\b(?:зърнометр\w*|фракц\w*)\s*(?:с\s+размери\s+)?(?:d\s*=\s*)?/?\s*0\s*[-–/]\s*\d+)\b(?!\s*(?:мм|mm))', r'\1мм'),
)
_DEABB_EXACT_RE, _DEABB_EXACT_SUB, _DEABB_DOTTED_RULES, _DEABB_OTHER_RULES = _build_fast_deabbrev(_RAW_DEABBREV_PAIRS)
_DEABB_CACHE: dict[str, str] = {}


def deabbreviate(text: str | None) -> str:
    """Expand reviewed abbreviations and unglue merged words. Idempotent."""
    if not text:
        return ''
    cached = _DEABB_CACHE.get(text)
    if cached is not None:
        return cached
    if not _BG.search(text):
        _DEABB_CACHE[text] = text
        return text
    out = text
    if _DEABB_EXACT_RE is not None:
        out = _DEABB_EXACT_RE.sub(_DEABB_EXACT_SUB, out)
    if '.' in out:
        for pattern, replacement in _DEABB_DOTTED_RULES:
            out = pattern.sub(replacement, out)
    for pattern, replacement in _DEABB_OTHER_RULES:
        out = pattern.sub(replacement, out)
    # hard-bounded: 262k full-line keys cost hundreds of MB for zero additional
    # hit-rate over 64k - the working set is bounded by corpus+query phrasing.
    if len(_DEABB_CACHE) > 65536:
        _DEABB_CACHE.clear()
    _DEABB_CACHE[text] = out
    _DEABB_CACHE[out] = out
    return out


# Site operations bundled around the priced object - dig, refill, haul,
# drain, compact - are priced per object elsewhere, so a quotation silent
# about them is missing evidence, never a contradiction. Everything else
# is part of the priced verb bundle and a gap is a conflict.
ANCILLARY_OPS = frozenset({'excavate', 'backfill', 'haul', 'load', 'drain', 'fill', 'compact',
                           'bore', 'weld', 'level', 'prune', 'grout', 'trace', 'prepare'})

# Whole phrases that annotate a detail, not the work itself. Masked before
# residual vocabulary is read so "топла връзка" stops counting as two
# unexplained words while "топла вода" (hot-water service, a real material
# distinction on PP тръби lines) keeps its meaning.
_ANCILLARY_DETAIL_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r'\(\s*в\s+помещени\w*[^)]*\)', re.I),
    re.compile(r'\bтопл\w*\s+връзк\w*', re.I),
    re.compile(r'\bс\s+помпа(?:\s+и\s+(?:електрически|ел\.?)\s*агрегат)?\b', re.I),
    re.compile(r'\bс\s+ширина\s+\d+(?:[.,]\d+)?\s*до\s+\d+(?:[.,]\d+)?\s*м?\s+и\s+дълбочина\s+от\s+\d+(?:[.,]\d+)?\s*до\s+\d+(?:[.,]\d+)?\s*м?\b', re.I),
    re.compile(r'(?:-\s*)?\bв\s+(?:стом(?:анена|\.)?\s*|певп\s*)?обс(?:адна|\.)?\s*(?:тръба|тр\.?)\s*(?:[фø∅]\s*\d+)?\b', re.I),
    re.compile(r'\b(?:и\s+разбиване\s+на\s+|включително\s+)?(?:бетонова\s+)?основа\s+под\s+(?:тях|нея)\b', re.I),
    re.compile(r'\bза\s+тротоарна\s+настилка\b', re.I),
    re.compile(r'\bпод\s+паважна\s+настилка\b', re.I),
    re.compile(r'\bкато\s+\d+\s*%\s+от\s+теглото\s+на\s+пясъка\s+е\s+сух\s+цимент\b', re.I),
    re.compile(r'\bс\s+демонтирания\s+паваж\b', re.I),
    re.compile(r'\bс\s+рчк\b|\bза\s+pn\s*\d+\b', re.I),
    re.compile(r'\bи\s+повторно\s+промиване\b', re.I),
    re.compile(r'\b(?:указан\w*|посочен\w*|определен\w*)\s+(?:място\s+)?от\s+възложител\w*\b', re.I),
    re.compile(r'\b(?:до\s+)?посочен\w*\s+мяст\w*\b', re.I),
    re.compile(r'\bне\s+повече\s+от\s+\d+(?:[.,]\d+)?\s*(?:км|km)\b', re.I),
    re.compile(r'\bза\s+ограничаване\s+(?:на\s+)?дълбочината(?:\s+на)?\b', re.I),
    re.compile(r'\b(?:и\s+)?всички\s*,?\s*свързани\s+с\s+това\s+(?:присъщи\s+|необходими\s+)?разходи\b', re.I),
    re.compile(r'\bвсички\s+необходими\s+разходи\b', re.I),
    re.compile(r'\bна\s+(?:челн\w*\s+|електромуф\w*\s+)?заварк\w*\b', re.I),
    re.compile(r'\b(?:в|във)\s+(?:открит\w*\s+)?изкоп\w*\b', re.I),
    re.compile(r'\bс\s+микрофаск\w*(?:\s+и\s+вграден\w*\s+дистанционер\w*)?\b', re.I),
    re.compile(r'\b(?:коефициент\s+на\s+(?:хлъзгане|плъзгане|подхлъзване)\s*)?(?:srt|срт)\s*[=:>-]?\s*\d+\b', re.I),
    re.compile(r'\bбдс(?:\s*en|\s*ен)?(?:\s*iso)?\s*[\d:.-]+\b', re.I),
    re.compile(r'\bпо\s+(?:приложен\s+)?детайл\b(?:\s*[-–]\s*за\s+вертикални\s+и\s+хоризонтални\s+чупки\s+и\s+фасонни\s+части)?(?:\s*\(показани\s+на\s+мп\))?', re.I),
    re.compile(r'\bнаклонен\w*\s+за\s+лице\b', re.I),
    re.compile(r'\bсъс\s+структурн\w*\s+матриц\w*.*$', re.I),
    re.compile(r'\bза\s+многократн\w*\s+употреб\w*\b', re.I),
)


@lru_cache(maxsize=131072)
def is_structural(text: str | None) -> bool:
    """Administrative/title row detection - not a priceable line of work.

    Beyond the explicit ``_HEADER``/``_TITLE_ADMIN`` markers, a line is a
    title when it names *no operation* and takes one of the heading shapes:
    outline numbering (``1.1. Съоръжения``), a lead-in trailing colon
    (``Сертификат за контрол ... за:``), or an all-caps trade label
    (``ВОДОПРОВОД``, ``ОПОВЕСТИТЕЛНА ИНСТАЛАЦИЯ``). Operation vocabulary
    (``монтаж``, ``демонтаж``, ``полагане`` ...) keeps a line priceable
    however it is shaped; material/object vocabulary keeps it a context
    header so dimension fragments (``Ф63``) still inherit its identity.
    """
    text = (text or '').strip()
    if not text:
        return False
    if _HEADER.search(text) or _TITLE_ADMIN.match(text):
        return True
    if not _LOWER_LETTER.search(text) and _CAPS_LETTER.search(text) and not _TITLE_SPEC.search(text):
        if text.strip().lower() in {
            "водопровод",
            "сградно водопроводно отклонение",
            "канализация",
            "електро",
            "електроинсталация",
            "мълниезащитна инсталация",
            "фотоволтаична централа",
            "пусково-наладъчни работи",
            "овк",
            "ови",
            "архитектура",
            "конструкции",
            "пътна част",
            "вертикална планировка",
            "благоустрояване",
            "озеленяване",
            "оповестителна инсталация",
        }:
            return True
    if _ANY_OP_RE.search(text):
        return False
    has_material = bool(_ANY_MATERIAL_RE.search(text))
    if _TITLE_NUMBERED.match(text):
        return not has_material
    if _TITLE_TRAILING.search(text) and not _TITLE_SPEC.search(text):
        return not has_material and not bool(_ANY_OBJECT_RE.search(text))
    return False


@lru_cache(maxsize=131072)
def identity_text(text: str | None) -> str:
    from app.modules.cost_match.matcher import normalize_text

    norm = normalize_text(text)
    norm = re.sub(r"\s+краина цена\s*$", "", norm)
    # Strip every trailing clause that is itself pure boilerplate. The first
    # tail marker (включително…) may open real bundled work, so a single
    # all-or-nothing cut either keeps contract padding (съгласно
    # изискванията на ТС) inside the scored head - where its stems forge
    # "content overlap" with unrelated rows - or discards genuine work.
    # Scanning the markers back-to-front keeps the work and drops only the
    # clauses that carry none.
    for marker in reversed(list(_TAIL.finditer(norm))):
        if _is_boilerplate_clause(norm[marker.start():]):
            norm = norm[:marker.start()].strip()
    return norm


@dataclass(frozen=True)
class WorkIdentity:
    object: str | None
    operations: frozenset[str]
    scope: str | None
    materials: frozenset[str]
    specs: tuple[tuple[str, frozenset[str]], ...]
    tail: frozenset[str]
    excluded: frozenset[str]
    locations: frozenset[str]
    bundled_ops: frozenset[str] = frozenset()
    object_locations: frozenset[str] = frozenset()
    # Which THING of the family the line names (``work_definitions_bg.json`` "kinds"); empty = the genus.
    kinds: frozenset[str] = frozenset()
    # The words the family's patterns matched - how the line itself names the object.
    name: frozenset[str] = frozenset()


def _number(value: str) -> str:
    return format(Decimal(value.replace(',', '.')).normalize(), 'f')


_WORD_TOKEN_RE = re.compile(r"[^\W_]+")
_FUSED_MAT_DIA_RE = re.compile(r"\b(рвс|пвц|тр)(ф\d)")
_LOC_PREP_RE = re.compile(r"\b(?:под\s+(?:дъно|фундамент\w*|основ\w*)|от\s+долен\s+ръб)\b")
# Sequence clauses ('преди полагане на X', 'след демонтаж на Y') describe
# when this work happens relative to OTHER work steps - the objects and
# materials inside them belong to the other step, not to this line's
# priced content. Gerund-ending guard (не/ме/аж/еж/ана/яна) keeps object
# nouns such as 'преди помпа' (pump upstream position) unstripped.
_SEQ_CLAUSE_RE = re.compile(
    r"\b(?:преди|след)\s+(?:[^\W\d_]{3,}(?:не|ме|аж|еж|ана|яна)|доставка)\s+на\s+[^,.;\-–—]+"
    r"|\(\s*в\s+помещени\w*[^)]*\)",
    re.I,
)
_REINSTALL_RE = re.compile(r"\b(?:обратен|обратно|повторен|повторно)\b.{0,20}\bмонтаж")
_LEADING_BACKFILL_RE = re.compile(r"^\s*(?:обратно\s+засипване|засипване|обратен\s+насип|зариване)\s+на\b")
_STUD_FRAME_RE = re.compile(
    r"щендерн\w*|преградн\w*|конструкц\w*\s+от\s+(?:\w+\s+){0,2}(?:гипскартон|"
    r"гипсокартон|гипсофазер|гипсфазер|гипсофибр|гипсфибр|плоскост)",
    re.I)
_SUSPENDED_CEILING_RE = re.compile(
    r"(?:окачен\w*|подвесен\w*|суспенд\w*)(?:\s+\S+){0,3}\s+таван\w*|"
    r"таван\w*\s+(?:от|с)\s+(?:гипсокартон|гипскартон|гипсофазер|гипсфазер|"
    r"плоскост\w*|фазер\w*)|"
    r"(?:гипс[\s\-]*картон|гипсокартон|гипсофазер|гипсфазер|плоскост\w*|"
    r"фазер\w*)(?:\s+\S+){0,3}\s+(?:по|на)\s+таван\w*",
    re.I)
_FLOOR_TILE_RE = re.compile(
    r"(?:по|на|за)\s+под\w*|\bнастилк\w*|\bподов\w*\s+настилк\w*",
    re.I)
_REDUCER_RE = re.compile(r"реду[кц]\w*|преходн\w*\s+(?:муф|елемент|част|фитинг)", re.I)
_EXPLICIT_INSTALL_RE = re.compile(
    r"\b(?:монтаж|монтиране|полагане|поставяне|зидане|иззиждане|бетониране|"
    r"боядис\w*|лакиране|шпакловане|измазване|облиц\w*|обшив\w*|вгра[дж]дан\w*|"
    r"закреп\w*|сглоб\w*|инсталир\w*|дюбелиран\w*|леене|залеп\w*|лепене|"
    r"засаждане|засяване|направа\s+и\s+(?:разваляне|демонтаж))\b"
)
# Passive participles describing how an existing object is attached -
# "панели, монтирани на метална рамка" - are the removed object's STATE,
# not a billed install operation. Noun forms (``монтиране``, ``монтаж``)
# end in -не/-аж and are NOT matched: the optional suffix group carries
# only participle endings, so nouns fail the trailing ``\b``.
_STATE_PARTICIPLE_RE = re.compile(
    r"\b(?:монтиран|поставен|вграден|закрепен|прикрепен|изграден|укрепен|"
    r"захванат|вързан|вкопан|закован|наден)(?:а|о|и|ът|ата|ите)?\b",
    re.I)
# A delivered-package head: "система/комплект" priced with its materials is
# the supplied composite, never labour on a site-owned thing. The literal
# "доставка" verb need not appear - the package naming plus its parts carry
# the same scope fact.
_SYSTEM_HEAD_RE = re.compile(r"\b(?:систем\w*|комплект\w*)\b")
# ...but a work verb governing the package head ("монтаж на отоплителна
# система", "изпълнение на ... система") is install/service on what the site
# already bought - the implied-supply fold must not fire there.
_INSTALLED_SYSTEM_RE = re.compile(
    r"\b(?:монтаж|монтиране|демонтаж|демонтиране|полагане|поставяне|"
    r"изграждане|изпълнение|направа|ремонт|подмяна|обновяване|обслужване|"
    r"преглед|поддръжка|изпитване|почистване|настро[ий]ка)\w*\s+на\s+"
    r"(?:[^\W\d_]+\s+){0,3}(?:систем\w*|комплект\w*)"
)
_SUPPLY_RE = re.compile(r"\bдоставка\b")
_NO_SUPPLY_RE = re.compile(r"\b(?:без\s+(?:доставка|материал\w*)|само\s+труд|труд\s+само)\b")
# A work verb bound to 'съществуващ' prices labour on an object the site
# already owns ("Монтаж на съществуващи врати" re-hangs the leaves - no
# door is bought). It is labour scope, so доставка+монтаж rows conflict.
_EXISTING_OBJ_WORK_RE = re.compile(
    r"\b(?:монтаж|монтиране|демонтаж|демонтиране|ремонт|преместване|"
    r"поставяне|закрепване|сглобяване|вграждане|пренареждане|"
    r"полагане|изтегляне|изваждане|сваляне|прокарване)\s+на\s+"
    r"(?:съществуващ\w*|същ\b|стар(?:о|а|и|ия|ият|ията|ата|ите|те)?\b)"
)
# Install-class ops place a billable object, so the object's supply is inside
# the rate: "Полагане СВТ 4х185" prices cable+laying the same as "Доставка и
# полагане". Labour-class ops (демонтаж, ремонт, почистване, изкоп...) act on
# an existing thing and carry no object supply - they stay out of this set.
_INSTALL_SUPPLY_OPS = frozenset(
    {"install", "pull", "reinforce", "insulate", "grout", "prime"}
)
# ...but only for objects CONSUMED IN PLACE: "полагане на геотекстил" must buy
# the geotextile, it cannot already be on site. Equipment objects (радиатор,
# вентилатор, врата) can pre-exist and be mounted - unstated supply is never
# invented for them, scope stays None/labour-evidence.
_SUPPLY_IMPLIED_FAMILIES = frozenset({
    'adhesive', 'backer_rod', 'board', 'cable', 'cable_joint', 'cable_tray',
    'cladding', 'concrete', 'concrete_floor', 'concrete_slab', 'crack', 'curb',
    'drain_channel', 'drain_grate', 'drywall', 'duct', 'emulsion', 'film',
    'flooring', 'foundation', 'gasket', 'geogrid', 'geotextile',
    'granite_stairs', 'insulation', 'joint_seal', 'lane_rope', 'marking',
    'ceiling', 'partition',
    'masonry', 'mesh', 'niche', 'paint', 'pavement', 'pipe', 'plaster',
    'plant', 'primer', 'putty', 'reinforcement', 'screed', 'sheet_metal',
    'stairs', 'stair_facing', 'step', 'steel_beam', 'steel_column',
    'steel_purlin', 'steel_structure', 'subbase', 'tiling', 'vapour_barrier',
    'wall_opening', 'warning_tape', 'waterproofing',
})
# "на/с нов(и) X" names a supplied replacement - a mixed line
# ("Демонтаж на съществуващи и монтаж на нови врати") still buys the new
# objects and is not labour-only. 'на ново място' is a location, exempt.
_NEW_OBJECT_RE = re.compile(r"\b(?:на|с)\s+нов[а-я]+(?=\s|$)(?!\s+място)")
# "подмяна/замяна/смяна на X" replaces the object - the new one is bought,
# so the price composition is supply+install even though the verb is
# repair-class. Same doctrine as _NEW_OBJECT_RE's "с нови" promotion.
_REPLACE_OBJECT_RE = re.compile(
    r"\b(?:подмян\w*|замян\w*|замен\w*|смян\w*|смен\w*)\s+на\b")
# Ops that take material AWAY rather than supply it - a material mention
# under these is the removed load, not a priced supply ("извозване на
# земни маси", "демонтаж на стари тръби"). ``pull`` stays out: cable
# pulling installs the cable. ``clean`` stays out: cleaning supplies the
# consumables it uses.
_REMOVAL_OPS = frozenset(
    {'haul', 'transport', 'load', 'unload', 'demolish', 'dismantle', 'excavate'})
_JOINT_ROPE_RE = re.compile(r"\b(?:уплътнител\w*\s+връв\w*|въже\w*.*\bфуг\w*|връв\w*.*\bфуг\w*)\b")
_PIPE_BORE_RE = re.compile(r"\bпевп\b|[фø∅]\s*\d+|\bdn\s*\d+")
# Polyethylene grade marker: PE80 / PE100 / ПЕВП 100 / HDPE 100 (see the bare-bore rule).
_PE_GRADE_RE = re.compile(r"(?<!\w)(?:pe|пе|певп|hdpe|pehd)\s*-?\s*(80|100)(?!\d|[.,]\d|\s*мм|\s*mm)", re.I)
_JOINT_WORD_RE = re.compile(r"\bфуг\w*|\bвръв\w*|\bвъже\w*")
_SUBBASE_LAYER_RE = re.compile(r"\b(?:дренаж\w*\s+сло\w*|сло\w*|възглавниц\w*|подложк\w*|основ\w*|пласт|банкет\w*|зърнометр\w*|легл\w*|присипк\w*)\b")
_PIPE_FORM_RE = re.compile(r"\b(?:тръб\w*|гофриран\w*|тръбопровод\w*|канал\w*\s+за\s+кабел)\b")
_CABLE_PURPOSE_RE = re.compile(r"\bза\s+(?:кабел\w*|проводник\w*|ел\.?(?:ектрическ\w*)?\s+инсталац\w*)\b")
_CASING_STRIP_RE = re.compile(
    r"(?:-\s*)?\bв\s+(?:стом(?:анена|\.)?\s*|певп\s*)?обс(?:адна|\.)?\s*(?:тръба|тр\.?)\s*(?:[фø∅]\s*\d+)?"
    r"|\bпо\s+спец(?:ификация|\.)?\s*[a-zа-я]{1,4}\s*[-–]?\s*\d+\b"
    r"|\bбдс(?:\s*en|\s*ен)?(?:\s*iso)?\s*[\d:.-]+.*$"
    r"|\b(?:srt|срт)\s*[=:>-]?\s*\d+\b"
    r"|\bсъс\s+структурн\w*\s+матриц\w*.*$",
    re.I,
)
_WIDTH_RE = re.compile(r"\bшир(?:ина|\.)?\b", re.I)
_DEPTH_RE = re.compile(r"\bдълб(?:очина|\.)?\b", re.I)
# Trench depth by the bill symbol: "Н = или < 2 м", "H<2м", "Н до 2м" (Cyrillic or Latin H).
_H_DEPTH_RE = re.compile(r"(?<!\w)[НH]\s*(?=(?:=|<|≤|>|до\b))", re.I)
_INCHES_RE = re.compile(r"(?<!\w)(?:[фФ∅Øø]|DN\s*)?\s*(\d+(?:[.,]\d+)?(?:\s+\d+/\d+|/\d+)?)\s*(?:\"|″|``|''|'|′|инч\w*)", re.I)
_INCH_DENOMINATORS = frozenset({'2', '4', '8', '16', '32'})

# Nominal inch-to-DN bore equivalence ("СК 2\" PN10" == "СК 50 PN10",
# "тръба 2\"" == "тръба ф50"). Shared by the sign-time spec fold and the
# v1 compare-time bridge below.
_INCH_TO_DN = {'0.5': '15', '0.75': '20', '1': '25', '1.25': '32',
               '1.5': '40', '2': '50', '2.5': '65', '3': '80', '4': '100'}


def inch_sizes(text: str, *, mixed_numbers: bool = False) -> tuple[set[str], set[str]]:
    """The inch sizes ``text`` declares, and the numerals their marks consume.

    Inch punctuation is semantic. Backticks and doubled apostrophes are
    common Bulgarian workbook spellings of the inch mark. A single prime is
    accepted only on fraction values ('1/2''', 'ф3/4'') - on a whole number
    it means feet, not inches. The consumed numerals belong to the mark:
    'ф1/2''' is one bore, not Ø1 plus a 1x2 pair.

    ``mixed_numbers`` reads '11/2"' as 1 1/2" - bills drop the space, and no
    pipe is eleven halves of an inch. Off for ``parse_work``: the
    ``canonical_work`` signatures stored on the corpus were minted without
    it, and no lane re-signs them for a reading change (2026-12-03).
    """
    values: set[str] = set()
    members: set[str] = set()
    for match in _INCHES_RE.finditer(text):
        value = match.group(1).replace(',', '.')
        mark = match.group(0).rstrip()
        single_prime = (mark.endswith("'") and not mark.endswith("''")) or mark.endswith('′')
        try:
            if ' ' in value.strip():
                whole, fraction = value.split()
                numerator, denominator = fraction.split('/')
                if not Decimal(denominator) or _number(denominator) not in _INCH_DENOMINATORS:
                    continue
                number = Decimal(whole) + Decimal(numerator) / Decimal(denominator)
                members.update({_number(whole), _number(numerator), _number(denominator)})
            elif '/' in value:
                numerator, denominator = value.split('/')
                if not Decimal(denominator) or _number(denominator) not in _INCH_DENOMINATORS:
                    continue
                if (mixed_numbers and len(numerator) >= 2
                        and Decimal(numerator) > Decimal(denominator)
                        and 0 < int(numerator[-1]) < int(denominator)):
                    whole, last = numerator[:-1], numerator[-1]
                    number = Decimal(whole) + Decimal(last) / Decimal(denominator)
                    members.update({_number(numerator), _number(whole), _number(last),
                                    _number(denominator)})
                else:
                    number = Decimal(numerator) / Decimal(denominator)
                    members.update({_number(numerator), _number(denominator)})
            else:
                if single_prime:
                    continue
                number = Decimal(value)
        except (InvalidOperation, ValueError):
            continue
        values.add(format(number.normalize(), 'f'))
    return values, members

# Families billed by nominal bore: on these objects a leftover numeral in
# the standard DN/OD band IS the diameter ("фланец глух 80" == "фланец ф80",
# "клапан PVC 90" == "клапан ф90") - marked notations (ф/Ø/DN/PN/inch) are
# already consumed by notation(), so only truly bare numerals qualify.
# Objects priced by other counts (tank volume, collector outlets, cable
# section, luminaire wattage) are deliberately absent.
_DN_BORE_OBJECTS = frozenset({
    'pipe', 'valve', 'elbow', 'tee', 'coupling', 'reducer', 'fitting',
    'duct', 'damper', 'siphon', 'downpipe', 'water_meter', 'strainer',
    'air_valve', 'branch_connection', 'flex_connector', 'compensator',
    'diffuser', 'silencer', 'pool_fitting', 'rainwater_hopper', 'gasket',
})
_DN_BARE_NUMERALS = frozenset(str(n) for n in (
    10, 15, 16, 18, 20, 22, 25, 28, 32, 35, 40, 42, 50, 54, 57, 63, 65, 75,
    76, 80, 89, 90, 100, 108, 110, 125, 133, 140, 150, 159, 160, 180, 200,
    219, 225, 250, 273, 300, 315, 325, 350, 355, 377, 400, 426, 450, 500,
    530, 560, 600, 630, 700, 710, 800, 900, 1000, 1100, 1200))
_EXTRA_SPEC_RES = (
    ('flow_m3d', re.compile(r"(\d+(?:[.,]\d+)?)\s*[mм](?:3|³)\s*/\s*(?:d|ден|д)\b", re.I)),
    ('pressure_pa', re.compile(r"(\d+(?:[.,]\d+)?)\s*pa\b", re.I)),
    ('voltage', re.compile(r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(?:v|в)\b", re.I)),
    ('protection_ip', re.compile(r"(?<!\w)[iі][pр]\s*(\d+)\b", re.I)),
    # Collector/manifold circuit count names the product variant - a 12-
    # circuit табло is not a 4-circuit one.
    ('circuits', re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*[-–]?\s*(?:извод\w*|лъч\w*)", re.I)),
)
# Flow rate mirrors wattage: ``2000÷3200m³/h`` mints the two envelope
# bounds, ``до``/``над`` mint one, a bare ``3200м3/ч`` a point. ``м3/час``
# is the common Bulgarian spelling and must not slip past extraction.
_FLOW_M3H_RE = re.compile(
    r"(?:(?:от\s+)?(\d+(?:[.,]\d+)?)\s*(?:[-–—÷xх×]|до)\s*)?"
    r"(\d+(?:[.,]\d+)?)\s*[mм](?:3|³)\s*/\s*(?:h|ч|часа?)\b", re.I)
_WATT_RE = re.compile(r"(?:(\d+(?:[.,]\d+)?)\s*[-–—]\s*)?(\d+(?:[.,]\d+)?)\s*(?:w|вт)\b(?!\w)", re.I)
_WATT_BOUND_RE = re.compile(r"(?<!\w)(до|под|над)\s*$")
_REPAIR_PURPOSE_RE = re.compile(
    r"\bза\s+(?:ремонт\w*|възстанов\w*|поправ\w*|подмян\w*|реконстр\w*|обнов\w*|поднов\w*)"
    r"(?:\s+и\s+(?:ремонт\w*|възстанов\w*|поправ\w*|подмян\w*|реконстр\w*|обнов\w*|поднов\w*))*", re.I)
_EARTH_SOIL_RE = re.compile(r"\bземн\w*\s+почв|\bз\.?\s*п\.?\b", re.I)
_ROCK_SOIL_RE = re.compile(r"\bскалн\w*\s+почв", re.I)
_LEAF_SINGLE_RE = re.compile(r"\b(?:единичн\w*|еднокрил\w*)\b", re.I)
_LEAF_DOUBLE_RE = re.compile(r"\b(?:дво[ий]н\w*|двукрил\w*)\b", re.I)
_SAND_BASE_RE = re.compile(r"\bпясъчн\w*\s+(?:основ\w*|легл\w*|възглавниц\w*|подложк\w*)", re.I)
# Prepared-mix nouns: разтвор/мортир/замазка (but never ``смес`` - an
# ``асфалтова смес`` keeps its asphalt). A run of binder adjectives before
# the noun marks the whole phrase as one mix, not separate materials.
_BINDER_IDS = frozenset({"cement", "sand", "lime", "gypsum", "lime_cement"})
_MIX_PHRASE_RE = re.compile(
    r"(?:\b(?:цимент\w*|цим\b|п[яъ]съ[кч]\w*|варов\w*|вароцимент\w*|гипс\w*)[\s,\-–]*){1,4}"
    r"(?:разтвор\w*|мортир\w*|замазк\w*)", re.I)
_MIX_WORD_RE = re.compile(r"\b(?:разтвор\w*|мортир\w*)\b", re.I)
_CONC_BASE_RE = re.compile(r"\bбетон\w*\s+(?:основ\w*|легл\w*|подложк\w*)", re.I)
# Adjective-of-chemistry + лепило: the adhesive's type word is a consumable
# descriptor, never the line's priced material ("с полиуретаново лепило").
_BONDING_PHRASE_RE = re.compile(r"\b\w+(?:ов|ен|на|но|ни|не|ове|во|ово|ва)\s+лепил\w*", re.I)


@lru_cache(maxsize=131072)
def _normalized_parse_text(text: str) -> str:
    """The normalization ``parse_work`` applies before pattern matching -
    shared so a caller can re-derive what sits past the tail marker."""
    from app.modules.cost_match.matcher import (
        _deconfuse_word,
        _strip_example_spans,
        fold_accents,
    )

    text = _strip_example_spans(text)
    norm = fold_accents(text.replace('∅', 'ф').replace('Ø', 'ф').replace('ø', 'ф')).lower()
    # Concept regexes must see the same tokens the scorer does: a stray
    # Latin letter inside a Cyrillic word ("РVС") is folded to Cyrillic
    # here just as ``normalize_text`` folds it for token comparison,
    # otherwise "рvс" never reaches the pvc material pattern.
    norm = _WORD_TOKEN_RE.sub(lambda m: _deconfuse_word(m.group(0)), norm)
    # A material prefix fused to the diameter mark is two facts, not one
    # word: "рвсф25" is "рвс ф25" - the pipe's material and its bore.
    norm = _FUSED_MAT_DIA_RE.sub(r"\1 \2", norm)
    # Compressed source text ("дост.и монт.метална") parses as real ops only
    # after the reviewed expansions run - before the tail marker, so a fixed
    # "вкл." -> "включително" still marks boilerplate.
    return deabbreviate(norm)


@lru_cache(maxsize=131072)
def _tail_operations(text: str) -> frozenset[str]:
    """Operation families matched only inside the включително tail.

    Ops parse over the whole text, so scope a line bundles past its tail
    marker (изкоп whose dump must be 'оформен', формиране на насип) lands
    in the identity set. A richer side whose extra ops live only in that
    tail has bundled work, not a different job - the same class as the
    dig/fill/haul families ANCILLARY_OPS already excuses."""
    norm = _normalized_parse_text(text)
    marker = _TAIL.search(norm)
    if marker is None:
        return frozenset()
    tail = norm[marker.end():]
    return frozenset(value for value, pattern in _OP_RES if pattern.search(tail))


# Tender BOQ-hierarchy boilerplate. EOP/КСС dumps flatten the workbook
# outline into the description cell: "Изпълнение на СМР по ЕСМ 4: Подмяна
# на дограма" is "Подмяна на дограма" priced under ЕСМ 4. The outline
# path is provenance, not work - it rides the same words on every item
# of the section and would fake identity between unrelated lines.
_BOILERPLATE_HEAD_RES = (
    re.compile(
        r"^\s*(?:(?:изпълнение|съпътстващи работи по\s+изпълнението)\s+на\s+)?"
        r"(?:смр|строително[\s-]монтажни работи)\s+"
        r"(?:по\s+)?есм\s*№?\s*[-–—]?\s*[а-яa-z]?\d+[.:]?\s*[:–—-]\s*", re.I),
    re.compile(
        r"^\s*съпътстващи работи по\s+изпълнението на\s+"
        r"есм\s*№?\s*[-–—]?\s*[а-яa-z]?\d+\s*[:.–—-]\s*", re.I),
    re.compile(r"^\s*есм\s*№?\s*[-–—]?\s*[а-яa-z]?\d+\s*[:.–—-]\s*", re.I),
    re.compile(r"^\s*помощна количествена сметка\s+(?:смр\s+)?за\s+", re.I),
    re.compile(r"^\s*дейност\s*\d+\s*[:.–—-]\s*", re.I),
    re.compile(
        r"^\s*(?:смр|строително[\s-]монтажни работи)\s*[:–—-]\s*", re.I),
)
_BOILERPLATE_TAIL_RES = (
    re.compile(
        r"[-–—:(/\s]*\b(?:по\s+)?помощна\s+"
        r"(?:колич[еи]ствен\w*(?:[-\s]стойност\w*)?\s+)?сметка\s*№?\s*\d*\s*[).\/]?\s*$",
        re.I),
)
# Whole-line tender administration: contingency rows, activity headers,
# bare measure references. These carry no unit work - a "price" on them
# is a section subtotal, never a rate a bidder can reuse.
_BOILERPLATE_WHOLE_RES = (
    re.compile(r"^\s*непредвидени\s+(?:разходи|работи)\b", re.I),
    re.compile(r"^\s*основна дейност\b", re.I),
    re.compile(r"^\s*дейности пряко свързани с изпълнението на есм\b", re.I),
    re.compile(r"^\s*задължителни смр\b", re.I),
    re.compile(r"^\s*(?:смр|есм|помощна количествена сметка)\s*\.?\s*$", re.I),
    re.compile(
        r"^\s*изпълнение на\s+(?:смр|строително[\s-]монтажни работи)\s*\.?\s*$",
        re.I),
)


# A bracketed inclusion clause in the MIDDLE of a line ("Доставка и монтаж (включително
# крепежни елементи) на ТАВАН ...") is still an inclusion: the object comes after it. Read where
# it stands, the tail marker cut the line before its own object and the line signed no family.
_MID_INCLUSION_PAREN_RE = re.compile(r"\(\s*(?:вкл\.?|включително|включва\w*)[^()]*\)", re.I)
_WORD_AFTER_RE = re.compile(r"[^\W\d_]{3,}")
# Room and drawing-position references say WHERE in the building the item goes ("пом.4-03/ 04;
# 5-06/ 08/ 09", "(поз. 4)"), never what the work is - and their digits read as dimension pairs.
_ROOM_REF_RE = re.compile(
    r"[,;]?\s*\bпом(?:ещени[ея])?\.?\s*\d+\s*-\s*\d+(?:\s*/\s*\d+)*"
    r"(?:\s*;\s*\d+\s*-\s*\d+(?:\s*/\s*\d+)*)*", re.I)
_POSITION_REF_RE = re.compile(r"\(\s*поз\.?\s*\d+\s*\)", re.I)


def strip_boilerplate(text: str) -> str:
    """Remove tender-outline boilerplate from a description."""
    if not text:
        return text
    from app.modules.cost_match.matcher import split_glued_words

    text = split_glued_words(text)
    for pat in _BOILERPLATE_HEAD_RES:
        text = pat.sub("", text)
    for pat in _BOILERPLATE_TAIL_RES:
        text = pat.sub("", text)
    text = _ROOM_REF_RE.sub(" ", text)
    text = _POSITION_REF_RE.sub(" ", text)
    mid = _MID_INCLUSION_PAREN_RE.search(text)
    if mid is not None:
        rest = text[mid.end():]
        if _WORD_AFTER_RE.search(rest.split("(", 1)[0]):
            text = f"{text[:mid.start()]} {rest.strip()} {mid.group(0)}"
    return text.strip()


def is_boilerplate(text: str) -> bool:
    """True when the whole description is tender administration."""
    if not text:
        return True
    if any(pat.search(text) for pat in _BOILERPLATE_WHOLE_RES):
        return True
    return not strip_boilerplate(text)


# Deverbal process nouns (-ване/-яне/-ане/-ене) name the billed ACTION,
# never the priced object: "боядисване" is the paint op's own name and
# "анкериране" the reinforce op's. Concrete thing-nouns that merely
# double as ops (армировка = rebar AND reinforcing) end in noun endings
# and keep their object claim; system nouns (осветление, изолация,
# покритие, съоръжение) end in -ие/-ция/-тие and stay out of this class.
_PROCESS_NOUN_RE = re.compile(r"(?:ване|яне|ане|ене)$", re.I)
# A parenthesized "A или B" names alternative REALISATIONS of one billed
# work - mounting method, finish option - never conjunctive scope:
# "монтаж (бетониране или анкериране)" is install work whose fixing
# method the site chooses. Only the explicit "или" marks an alternation;
# included-requirement parens ("(с демонтаж на ...)") are real scope.
_ALT_METHOD_PAREN_RE = re.compile(r"\([^()]*\bили\b[^()]*\)")


_OBJECT_RX = dict(_OBJECT_RES)
_NAME_WORD_RE = re.compile(r"[^\W\d_]{3,}")
_NAME_FUNCTION_WORDS = frozenset(["на", "за", "от", "по", "със", "при", "под", "над", "или", "до", "без", "към", "във"])


# Standard conductor cross-sections, mm2 - what the second number of "3x2.5" may be in a cable line.
_CABLE_SECTIONS = frozenset({
    '0.14', '0.22', '0.25', '0.34', '0.5', '0.75', '1', '1.5', '2.5', '4', '6', '10', '16', '25', '35',
    '50', '70', '95', '120', '150', '185', '240', '300', '400', '500', '630', '800', '1000',
})


@lru_cache(maxsize=131072)
def parse_work(text: str) -> WorkIdentity:
    from app.modules.cost_match.matcher import (
        _GENERIC_TERMS,
        _PROCESS_CONCEPTS,
        _strip_example_spans,
        canonical_tokens,
        extract_specs,
    )
    from app.modules.cost_match.work_catalog import (
        compiled_context_op_patterns,
        definitions,
        kinds_named,
    )

    text = strip_boilerplate(_strip_example_spans(text))
    norm = _normalized_parse_text(text)
    marker = _TAIL.search(norm)
    main = norm[:marker.start()] if marker else norm
    if _SEQ_CLAUSE_RE.search(main):
        stripped_after = _SEQ_CLAUSE_RE.sub(' ', main)
        if _ANY_OP_RE.search(stripped_after) or _ANY_OBJECT_RE.search(stripped_after):
            main = stripped_after
            norm = _SEQ_CLAUSE_RE.sub(' ', norm)
    for anc_pat in _ANCILLARY_DETAIL_RES:
        main = anc_pat.sub(' ', main)
    # Longest match at the earliest position wins, preferring the head clause
    # before a trailing 'под дъно' / 'от долен ръб' reference clause.
    loc_prep = _LOC_PREP_RE.search(main)
    head_end = loc_prep.start() if loc_prep and loc_prep.start() >= 6 else len(main)
    # A pattern whose optional prefix group eats leading whitespace claims
    # an earlier m.start() than the object word itself - the position
    # tiebreak must compare the first non-space char of each match or a
    # prefix-hungry pattern would always win position over a longer
    # competing match at the real word boundary.
    entities = [
        (0 if m.start() + len(m.group(0)) - len(m.group(0).lstrip()) < head_end else 1,
         m.start() + len(m.group(0)) - len(m.group(0).lstrip()),
         -(m.end() - m.start()), i, value, m.span())
        for i, (value, pattern) in enumerate(_OBJECT_RES)
        if (m := pattern.search(main))
    ]
    # A noun a place preposition governs says WHERE the work goes, not what it prices: in "монтаж под
    # мивка на сифон" the sink is the place and the siphon - the noun "на" introduces - is the object.
    # Only that shape yields - a placing verb, the place, then "на" + the object. A later word still
    # inside the place phrase ("под дъно басейн и компенсаторно") names nothing, "върху фундаментите на
    # трансформаторите" is a genitive of the place, and a place noun that is the line's only object
    # keeps its slot.
    if entities and _PLACED_WORK_RE.search(main[max(0, min(entities)[1] - 44):min(entities)[1]]):
        place_end = min(entities)[5][1]
        link = _OBJECT_LINK_RE.match(main[place_end:])
        if link:
            # the object is the first thing named after that "на" - however many adjectives lead it
            named = [e for e in entities if e[1] >= place_end + link.end()]
            if named:
                entities = named
    exclusions = list(_EXCLUDE.finditer(norm))
    positive = norm
    for match in reversed(exclusions):
        positive = positive[:match.start()] + ' ' + positive[match.end():]
    operations = {value for value, pattern in _OP_RES if pattern.search(positive)}
    # A process noun that leads the clause is the co-billed ACTION's own
    # name, not the priced object: in "Ремонт и боядиcване на пейки" the
    # benches are what the work acts on, so street_furniture - not the
    # paint gerund - owns the cell. The demotion fires only when the line
    # bills other work alongside (a lone "Боядисване на стена" IS painting
    # work and keeps its cell) and only while a non-process candidate
    # exists to take the object slot; with no thing-noun the gerund keeps
    # the family it always had.
    if len(operations) > 1:
        thing_entities = [
            e for e in entities
            if not _PROCESS_NOUN_RE.search(main[e[5][0]:e[5][1]].strip())
        ]
        if thing_entities:
            entities = thing_entities
    obj = min(entities)[4] if entities else None
    operations.update(
        op_id
        for op_id, objs, pat in compiled_context_op_patterns()
        if obj in objs and pat.search(positive)
    )
    # A surface noun inside a locative span is the substrate finish lands
    # ON ("измазване на стени" prices plaster), not the billed object -
    # unless a consuming op names it ("разрушаване на стени" IS wall
    # demolition). Demote substrate objects so the finish/material object
    # ("мазилка", "фаянс") wins the family instead.
    while obj in _SURFACE_LOCS and 'demolish' not in operations:
        obj_span = next((e[5] for e in entities if e[4] == obj), None)
        in_surface_span = obj_span is not None and any(
            value in _SURFACE_LOCS and s < obj_span[0] < e
            for value, pattern in _LOCATION_RES
            for s, e in (m.span() for m in pattern.finditer(main))
        )
        if not in_surface_span:
            break
        entities = [e for e in entities if e[4] != obj]
        obj = min(entities)[4] if entities else None
    # A stud-frame mention promotes finish/board heads to the partition
    # cell: the frame is the work class; "обшивка/гипсокартон/плоскост" is
    # its skin. Same stud wall must not scatter across cladding/drywall/
    # board families by which noun happened to lead the clause.
    if (obj in {'cladding', 'drywall', 'board'} or obj is None) and _STUD_FRAME_RE.search(positive):
        obj = 'partition'
    # A suspended-ceiling phrase owns the work class even when a board or
    # insulation noun leads the clause - "окачен таван от гипскартон" and
    # "направа на окачен таван" are the same suspended ceiling.
    if obj in {'cladding', 'drywall', 'board', 'insulation'} and _SUSPENDED_CEILING_RE.search(positive):
        obj = 'ceiling'
    # Floor-position tile work is flooring work: "гранитогрес по подове"
    # and "настилка от гранитогрес" are the same priced item; wall-
    # positioned tile ("по стени") keeps the tiling cell.
    if obj == 'tiling' and _FLOOR_TILE_RE.search(positive):
        obj = 'flooring'
    # A reducing coupling IS a reducer: "муфа редукция ф250/200" and
    # "Редукция ПВЦ Ф250/200" are the same fitting; the муфа noun merely
    # leads the clause.
    if obj == 'coupling' and _REDUCER_RE.search(positive):
        obj = 'reducer'
    if 'install' in operations and _REINSTALL_RE.search(norm):
        operations.remove('install')
        operations.add('reinstall')
    # Backfill and plain fill price the same earthworks rate: "обратен
    # насип" and "насипване с пясък" are one billed activity.
    if 'backfill' in operations:
        operations.discard('backfill')
        operations.add('fill')
    # When a line leads with backfilling/compacting an existing trench
    # ("Засипване на изкоп", "Обратно засипване на машинния изкоп"), "изкоп"
    # is the trench noun, not an excavation operation.
    if 'fill' in operations and 'excavate' in operations and _LEADING_BACKFILL_RE.match(main):
        operations.discard('excavate')
    # Support-noun "направа/изпълнение/оформяне" before a primary earthwork,
    # demolition, boring or drainage operation ("НАПРАВА НА ИЗКОП ЗА ШАХТА")
    # means performing that operation, not installing a product.
    if (
        'install' in operations
        and (operations & {'excavate', 'fill', 'demolish', 'bore', 'drain'})
        and obj not in {'formwork', 'scaffold'}
        and not _EXPLICIT_INSTALL_RE.search(positive)
    ):
        operations.discard('install')
    # A removal head ("демонтаж/разваляне ...") makes install evidence
    # descriptive, never billed: "термопанели, монтирани на метална рамка"
    # dismantles panels whose mounting state is described, not panels to
    # install. Strip participle surfaces and re-test for an install
    # REQUEST - none means the line prices labour-on-existing (EXIST),
    # not a replacement (BOTH). Repair heads (``подмяна``) are excluded:
    # a replacement genuinely spans remove+install.
    if (
        'install' in operations
        and operations & {'demolish', 'dismantle'}
        and not _EXPLICIT_INSTALL_RE.search(_STATE_PARTICIPLE_RE.sub(' ', positive))
    ):
        operations.discard('install')
    if 'compact' in operations and obj in {
        'damper', 'door', 'window', 'valve', 'pipe', 'duct', 'fan', 'pump', 'panel', 'fitting',
    }:
        operations.discard('compact')
    if obj == 'pipe' and 'install' in operations and 'weld' in operations and re.search(
        r'\bна\s+(?:челн\w*\s+|електромуф\w*\s+)?заварк\w*\b', norm
    ):
        operations.discard('weld')
    if obj == 'pavement' and 'install' in operations and re.search(r'\bбдс\b', norm):
        operations.discard('demolish')
        operations.discard('trace')
    # ``за ремонт`` is a PURPOSE clause ("полагане на бетон за ремонт на
    # конзоли" prices concrete casting, not repair): when another op already
    # proves the billed work, repair evidence that lives only inside ``за``
    # purpose phrases is dropped. A bare ``Ремонт на водостоци`` keeps it -
    # there repair IS the work.
    if 'repair' in operations and len(operations) > 1:
        stripped = _REPAIR_PURPOSE_RE.sub(' ', positive)
        if not any(p.search(stripped) for v, p in _OP_RES if v == 'repair'):
            operations.discard('repair')
    # A fill-class verb on a joint_seal object IS grouting: "запълване на
    # фуги" and "фугиране" price the same joint work - the generic fill
    # mint must not split them across op cells.
    if obj == 'joint_seal' and 'fill' in operations:
        operations.discard('fill')
        operations.add('grout')
    # An op evidenced ONLY inside a parenthesized "A или B" alternation is
    # scope detail - one of several acceptable realisations, not required
    # work: "(бетониране или анкериране)" leaves the line install-class.
    # Ops also proven outside the alternation (or added programmatically,
    # like ``grout``) keep their headline; included-requirement parens
    # carry no "или" and are untouched.
    alt_spans = [m.span() for m in _ALT_METHOD_PAREN_RE.finditer(positive)]
    alt_main_spans = [m.span() for m in _ALT_METHOD_PAREN_RE.finditer(main)]
    alt_bundled_ops: frozenset = frozenset()
    if alt_spans and operations:
        alt_only = {
            v for v, p in _OP_RES
            if v in operations
            and (hits := list(p.finditer(positive)))
            and all(any(s <= h.start() < e for s, e in alt_spans) for h in hits)
        }
        if alt_only:
            operations -= alt_only
            alt_bundled_ops = frozenset(alt_only)
    supply = bool(_SUPPLY_RE.search(norm))
    existing_obj_work = bool(_EXISTING_OBJ_WORK_RE.search(norm))
    no_supply = bool(_NO_SUPPLY_RE.search(norm)) or (
        existing_obj_work and not supply and not _NEW_OBJECT_RE.search(norm)
    )
    work = bool(operations)
    scope = 'labour' if no_supply else 'supply_install' if supply and work else 'material' if supply else None
    # A material phrase governed by по/върху is the substrate the work
    # lands on, not the line's supply - "боя по тухлена зидария" prices
    # paint over masonry, not bricks; "зиждане на тухлена зидария" does
    # supply bricks (на-governed object position survives).
    # Same alternation doctrine as the ops above: a material named ONLY
    # inside a "(A или B" choice is one acceptable option, not required
    # evidence - "(бетониране или анкериране)" cannot demand concrete.
    # A material also named outside the alternation keeps its claim.
    materials = {
        value
        for value, pattern in _MATERIAL_RES
        if any(
            not _SUBSTRATE_PREP_RE.search(main[:m.start()])
            and not any(s <= m.start() < e for s, e in alt_main_spans)
            for m in pattern.finditer(main)
        )
    }
    # Bill convention: "боядисване с латекс" prices material+labor - the
    # named consumable IS the supply claim, no доставка verb needed.
    # Without this a bare work line reads labour-only (EXIST) while the
    # same row written "доставка на боя и боядисване" reads BOTH and the
    # op-class gate vetoes the pair. Removal/haul classes exempt: the
    # material is the thing being taken away, not the thing bought
    # ("извозване на земни маси" buys no soil).
    if scope is None and work and materials and not no_supply and not (
        operations & _REMOVAL_OPS
    ):
        scope = 'supply_install'
    # Reinforcing carries its steel: Bulgarian bills price 'Армиране' per kg/t WITH the
    # bars, exactly like 'Доставка и монтаж на армировка'. Read as labour-only it was
    # vetoed out of its own voter cell by the op-class gate (BUGHUNT F3, 2026-11-23).
    # Labour-only phrasing ('само труд', 'без доставка') still wins via no_supply.
    if scope is None and 'reinforce' in operations and not no_supply and not existing_obj_work:
        scope = 'supply_install'
    # Bill convention, object form: an install-class op governing a billable
    # object carries the object's supply inside the rate ("Полагане СВТ
    # 4х185" prices the cable + the laying). Without this the line mints
    # EXIST while the same row written "Доставка и полагане" mints BOTH and
    # the op-class gate vetoes the pair. Removal phrasing ("изтегляне на
    # стари кабели") is held labour by existing_obj_work/no_supply above.
    if (
        scope is None
        and obj in _SUPPLY_IMPLIED_FAMILIES
        and not no_supply
        and operations.intersection(_INSTALL_SUPPLY_OPS)
    ):
        scope = 'supply_install'
    # "монтаж на НОВИ врати" states the supplied object outright - not an
    # invented supply, so scope promotes for any family. Existing-object
    # phrasing (същ./стар) keeps labour via no_supply above. Replacement
    # verbs (подмяна/замяна/смяна на X) buy the new object the same way.
    if scope is None and obj and work and (
        _NEW_OBJECT_RE.search(norm) or _REPLACE_OBJECT_RE.search(norm)
    ):
        scope = 'supply_install'
    # Delivered-package fold: "топлоизолационна система с XPS, вкл. лепило..."
    # declares the supplied composite even without the доставка verb - the
    # package head plus its priced materials IS the supply fact. A work verb
    # governing the package head keeps labour scope (install on owned stock).
    if (
        scope != 'supply_install'
        and not no_supply
        and _SYSTEM_HEAD_RE.search(main)
        and materials
        and not _INSTALLED_SYSTEM_RE.search(norm)
    ):
        scope = 'supply_install' if work else 'material'
    # Ops that live only inside the bundled ``вкл.`` tail are scope detail,
    # never headline work: "мазилка вкл. грундиране" is a plaster line that
    # bundles priming, not a priming ask. An op matched in the head text too
    # stays headline - only tail-only members are bundled.
    bundled_ops = frozenset(
        v for v, p in _OP_RES
        if marker and p.search(norm[marker.end():]) and not p.search(main)
    ) | alt_bundled_ops
    # Binder adjectives inside a prepared-mix phrase ("цименто-пясъчен
    # разтвор", "пясъчно-циментова замазка") describe the mix, not separate
    # material asks - the priced work is mortar-class whatever the binder.
    # Mint `mortar` for the mix noun and drop binder ids whose every
    # occurrence sits inside a mix phrase (a "циментова мазилка" keeps its
    # lime/cement because мазилка is the object, not a mix word).
    mix_spans = [m.span() for m in _MIX_PHRASE_RE.finditer(main)]
    if mix_spans or _MIX_WORD_RE.search(main):
        materials.add("mortar")
        for value, pattern in _MATERIAL_RES:
            if value in _BINDER_IDS and value in materials:
                hits = list(pattern.finditer(main))
                if hits and all(
                        any(s <= h.start() < e for s, e in mix_spans)
                        for h in hits):
                    materials.discard(value)
    if obj == 'formwork':
        # Formwork is wood/plywood/steel; architectural texture liners ("матрица от
        # полиуретанов еластомер ... текстура камък") are surface liners, never the
        # formwork material itself, and would otherwise veto all wall-formwork rows.
        materials -= {'polyurethane', 'stone', 'rubber', 'foam'}
    # Bonding-clause consumables: in "залепване с полиуретаново лепило" the
    # chemistry adjective describes the adhesive, not the priced material -
    # an EPDM-floor row need not re-declare its glue to be the same work.
    # Same class as binder words inside a prepared-mix phrase. When no
    # object exists, the лепило phrase IS the billed product ("епоксидно
    # лепило ... опесъчен" prices the adhesive) - its chemistry stays.
    bonding_spans = [m.span() for m in _BONDING_PHRASE_RE.finditer(main)]
    if bonding_spans and obj is not None:
        for value, pattern in _MATERIAL_RES:
            if value in materials:
                hits = list(pattern.finditer(main))
                if hits and all(
                        any(s <= h.start() < e for s, e in bonding_spans)
                        for h in hits):
                    materials.discard(value)
    if obj == 'profile' and _JOINT_ROPE_RE.search(main):
        obj = None
    if (obj is None or (obj == 'fitting' and re.search(r'\bс\s+фасонн\w*\s+част\w*', main))) and (materials & {'pe', 'pvc', 'pp'}) and _PIPE_BORE_RE.search(main) and not _JOINT_WORD_RE.search(main):
        obj = 'pipe'
    if obj == 'cable' and _PIPE_FORM_RE.search(main) and _CABLE_PURPOSE_RE.search(main):
        # "тръба гофрирана за кабел" — the conduit is the object; `за кабел`
        # names its purpose, not the thing bought/installed.
        obj = 'pipe'
    if (obj is None or obj in {'bottom', 'foundation', 'aggregate'}) and (materials & {'gravel', 'sand', 'stone'}) and (
        _SUBBASE_LAYER_RE.search(main)
        or (obj is None and (materials & {'gravel', 'stone'}) and not (operations and operations <= {'haul', 'load', 'clean'}))
    ):
        obj = 'subbase'
    # Strip trailing casing-placement detail before spec extraction so a
    # carrier pipe 'DN 90 ... в стом.обсадна тр.ф325' doesn't inherit 325.
    spec_source = _CASING_STRIP_RE.sub(" ", deabbreviate(text))
    specs = extract_specs(spec_source.replace('∅', 'ф').replace('Ø', 'ф').replace('ø', 'ф'))
    if obj in {'door', 'window'}:
        specs.pop('diameter', None)
    if specs.get('dim_pair') and specs.get('diameter'):
        leading = {p.split('x', 1)[0] for p in specs['dim_pair'] if 'x' in p}
        specs['diameter'] -= leading
        if not specs['diameter']:
            del specs['diameter']
    if obj == 'earthwork' and specs.get('dim_len') and (_WIDTH_RE.search(text) or _DEPTH_RE.search(text)):
        # Trench geometry ("с ширина 0,60 до 1,20м и дълбочина от 0 до 2м"): the WIDTH
        # band does not change the priced work (soil class + manual/mech method carry
        # it), but the DEPTH band does - bills price "дълбочина до 1,5м" and "до 2,8м" as
        # separate positions (operator decision 2026-11-23, BUGHUNT F7). Depth leaves the
        # range-aware dim_len (where any two "до N" ceilings overlap) for its own class
        # of plain band values, so bands match exactly: "до 2м" == "0-2м", 1,5 != 2,8.
        # Depth is said as "дълбочина до 2м" OR with the bill symbol "Н = или < 2 м" / "H<2м".
        depth = set()
        for m in list(_DEPTH_RE.finditer(text)) + list(_H_DEPTH_RE.finditer(text)):
            clause = re.split(r"\s+и\s+|,(?!\d)|[;(]|\bшир", text[m.start():], maxsplit=1)[0]
            depth |= {v.lstrip('<>=') for v in extract_specs(clause.replace('∅', 'ф')).get('dim_len', ())}
        if depth:
            specs.pop('dim_len', None)
            specs['trench_depth'] = depth
        # No depth found: keep dim_len exactly as before this rule existed - a width-only
        # line must not lose a depth stated in a form this parser does not read (battery
        # line #286, 2026-11-23).
    if obj == 'countertop':
        specs.pop('dim_pair', None)
        specs.pop('dim_len', None)
    canonical_values, _ = notation(text, obj)
    if obj == 'cable' and {'cores', 'section'} <= dict(canonical_values).keys():
        # The generic pair extractor can recognize only one of 3x1,5mm²
        # and 3х1,5мм2. Its cable interpretation is replaced, never dropped
        # for a different physical dimension in the same row.
        layout = {f'{n}x{s}' for n in dict(canonical_values)['cores']
                  for s in dict(canonical_values)['section']}
        if specs.get('dim_pair') == layout:
            specs.pop('dim_pair')
    if obj == 'masonry' and specs.get('dim_pair'):
        # "1/2 тухла" reads as both a brick-unit notation and a bare size
        # pair. The fraction is the same fact - keep only the canonical one.
        brick = dict(canonical_values).get('brick_units', frozenset())
        fractions = {format(Decimal(a) / Decimal(b), 'f').rstrip('0').rstrip('.')
                     for pair in specs['dim_pair']
                     if pair.count('x') == 1
                     for a, b in [pair.split('x')]
                     if Decimal(b) and Decimal(a) <= 4 and Decimal(b) <= 4}
        fractions = {f for f in fractions if f} - {''}
        if fractions and fractions <= set(brick):
            specs.pop('dim_pair')
    if obj in {'cable', 'overhead_line'} and specs.get('dim_pair') and not specs.get('section'):
        # "NYY 3x1.0", "СВТ 4х16": a bare pair in a cable line is cores x section. Read as a size pair
        # it conflicted with nothing, and cables of every section voted the line's price.
        sections = set()
        for pair in list(specs['dim_pair']):
            cores, _, section = pair.partition('x')
            if cores.isdigit() and 1 <= int(cores) <= 61 and section in _CABLE_SECTIONS:
                sections.add(section)
                specs['dim_pair'].discard(pair)
        if sections:
            specs['section'] = sections
            if not specs['dim_pair']:
                del specs['dim_pair']
    for name, values in canonical_values:
        if name != 'diameter':
            specs.setdefault(f'cable_{name}', set()).update(values)
    # Inch punctuation is semantic. Backticks and doubled apostrophes are
    # common Bulgarian workbook spellings of the inch mark. A single prime
    # is accepted only on fraction values ('1/2''', 'ф3/4'') - on a whole
    # number it means feet, not inches.
    inch_values, inch_members = inch_sizes(text)
    if inch_values:
        specs.setdefault('inch_connection', set()).update(inch_values)
    if inch_members:
        # Fraction members belong to the inch mark - they never denote a
        # second bore or a dimension pair: 'ф1/2''' is one bore, not Ø1
        # plus a 1x2 pair.
        for cls in ('diameter', 'cable_dn'):
            if specs.get(cls):
                specs[cls] -= inch_members
                if not specs[cls]:
                    del specs[cls]
        if specs.get('dim_pair'):
            specs['dim_pair'] = {
                p for p in specs['dim_pair']
                if not {_number(m) for m in str(p).split('x')} <= inch_members}
            if not specs['dim_pair']:
                del specs['dim_pair']
    if specs.get('inch_connection') and specs.get('diameter'):
        # ``Ф2"`` is a two-inch pipe, never a 2 mm bore: the inch reading
        # owns every number that carries the mark.
        specs['diameter'] -= specs['inch_connection']
        if not specs['diameter']:
            del specs['diameter']
    elif specs.get('inch_connection'):
        # The inch mark IS a nominal bore: ``тръба 2"`` == ``тръба ф50``.
        # Fold to ``diameter`` so bore gates compare inch and mm lines.
        mapped = {_INCH_TO_DN[v] for v in specs['inch_connection']
                  if v in _INCH_TO_DN}
        if mapped:
            specs.setdefault('diameter', set()).update(mapped)
    for cls, pattern in _EXTRA_SPEC_RES:
        for match in pattern.finditer(text):
            specs.setdefault(cls, set()).add(_number(match.group(1)))
    for match in _FLOW_M3H_RE.finditer(text):
        lo, hi = match.group(1), match.group(2)
        if lo is not None:
            specs.setdefault('flow_m3h', set()).update(
                (f">={_number(lo)}", f"<={_number(hi)}"))
        else:
            bound = _WATT_BOUND_RE.search(text[max(0, match.start() - 16):match.start()])
            word = bound.group(1) if bound else None
            if word in ('до', 'под'):
                specs.setdefault('flow_m3h', set()).add(f"<={_number(hi)}")
            elif word == 'над':
                specs.setdefault('flow_m3h', set()).add(f">={_number(hi)}")
            else:
                specs.setdefault('flow_m3h', set()).add(_number(hi))
    # Wattage mirrors matcher._SPEC_RES exactly: a ``10-29W`` range mints
    # its two envelope bounds, ``до 40W``/``над`` mint one, a bare ``40W``
    # a point - same canonical strings, so stored signatures and live
    # compares read the same vocabulary.
    for match in _WATT_RE.finditer(text):
        lo, hi = match.group(1), match.group(2)
        if lo is not None:
            specs.setdefault('wattage', set()).update(
                (f">={_number(lo)}", f"<={_number(hi)}"))
        else:
            bound = _WATT_BOUND_RE.search(text[max(0, match.start() - 16):match.start()])
            word = bound.group(1) if bound else None
            if word in ('до', 'под'):
                specs.setdefault('wattage', set()).add(f"<={_number(hi)}")
            elif word == 'над':
                specs.setdefault('wattage', set()).add(f">={_number(hi)}")
            else:
                specs.setdefault('wattage', set()).add(_number(hi))
    # Bare-bore convention: "клапан PVC 90" == "клапан ф90" - on DN-billed
    # families a leftover numeral in the DN/OD band is the nominal bore, and
    # a "/"-joined second numeral is the far bore of a dual-bore fitting
    # ("ф250/200" == "ф250 х ф200"). Runs after every spec class so claimed
    # numerals (PN, bolt sizes, dim_pair members) never double-mint.
    if obj in _DN_BORE_OBJECTS:
        claimed = {p for vals in specs.values() for v in vals
                   for p in v.replace('/', 'x').split('x')}
        # PE80 / PE100 is the polyethylene GRADE, not a bore: 80 and 100 are no PE outside
        # diameters (PE ODs run ...75, 90, 110...), yet both sit in the DN band, so "ПЕВП 100
        # ... ∅90" minted {100, 90} and matched "... ∅225" through the shared 100
        # (BUGHUNT F7 side-find, 2026-11-23). "ПЕВП 110" (a real OD) is untouched.
        claimed |= {m.group(1) for m in _PE_GRADE_RE.finditer(spec_source)}
        bare_dn = {n for n in (_number(v) for v in _free_numerals(spec_source, obj))
                   if n in _DN_BARE_NUMERALS} - claimed
        if bare_dn:
            specs.setdefault('diameter', set()).update(bare_dn)
    # Dual-bore convention on bore fittings: a dim_pair inside the DN/OD band
    # is inlet/outlet diameters ("тройник 90/75", "Ø200/160"), not flat dims -
    # fold members into diameter so "ф200-160" and "Ø200/160" sign identically.
    # Square-section objects (diffuser/damper/silencer) exempt: their pairs
    # are face dims, not bores.
    if obj in _DN_BORE_OBJECTS - {'diffuser', 'damper', 'silencer'}:
        for pair in specs.get('dim_pair', ()):
            members = pair.replace('/', 'x').split('x')
            if len(members) == 2 and all(m in _DN_BARE_NUMERALS for m in members):
                specs.setdefault('diameter', set()).update(members)
    tail = set()
    if marker:
        tail_text = norm[marker.end():]
        if not _is_boilerplate_clause(identity_text(tail_text)):
            tail = set(canonical_tokens(tail_text)) - _PROCESS_CONCEPTS - _GENERIC_TERMS
    excluded = set().union(*(set(canonical_tokens(m.group(1))) - _PROCESS_CONCEPTS - _GENERIC_TERMS
                             for m in exclusions))
    # A 'под дъно / под основа / от долен ръб' clause is a placement
    # preposition, not a worked surface - mask it before locations scan so
    # 'дъно' inside it cannot mint 'floor' (same contract as loc_prep).
    loc_main = _LOC_PREP_RE.sub(' ', main) if _LOC_PREP_RE.search(main) else main
    locations = {value for value, pattern in _LOCATION_RES
                 if pattern.search(loc_main)}
    object_locations = {value for value, pattern in _OBJECT_LOCATION_RES
                        if pattern.search(loc_main)}
    kinds = kinds_named(obj or '', main)
    # The words that NAME the object: everything the family's own patterns match in the head clause
    # ("настилка от тактилни плочи" names настилка AND тактилни плочи), material and function words
    # left out. Where the dictionary knows no kind, these words are the only proof of which thing it is.
    name: frozenset[str] = frozenset()
    name_rx = _OBJECT_RX.get(obj or '')
    if name_rx is not None:
        hits = [(m.start() + len(m.group(0)) - len(m.group(0).lstrip()), m.group(0)) for m in name_rx.finditer(main)]
        # the FIRST family word is the line's head: when it stands behind another thing ("подложка за
        # кабел ... за един кабел") the line is named by what its object is for, whatever follows
        direct = ([text for start, text in hits if not _for_another_thing(main, start)]
                  if hits and not _for_another_thing(main, hits[0][0]) else [])
        named = " ".join(direct or [text for _start, text in hits])
        for _value, pattern in _MATERIAL_RES:
            named = pattern.sub(" ", named)
        # where the object sits ("покривен", "подов") is its own signature field with its own gate stage
        for _value, pattern in _OBJECT_LOCATION_RES:
            named = pattern.sub(" ", named)
        name = frozenset(w for w in _NAME_WORD_RE.findall(named) if w not in _NAME_FUNCTION_WORDS)
        if hits and not direct:
            # every family word of the line stands in a purpose phrase behind ANOTHER thing ("стойка
            # за стълб", "уплътнител за шахта"): the line names what its object is FOR. The marker
            # keeps such a line among its like and away from the thing itself.
            name |= {PURPOSE_MARK}
            # ... and the thing itself is named by its own words, kept apart by THING_MARK: a seal
            # for a manhole is not a ring for a manhole
            name |= {THING_MARK + w for w in _thing_words(main, hits[0][0])}
    if obj and not kinds and not name and definitions()[obj].default_kind:
        # the family took the row with no naming word at all ("HDPE Ø40" is a pipe by its material
        # and bore): it is the family's plain thing
        kinds = frozenset({definitions()[obj].default_kind})
    return WorkIdentity(obj, frozenset(operations), scope, frozenset(materials),
                        tuple(sorted((k, frozenset(v)) for k, v in specs.items())), frozenset(tail),
                        frozenset(excluded), frozenset(locations), bundled_ops,
                        frozenset(object_locations), kinds, name)


def _free_numerals(text: str, obj: str | None) -> frozenset[str]:
    """Bare numbers left after spec-notation consumes its spans. They carry
    spec content nothing else sees ("32 зонов" vs "8 зонов") so two
    unlabelled rows may only pass as twins when the sets agree."""
    from app.modules.cost_match.matcher import _strip_example_spans
    _, remainder = notation(_strip_example_spans(text or ''), obj)
    return frozenset(re.sub(r'^0+(?=\d)', '', n.replace(',', '.'))
                     for n in re.findall(r'\d+(?:[.,]\d+)?', remainder))


# Place prepositions directly before an object noun: "под мивка", "в шахта", "над окачен таван".
_PLACE_PREP_RE = re.compile(r"\b(?:под|над|върху|зад|пред|около|между|в(?:ъв)?)\s+(?:[^\W\d_]+\s+)?$", re.I)
# ... then, within the same clause (no punctuation), the "на" that introduces the object.
# (a size may stand between the place and that "на": "изтегляне в тръба ø100mm на кабел")
_OBJECT_LINK_RE = re.compile(r"\s*(?:[^\s,;()]+\s+){0,5}?на\s+", re.I)
# A family word inside a purpose phrase says what the thing is FOR, it does not name the thing:
# "ЕРВ за управление", "стойки за пътни знаци", "лепило за плочки".
_PURPOSE_BEFORE_RE = re.compile(
    r"\b(?:за|към|в|във|над|под|върху|зад|пред|около|между)\s+(?:[^\W\d_]+(?:-[^\W\d_]+)*\s+){0,3}$", re.I)
PURPOSE_MARK = "за"
# words before the preposition that name no other THING: the work itself, the generic "материал", a
# tested property, a count
_HEAD_NOISE_WORDS = frozenset([
    "доставка", "доставяне", "доставки", "материал", "материали", "материала", "материалите", "смес",
    "смеси", "изпитание", "изпитания", "изпитване", "проба", "проби", "водоплътност", "якост",
    "плътност", "херметичност", "проходимост", "бр", "броя", "вкл",
])
_HEAD_TOKEN_RE = re.compile(r"§|[^\W\d_]{2,}")


def _for_another_thing(main: str, start: int) -> bool:
    """True when the family word at ``start`` sits in a purpose or place phrase ("за ...", "в ...",
    "над ...") behind ANOTHER thing: the word right before the preposition decides. "стойка за
    стълб", "уплътнител за шахта", "табелки за врати", "брояч в контролна кутия", "козирка над врата"
    name a bracket, a seal, a label, a counter, a canopy. An operation or a material there names no
    other thing - in "полагане на пясък за подложка", "скален материал за тротоари", "монтаж в шахта
    на кран" the family word IS the object."""
    lo = max(0, start - 64)
    m = _PURPOSE_BEFORE_RE.search(main[lo:start])
    if not m:
        return False
    tail = main[:lo + m.start()][-56:]
    for _value, pattern in _OP_RES:
        tail = pattern.sub(" § ", tail)
    for _value, pattern in _MATERIAL_RES:
        tail = pattern.sub(" § ", tail)
    words = [w for w in _HEAD_TOKEN_RE.findall(tail) if w not in _NAME_FUNCTION_WORDS]
    return bool(words) and words[-1] != "§" and words[-1] not in _HEAD_NOISE_WORDS
_THING_TOKEN_RE = re.compile(r"§|¤|[^\W\d_]+(?:-[^\W\d_]+)*|\d+|[^\w\s]")
_THING_STOP_WORDS = _NAME_FUNCTION_WORDS | frozenset(["върху", "между", "около", "пред", "зад", "след", "чрез"])
# nouns that state a property of what stands before them, never a thing: "трошен камък фракция 0/40",
# "скален материал с подбрана зърнометрия"
_THING_PROPERTY_WORDS = _HEAD_NOISE_WORDS | frozenset([
    "фракция", "фракции", "зърнометрия", "дебелина", "размер", "размери", "клас", "тип", "вид", "марка",
    "диаметър", "дължина", "височина", "ширина", "цвят", "комплект", "компл",
])
_THING_TRANSPARENT = frozenset('/()"\'«»„“”')
_THING_MAX_WORDS = 5
# Marks a naming word as the name of the THING a purpose-marked line is about ("§уплътнител" in
# "уплътнител за шахта"), apart from the words that name the object it is for ("шахта").
THING_MARK = "§"


def _thing_words(main: str, start: int) -> frozenset[str]:
    """The words that name the OTHER thing when the family word at ``start`` is what that thing is FOR:
    "уплътнител" in "доставка и монтаж на уплътнител за шахта", "пръстен" in "бетонен пръстен за шахта",
    "единична рамка" in "единична рамка за шахта" - every plain word between the line's leading
    operations and the purpose preposition. Empty when that stretch names no thing: its head noun phrase
    ends in a material or in a property word ("трошен камък ... за основа", "скален материал с
    несортирана зърнометрия за тротоари" - a material laid FOR the object is the object's own layer),
    it holds more than five words, or nothing stands there.

    Measured before it was written this way (2026-12-04, two bill sets): "the last word before the
    preposition" ("25 СМ под", "ХРОМ за", "ЗЪРНОМЕТРИЯ ЗА") refused 108 votes, nearly all of them the
    same work; "the first noun phrase only" still refused "/съществуваща/ поцинкована стойка" and
    "Консуматив - Стойка" against "стойка"."""
    lo = max(0, start - 64)
    m = _PURPOSE_BEFORE_RE.search(main[lo:start])
    if not m:
        return frozenset()
    seg = main[:lo + m.start()]
    for _value, pattern in _OP_RES:
        seg = pattern.sub(" § ", seg)
    for _value, pattern in _MATERIAL_RES:
        seg = pattern.sub(" ¤ ", seg)
    toks = [t for t in _THING_TOKEN_RE.findall(seg) if t not in _THING_TRANSPARENT]

    def is_word(t: str) -> bool:
        return t[0].isalpha() and len(t) > 1 and t not in _THING_STOP_WORDS

    i = 0
    # the lead: operations, "доставка", "и", "на", numbering and punctuation
    while i < len(toks) and toks[i] != "¤" and (not is_word(toks[i]) or toks[i] in _HEAD_NOISE_WORDS):
        i += 1
    head_end = i
    while head_end < len(toks) and (toks[head_end] == "¤" or is_word(toks[head_end])):
        head_end += 1
    if head_end == i or toks[head_end - 1] == "¤" or toks[head_end - 1] in _THING_PROPERTY_WORDS:
        return frozenset()
    words: set[str] = set()
    for t in toks[i:]:
        if t == "¤" or not is_word(t) or t in _THING_PROPERTY_WORDS:
            continue
        words.update(_NAME_WORD_RE.findall(t) if "-" in t else [t])
    words -= _THING_PROPERTY_WORDS
    if not words or len(words) > _THING_MAX_WORDS:
        return frozenset()
    return frozenset(words)


_PLACED_WORK_RE = re.compile(
    r"\b(?:монтаж\w*|полаган\w*|изтеглян\w*|вкопаван\w*|поставян\w*|вграждан\w*)\s+"
    r"(?:под|над|върху|зад|пред|около|между|в(?:ъв)?)\s+(?:[^\W\d_]+\s+)?$", re.I)
_TARGET_PREP_RE = re.compile(
    r"\b(?:за|под|над|по|при|към|около|върху|пред|зад|между|след|до|от|с|със|в|във)\s+(?:[^\W\d_]+\s+){0,2}$",
    re.I,
)


@lru_cache(maxsize=131072)
def _all_objects(text: str | None) -> frozenset[str]:
    if not text:
        return frozenset()
    norm = _normalized_parse_text(text)
    marker = _TAIL.search(norm)
    main = norm[:marker.start()] if marker else norm
    objs: set[str] = set()
    for val, pat in _OBJECT_RES:
        for m in pat.finditer(main):
            prefix = main[max(0, m.start() - 40):m.start()]
            if not _TARGET_PREP_RE.search(prefix):
                objs.add(val)
    return frozenset(objs)


@lru_cache(maxsize=262144)
def compare_work(query: str, candidate: str) -> tuple[list[str], list[str]]:
    """Return contradictions and missing evidence separately; neither is identity."""
    q, c = parse_work(query), parse_work(candidate)
    conflicts: list[str] = []
    missing: list[str] = []
    if q.object and c.object and q.object != c.object:
        q_all_objs = _all_objects(query)
        c_all_objs = _all_objects(candidate)
        if c.object in q_all_objs or q.object in c_all_objs:
            missing.append('work_object_unknown')
        else:
            conflicts.append(f'work_object_conflict:{q.object}:{c.object}')
    elif q.object and q.kinds and c.kinds and q.kinds.isdisjoint(c.kinds):
        # One family, different things: a plug is not a flange, a floodlight not a street luminaire.
        conflicts.append(f"work_object_conflict:{q.object}.{'+'.join(sorted(q.kinds))}"
                         f":{c.object}.{'+'.join(sorted(c.kinds))}")
    elif not q.object or not c.object:
        if q.object or c.object or _free_numerals(query, q.object) != _free_numerals(candidate, c.object):
            # One side names an object the other cannot confirm, or both are
            # unlabelled and disagree on bare numerals - unverifiable.
            missing.append('work_object_unknown')
        else:
            # Neither side classifies and no numeral disagrees: the object
            # layer has no evidence of difference; vocabulary decides.
            missing.append('work_object_unlabeled')
    if q.operations != c.operations:
        # Op disjointness is judged on the FAMILIES the fingerprint and the
        # retrieval boundary use: 'разваляне' (dismantle) and 'отстраняване'
        # (demolish) are one unmake family, so the careful-verb split is
        # judgment for the scorer, never a contradiction that hides a
        # same-work rival's conflicting price.
        q_ops = op_families(q.operations)
        c_ops = op_families(c.operations)
        if q_ops == c_ops:
            pass
        elif q_ops and c_ops:
            if not (q_ops <= c_ops or c_ops <= q_ops):
                conflicts.append('work_operation_bundle_conflict')
            else:
                extra = (q_ops | c_ops) - (q_ops & c_ops)
                richer = query if q_ops > c_ops else candidate
                bundled = ANCILLARY_OPS | op_families(_tail_operations(richer))
                if extra <= bundled or (extra == {'unmake'}
                                             and q.object in {'formwork', 'scaffold'}):
                    # Site work bundled around the object, work the richer
                    # side only declares inside its включително tail, and the
                    # striking half of a scaffold/formwork cycle are missing
                    # evidence the pool can arbitrate - not contradictions.
                    missing.append('work_operation_unknown')
                else:
                    conflicts.append('work_operation_bundle_conflict')
        else:
            if (('unmake' in q_ops) != ('unmake' in c_ops)
                    and q.object not in {'formwork', 'scaffold'}):
                conflicts.append('work_operation_bundle_conflict')
            else:
                missing.append('work_operation_unknown')
    if q.scope and c.scope and q.scope != c.scope:
        conflicts.append(f'work_scope_conflict:{q.scope}:{c.scope}')
    elif q.scope != c.scope:
        missing.append('work_scope_unknown')
    # Compound materials cover their constituents: вароциментова мазилка
    # (lime_cement) is not a conflict for a варова (lime) line - it names a
    # binder that contains it. The gap still reports as missing evidence so
    # the reviewer sees the refinement.
    q_earth = bool(_EARTH_SOIL_RE.search(query))
    q_rock = bool(_ROCK_SOIL_RE.search(query))
    c_earth = bool(_EARTH_SOIL_RE.search(candidate))
    c_rock = bool(_ROCK_SOIL_RE.search(candidate))
    if (q_earth != q_rock) and (c_earth != c_rock) and (q_rock != c_rock):
        conflicts.append('work_material_conflict')
    q_sg = bool(_LEAF_SINGLE_RE.search(query))
    q_db = bool(_LEAF_DOUBLE_RE.search(query))
    c_sg = bool(_LEAF_SINGLE_RE.search(candidate))
    c_db = bool(_LEAF_DOUBLE_RE.search(candidate))
    if (q_sg != q_db) and (c_sg != c_db) and (q_db != c_db):
        conflicts.append('work_spec_conflict:leaf_count')
    q_sand_b = bool(_SAND_BASE_RE.search(query))
    q_conc_b = bool(_CONC_BASE_RE.search(query))
    c_sand_b = bool(_SAND_BASE_RE.search(candidate))
    c_conc_b = bool(_CONC_BASE_RE.search(candidate))
    if (q_sand_b != q_conc_b) and (c_sand_b != c_conc_b) and (q_conc_b != c_conc_b):
        conflicts.append('work_material_conflict')
    if q.materials and c.materials and q.materials.isdisjoint(material_covers(c.materials)):
        conflicts.append('work_material_conflict')
    elif q.materials != c.materials:
        missing.append('work_material_incomplete')
    q_surf, c_surf = q.locations & _SURFACE_LOCS, c.locations & _SURFACE_LOCS
    q_exp, c_exp = q.locations & _EXPOSURE_LOCS, c.locations & _EXPOSURE_LOCS
    if (q_surf and c_surf and q_surf.isdisjoint(c_surf)) or (q_exp and c_exp and q_exp.isdisjoint(c_exp)):
        conflicts.append('work_location_conflict')
    elif q.locations != c.locations:
        missing.append('work_location_incomplete')
    # Family notations file the same fact under ``cable_<name>`` while the
    # generic extractor uses bare names - compare canonical classes so a
    # ``Ф32`` filed twice is not graded as two missing facts.
    from app.modules.cost_match.matcher import (
        _spec_values_cover, _spec_values_overlap, canonical_spec_classes)
    q_specs, c_specs = canonical_spec_classes(q.specs), canonical_spec_classes(c.specs)
    # Elevation levels ("кота +3,60") locate the work, they do not price
    # it - a column formwork rate is the same at any level.
    q_specs.pop('level', None)
    c_specs.pop('level', None)
    # Nominal inch-to-DN equivalence on valves/fittings ("СК 2" PN10" == "СК 50 PN10").
    if 'inch_connection' in q_specs and 'inch_connection' not in c_specs:
        mapped_dn = {_INCH_TO_DN[v] for v in q_specs['inch_connection'] if v in _INCH_TO_DN}
        c_nums = c_specs.get('diameter', frozenset()) | _free_numerals(candidate, c.object)
        if mapped_dn and mapped_dn & c_nums:
            q_specs.pop('inch_connection', None)
            c_specs.pop('diameter', None)
    elif 'inch_connection' in c_specs and 'inch_connection' not in q_specs:
        mapped_dn = {_INCH_TO_DN[v] for v in c_specs['inch_connection'] if v in _INCH_TO_DN}
        q_nums = q_specs.get('diameter', frozenset()) | _free_numerals(query, q.object)
        if mapped_dn and mapped_dn & q_nums:
            c_specs.pop('inch_connection', None)
            q_specs.pop('diameter', None)
    # Bounds are specs too: ``до 30см`` declares a coverage ceiling, so a
    # 12см wall fits what a 40см wall cannot. Covered points are satisfied
    # evidence, not missing - only an uncovered gap reports incomplete.
    for cls in q_specs.keys() | c_specs.keys():
        q_values, c_values = q_specs.get(cls, frozenset()), c_specs.get(cls, frozenset())
        if q_values and c_values and not _spec_values_overlap(q_values, c_values):
            conflicts.append(f'work_spec_conflict:{cls}')
        elif (q_values != c_values
              and not (q_values and _spec_values_cover(c_values, q_values))):
            missing.append(f'work_spec_incomplete:{cls}')
    if q.tail != c.tail:
        missing.append('work_inclusions_incomplete')
    if q.excluded != c.excluded:
        missing.append('work_exclusions_incomplete')
    if q.excluded & c.tail or c.excluded & q.tail:
        conflicts.append('work_exclusions_conflict')
    return conflicts, missing


def is_bulgarian(text: str) -> bool:
    return bool(_BG.search(text))
