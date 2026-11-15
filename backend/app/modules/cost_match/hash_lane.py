"""Root-Hash Set-Identity Matcher (sandbox implementation in C:\\lab\\oneidiottwoidiots).

Core principle:
- Words fold to static roots; slang, abbreviations, and alternate phrasings
  resolve to their canonical book parent root via ``root_dictionary_bg.json``
  BEFORE hashing.
- Specs (25см / 250мм / 0,25м, Ф110, PN10, SN8, C25/30, 450MPa) are typed and
  unit-folded FIRST, and spec tokens are stripped from word roots so '25см' and
  '250мм' share the exact same word-root set and the exact same typed spec fact.
- Matching is bidirectional set agreement (L == R, L ⊆ R, R ⊆ L with head-root
  guard, or high set overlap >= 0.80) with explicit proof receipts (shared
  parent roots + shared specs).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

from app.modules.cost_match.bulgarian import deabbreviate, identity_text
from app.modules.cost_match.matcher import (
    _GENERIC_TERMS,
    _PROCESS_CONCEPTS,
    _STOPWORDS,
    _stem,
    canonical_spec_classes,
    extract_specs,
    normalize_text,
)

_DICT_PATH = Path(__file__).with_name("root_dictionary_bg.json")
_DICT_MTIME_NS: int = 0
_DICT_CHECKED_AT: float = 0.0


def _ensure_fresh_dictionary() -> None:
    """Auto-invalidate dictionary & signature caches if root_dictionary_bg.json changed on disk."""
    global _DICT_MTIME_NS, _DICT_CHECKED_AT
    now = time.monotonic()
    if _DICT_MTIME_NS and (now - _DICT_CHECKED_AT) < 1.0:
        return
    _DICT_CHECKED_AT = now
    try:
        mt = _DICT_PATH.stat().st_mtime_ns if _DICT_PATH.exists() else 0
    except OSError:
        mt = 0
    if _DICT_MTIME_NS and mt != _DICT_MTIME_NS:
        _load_dictionary.cache_clear()
        word_roots.cache_clear()
        head_word_roots.cache_clear()
        spec_set.cache_clear()
    _DICT_MTIME_NS = mt


@lru_cache(maxsize=1)
def _load_dictionary() -> tuple[
    dict[str, str],
    dict[str, tuple[str, ...]],
    tuple[tuple[re.Pattern[str], str], ...],
]:
    """Return (single_token_parent_map, multi_parent_map, phrase_replacement_rules)."""
    if not _DICT_PATH.exists():
        return {}, {}, ()
    data = json.loads(_DICT_PATH.read_text(encoding="utf-8"))
    parent_map: dict[str, str] = {}
    multi_map: dict[str, tuple[str, ...]] = {}
    phrase_rules: list[tuple[re.Pattern[str], str]] = []
    for entry in data.get("entries", []):
        root = str(entry.get("root") or "").strip().lower()
        if not root:
            continue
        root_key = _stem(root) if " " not in root and len(root) >= 4 else root.replace(" ", "_")
        parent_map[root] = root_key
        parent_map[root_key] = root_key
        if " " in root:
            phrase_rules.append((re.compile(r"\b" + re.escape(root) + r"\b", re.I), root_key))
        for child in entry.get("children", []):
            c = str(child or "").strip().lower()
            if not c:
                continue
            if " " in c or "-" in c:
                phrase_rules.append((re.compile(r"\b" + re.escape(c) + r"\b", re.I), root_key))
            else:
                parent_map[c] = root_key
                if len(c) >= 4:
                    parent_map[_stem(c)] = root_key
    for mp_entry in data.get("multi_parents", []):
        resolved_parents: list[str] = []
        for p in mp_entry.get("parents", []):
            if not p:
                continue
            p_low = str(p).strip().lower()
            p_st = _stem(p_low) if " " not in p_low and len(p_low) >= 4 else p_low
            p_canon = parent_map.get(p_low, parent_map.get(p_st, p_st))
            resolved_parents.append(p_canon)
        parents_tuple = tuple(resolved_parents)
        if len(parents_tuple) < 2:
            continue
        for w in mp_entry.get("words", []):
            w_clean = str(w or "").strip().lower()
            if not w_clean:
                continue
            multi_map[w_clean] = parents_tuple
            if " " not in w_clean and len(w_clean) >= 4:
                multi_map[_stem(w_clean)] = parents_tuple
            # Also remove multi-parent words from single-parent map so multi_map wins
            parent_map.pop(w_clean, None)
            if " " not in w_clean and len(w_clean) >= 4:
                parent_map.pop(_stem(w_clean), None)
    phrase_rules.sort(key=lambda pair: -len(pair[0].pattern))
    return parent_map, multi_map, tuple(phrase_rules)


_WORD_RE = re.compile(r"\w+", re.U)
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]+")

# Chapter Families above Parent Roots (operator mailbox canon):
# Under 'Водопровод' (VIK), there can be no 'вентилатор' - 'винтил'/'вентил' is 'кран',
# 'батерия' is 'смесителна_батерия', and 'муфа' is pipe coupling.
# Under 'ОВК' (HVAC), 'вентилатор'/'вентилация' is fan/ductwork.
# Under 'Електро' (ELEKTRO), 'батерия' is 'акумулатор_батерия' and 'муфа' is 'кабелна_муфа'.
CHAPTER_FAMILY_RULES: tuple[tuple[str, re.Pattern[str], dict[str, str], frozenset[str]], ...] = (
    (
        "VIK",
        re.compile(r"\b(?:водопровод\w*|канализац\w*|в\s*и\s*к\b|вик\b| водоснабд\w*|санитар\w*|отводн\w*)", re.I),
        {
            "вентил": "кран",
            "винтил": "кран",
            "вентилатор": "кран",
            "батер": "смесителна_батерия",
            "батери": "смесителна_батерия",
            "муф": "муфа",
            "муфа": "муфа",
        },
        frozenset({"вентилатор", "акумулатор_батерия", "кабелна_муфа"}),
    ),
    (
        "HVAC",
        re.compile(r"\b(?:овк\b|отоплен\w*|вентилац\w*|климатизац\w*|климатич\w*|въздуховод\w*)", re.I),
        {
            "вентил": "вентилац",
            "вентилатор": "вентилатор",
        },
        frozenset({"смесителна_батерия", "кабелна_муфа"}),
    ),
    (
        "ELEKTRO",
        re.compile(r"\b(?:електро\w*|ел\.?\s*инстал\w*|осветлен\w*|слаботок\w*|мълниезащит\w*|заземлен\w*|кабел\w*)", re.I),
        {
            "батер": "акумулатор_батерия",
            "батери": "акумулатор_батерия",
            "муф": "кабелна_муфа",
            "муфа": "кабелна_муфа",
        },
        frozenset({"смесителна_батерия"}),
    ),
)


def resolve_chapter_family(chapter_title: str | None) -> str | None:
    if not chapter_title:
        return None
    cl = _ZERO_WIDTH_RE.sub("", chapter_title)
    for fam_id, pat, _, _ in CHAPTER_FAMILY_RULES:
        if pat.search(cl):
            return fam_id
    return None
# Spec/dimension fragments produced when normalize_text glues units to numbers
# ('1.0m' -> '1', '0m'; '25cm'; '250mm'; 'ф110'; 'pn10'; 'sn8'; '3x2.5mm2')
_SPEC_TOKEN_STRIP_RE = re.compile(
    r"^(?:"
    r"\d+(?:[.,]\d+)?"
    r"|\d+(?:mm\d*|cm\d*|dm|m\d?|km|мм\d*|см\d*|дм|м\d?|км|kg|g|t|кг|г|т|kw|kva|mw|квт?|ква|мвт|"
    r"w|вт|v|в|a|а|ma|ма|pa|па|mpa|мпа|l|л|hz|гц|db|дб|kn|кн|бр|s|h|с|ч|ден|д|год)"
    r"|(?:[фfø]|dn|дн|pn|пн|sn|сн|sdr|сдр|ip|ип)\d+[a-zа-я0-9]*"
    r"|\d+[xх×/]\d+[a-zа-я0-9]*"
    r"|[cсвb]\d+(?:/\d+)?"
    r")$",
    re.I,
)
# Pre-strip decimal/range dimensions BEFORE _WORD_RE splits on '.' or '-'
_PRE_SPEC_SPAN_RE = re.compile(
    r"(?<!\w)(?:[фФ∅Øø]|dn|дн|pn|пн|sn|сн|sdr|сдр)?\s*\d+(?:[.,/-]\d+)*\s*"
    r"(?:mm\d*|cm\d*|dm|m\d?|km|мм\d*|см\d*|дм|м\d?|км|kg|кг|т|t|kw|квт|w|вт|v|a|mpa|мпа|kn|кн|л|l|°|\"|″|''|``)(?!\w)",
    re.I,
)
_SUBORDINATE_SPLIT_RE = re.compile(
    r"(?<!на\s)(?<!еднофазна\s)(?<!трифазна\s)\b(?:"
    r"комплект\s+с"
    r"|вкл\.(?!\s*(?:нн|срн|\d))"
    r"|вкл\b(?!\s*(?:нн|срн|до\s+\d|от\s+\d|за\s+захранване|за\s+междустълбие|\d+\s*[xх×]))"
    r"|включително|в\s+т\.?\s*ч\.?|за\s+|под\s+|над\s+|около\s+|при\s+|към\s+)\b",
    re.I,
)
_EXTRA_NOISE = frozenset(
    {
        "доставк", "достав", "доставян", "монтаж", "монтир", "монтиран",
        "полаган", "полага", "полаг", "направ", "изпълнен", "изпълн",
        "изработк", "изработван", "изграждан", "изгражд", "поставян", "постав",
        "изливан", "изливане", "изли",
        "работ", "дейност", "операц", "вкл", "включителн", "всичк", "свързан",
        "съпътстващ", "разход", "необходим", "присъщ", "съгласн", "проект",
        "техническ", "спецификац", "краин", "цен", "бдс", "дин", "iso",
        "средн", "общ", "нов", "нова", "нови", "пълен", "пълн", "комплект",
        "окомплектов", "материал", "избор", "тип", "модел", "размер",
        "дебелин", "деб", "ширин", "шир", "височин", "вис", "дължин", "дълж",
        "дълбочин", "дълб", "диамет", "диам", "сечен", "бр", "м", "м2", "м3",
        "мм", "см", "км", "кг", "тон", "л", "чч", "мсм", "кв", "куб",
    }
)


# Brand & Latin botanical tokens:
# Operator canon:
# 1) Never penalize or block the rest of a candidate's root-set score when a brand
#    is absent on one side (so 'brand' tokens are excluded from word_roots).
# 2) If a brand IS identified in the KCC line, HOLD TO IT (prefer candidates that
#    carry the same brand token first, since brand matches are rare and specific).
_BRAND_TOKENS: frozenset[str] = frozenset(
    {
        "poroterm", "porotherm", "поротерм", "ytong", "итонг", "aquapanel", "аквапанел",
        "knauf", "кнауф", "ceresit", "церезит", "baumit", "баумит", "weber", "вебер",
        "sika", "сика", "mapei", "мапей", "мапеи", "schock", "isokorb", "hormann", "хьорман",
        "dorma", "дорма", "schneider", "шнайдер", "legrand", "легранд", "abb", "geberit",
        "геберит", "aco", "ако", "adeplast", "acord", "altima", "mitsubishi", "daikin",
        "дайкин", "bosch", "бош", "grundfos", "грундфос", "wilo", "вило", "vidima", "видима",
        "tarkett", "таркет", "rockwool", "роквул", "fibran", "фибран", "austrotherm",
        "аустротерм", "onduline", "ондулин", "bramac", "брамак", "tondach", "тондах",
        "velux", "велукс", "rehau", "рехау", "viega", "виега", "grohe", "грое", "hansgrohe",
        "ideal", "standard", "rigips", "ригипс", "isover", "изовер", "ursu", "урса",
        "vidiwoll", "vidiwall", "видивол",
        "ceresit", "caparol", "капарол", "soudal", "соудал", "hilti", "хилти", "fischer",
        "фишер", "makita", "hikvision", "dahua", "schrack", "шрак", "osram", "philips",
        # Cyrillic equipment-series codes behave like vendor marks: they
        # qualify the object, never demand residual explanation.
        "сжп",
    }
)


_NON_BRAND_LATIN: frozenset[str] = frozenset(
    {
        "pvc", "pe", "hdpe", "pehd", "ppr", "pp", "xps", "eps", "epdm", "sbs", "app",
        "utp", "ftp", "sftp", "nyy", "nhxh", "cyky", "odf", "led", "smd", "rgb",
        "ral", "ip", "dn", "pn", "sn", "sdr", "vrla", "ups", "psu", "cctv", "mdf",
        "hdf", "osb", "usb", "hdmi", "rj", "cat", "din", "iso", "bds", "en",
        # Product-category tech designations, not vendor brands: they are
        # the PRODUCT TYPE qualifier (a BMS module is not a PV module).
        # Minted as "brand" they vanish from residual evidence entirely -
        # brand-hold keeps one-sided brands neutral, so the gate can never
        # see that the query asked for a different system class.
        "bms", "scada", "plc", "hvac", "vrv", "vrf", "knx", "dali", "poe",
        "ptz", "ats", "avr", "gsm", "gprs", "gps", "gcl", "lan", "wan",
        "wlan", "sms", "ddc", "mbus", "rfid", "nfc", "iot", "rtu", "fcu",
        "ahu", "evse", "vfd", "hmi", "modbus", "bacnet", "zigbee", "lora",
        "lorawan", "pv",
    }
)
_PURE_LATIN_WORD_RE = re.compile(r"^[a-z]{3,}$")


def _is_brand_token(tok: str, has_cyrillic_context: bool = True) -> bool:
    if tok in _BRAND_TOKENS:
        return True
    if has_cyrillic_context and _PURE_LATIN_WORD_RE.match(tok) and tok not in _NON_BRAND_LATIN:
        return True
    return False


@lru_cache(maxsize=131072)
def extract_brands(text: str) -> frozenset[str]:
    """Extract canonical brand tokens present in ``text``."""
    raw_clean = _ZERO_WIDTH_RE.sub("", text or "")
    has_cyr = bool(re.search(r"[А-Яа-я]", raw_clean))
    norm = normalize_text(raw_clean)
    found: set[str] = set()
    for tok in _WORD_RE.findall(norm):
        if _is_brand_token(tok, has_cyr):
            # Canonicalize Cyrillic/Latin brand spellings to one token
            if tok in ("поротерм", "porotherm"):
                found.add("poroterm")
            elif tok == "итонг":
                found.add("ytong")
            elif tok == "аквапанел":
                found.add("aquapanel")
            elif tok == "кнауф":
                found.add("knauf")
            elif tok == "церезит":
                found.add("ceresit")
            elif tok == "баумит":
                found.add("baumit")
            elif tok == "вебер":
                found.add("weber")
            elif tok == "сика":
                found.add("sika")
            elif tok in ("мапей", "мапеи"):
                found.add("mapei")
            elif tok == "хьорман":
                found.add("hormann")
            elif tok == "дорма":
                found.add("dorma")
            elif tok == "геберит":
                found.add("geberit")
            elif tok == "фибран":
                found.add("fibran")
            elif tok == "роквул":
                found.add("rockwool")
            else:
                found.add(tok)
    return frozenset(found)


def H(root: str) -> str:
    return hashlib.sha256(root.encode("utf-8")).hexdigest()[:12]


def classify_action(text: str) -> str:
    cl = normalize_text(deabbreviate(text or ""))
    if re.search(
        r"\b(?:демонтаж|демонтир|развал|разруш|кърт|разбив|премахв|изсич|изкорен|фрезов|изважд)",
        cl,
    ) or (
        re.search(r"\b(?:почиств|разчиств|изчиств)", cl)
        and re.search(r"\b(?:храст|растителн|дърв|гора|терен|сервитут|канал)", cl)
    ):
        return "DEMOLISH"
    if re.search(r"\b(?:теглен|изтеглян|протегл|опъван)\b", cl) and not re.search(r"\bдостав", cl):
        return "PULL_WIRE"
    if re.search(r"\b(?:трасир|изпитв|тестван|проб|наладк|прозвън|геодезич)", cl) and not re.search(
        r"\b(?:достав|монтаж|полаган|направ|изгражд)", cl
    ):
        return "TEST_TRACE"
    if re.search(r"^\s*(?:извозван|транспортир|превоз|натоварв)", cl):
        return "HAUL"
    if re.search(r"^\s*(?:почистван|измиван|промив|дезинфекц|метен)", cl):
        return "CLEAN"
    return "BUILD"


def _resolve_tokens_to_roots(
    raw_segment: str, full_norm_context: str, chapter_family: str | None = None
) -> dict[str, str]:
    _ensure_fresh_dictionary()
    parent_map, multi_map, phrase_rules = _load_dictionary()
    seg = _PRE_SPEC_SPAN_RE.sub(" ", _ZERO_WIDTH_RE.sub("", raw_segment))
    seg = re.sub(r"(?<=[А-Яа-я])B|B(?=[А-Яа-я])", "Б", seg)
    seg = re.sub(r"(?<=[А-Яа-я])b|b(?=[А-Яа-я])", "б", seg)
    seg = re.sub(r"\bбинт(\w*)\b", r"винт\1", seg, flags=re.I)
    seg = re.sub(r"\b(варо|гото)б(а|и|о)\b", r"\1в\2", seg, flags=re.I)
    seg = normalize_text(seg)
    for pat, repl in phrase_rules:
        seg = pat.sub(f" {repl} ", seg)
    fam_overrides: dict[str, str] = {}
    fam_forbidden: frozenset[str] = frozenset()
    if chapter_family:
        for fid, _, ov, forb in CHAPTER_FAMILY_RULES:
            if fid == chapter_family:
                fam_overrides = ov
                fam_forbidden = forb
                break
    out: dict[str, str] = {}
    for tok in _WORD_RE.findall(seg):
        if (
            tok.isdecimal()
            or len(tok) < 2
            or tok in _STOPWORDS
            or tok in _GENERIC_TERMS
            or tok in _PROCESS_CONCEPTS
            or tok in _EXTRA_NOISE
            or _is_brand_token(tok, True)
            or _SPEC_TOKEN_STRIP_RE.match(tok)
        ):
            continue
        st = tok if len(tok) < 4 or "_" in tok else _stem(tok)
        if st in _EXTRA_NOISE or st in _STOPWORDS:
            continue
        # Check Multi-Parent words first (e.g. 'стоманобетон' -> ('бетон', 'армиров'), 'сметоизвозване' -> ('отпадък', 'извоз'))
        mp = multi_map.get(tok) or multi_map.get(st)
        if mp:
            for p_root in mp:
                if p_root not in fam_forbidden:
                    out[H(p_root)] = p_root
            continue
        if tok in fam_overrides:
            root = fam_overrides[tok]
        elif st in fam_overrides:
            root = fam_overrides[st]
        else:
            root = parent_map.get(tok, parent_map.get(st, st))
        if root in fam_overrides:
            root = fam_overrides[root]
        if root in ("батер", "батери"):
            if chapter_family == "ELEKTRO" or re.search(r"\b(?:vrla|ah|psu|ups|акумулатор|24v|12v|48v)\b", full_norm_context):
                root = "акумулатор_батерия"
            else:
                root = "смесителна_батерия"
        elif root in ("муф", "муфа"):
            if chapter_family == "ELEKTRO" or re.search(r"\b(?:кабел|свт|оптич|кв|kv)\b", full_norm_context):
                root = "кабелна_муфа"
        if root in fam_forbidden:
            continue
        out[H(root)] = root
    return out


@lru_cache(maxsize=131072)
def word_roots(text: str, chapter: str | None = None) -> dict[str, str]:
    """hash -> canonical parent root for all content words in ``text``."""
    raw_clean = _ZERO_WIDTH_RE.sub("", text or "")
    cleaned = identity_text(deabbreviate(raw_clean))
    fam = resolve_chapter_family(chapter) or resolve_chapter_family(raw_clean)
    return _resolve_tokens_to_roots(cleaned, cleaned, fam)


@lru_cache(maxsize=131072)
def head_word_roots(text: str, chapter: str | None = None) -> dict[str, str]:
    """hash -> canonical parent root for the main work head (before subordinate clauses)."""
    raw_clean = _ZERO_WIDTH_RE.sub("", text or "")
    cleaned = identity_text(deabbreviate(raw_clean))
    fam = resolve_chapter_family(chapter) or resolve_chapter_family(raw_clean)
    m = _SUBORDINATE_SPLIT_RE.search(cleaned)
    head_seg = cleaned[: m.start()].strip() if m and m.start() >= 4 else cleaned
    res = _resolve_tokens_to_roots(head_seg, cleaned, fam)
    return res or _resolve_tokens_to_roots(cleaned, cleaned, fam)


@lru_cache(maxsize=131072)
def spec_set(text: str) -> frozenset[str]:
    """Typed spec facts as 'class:value' (25см == 250мм == 0.25м -> dim_len:0.25)."""
    t = (text or "").replace("∅", "ф").replace("Ø", "ф").replace("ø", "ф")
    return frozenset(
        f"{cls}:{v}"
        for cls, vals in canonical_spec_classes(extract_specs(t)).items()
        for v in vals
        if cls not in ("position_vertical", "level")
    )


def hash_lane_signature(text: str, parents: Sequence[str] | None = None) -> dict[str, Any]:
    """Build the persistent Root-Hash Set-Identity signature stored on corpus items at ingest time."""
    chapter = " ".join(str(p) for p in (parents or ()) if p) or None
    roots_map = word_roots(text, chapter)
    head_map = head_word_roots(text, chapter)
    specs = spec_set(text)
    brands = extract_brands(text)
    act = classify_action(text)
    fam = resolve_chapter_family(chapter) or resolve_chapter_family(text)
    return {
        "roots": sorted(set(roots_map.values())),
        "root_hashes": sorted(roots_map.keys()),
        "head_roots": sorted(set(head_map.values())),
        "head_hashes": sorted(head_map.keys()),
        "specs": sorted(specs),
        "brands": sorted(brands),
        "action": act,
        "chapter_family": fam,
    }


def _spec_val_within_30pct(v1: str, v2: str) -> bool:
    if v1 == v2:
        return True
    try:
        f1, f2 = float(v1), float(v2)
        if f1 > 0 and f2 > 0:
            return abs(f1 - f2) <= 0.30 * max(f1, f2)
    except (TypeError, ValueError):
        pass
    return False


def specs_conflict(q_specs: frozenset[str], r_specs: frozenset[str]) -> bool:
    if not q_specs or not r_specs:
        return False
    q_by_cls: dict[str, set[str]] = {}
    r_by_cls: dict[str, set[str]] = {}
    for s in q_specs:
        k, v = s.split(":", 1)
        q_by_cls.setdefault(k, set()).add(v)
    for s in r_specs:
        k, v = s.split(":", 1)
        r_by_cls.setdefault(k, set()).add(v)
    for cls in set(q_by_cls) & set(r_by_cls):
        if not any(
            _spec_val_within_30pct(qv, rv)
            for qv in q_by_cls[cls]
            for rv in r_by_cls[cls]
        ):
            return True
    return False


