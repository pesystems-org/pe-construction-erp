# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""kcc_universal — format-agnostic Bulgarian КСС (BOQ bill) workbook parser.

Measured census (8,543 files across three harvest roots, zero read-fatal
formats): every КСС family is the same five semantic columns — number,
description, unit, quantity, unit-price, amount — varying in position,
header-row depth (1-3 rows: title/units/column-number), section style, and
whether a material-split block rides alongside. Layout is decoration;
semantics is invariant. This parser finds the invariants:

  classify each sheet -> locate the header block -> map semantic columns
  -> walk data rows with section context -> validate qty*price ~= amount.

Detectors used (each general, no per-file literals):
  * column-number row   - a row of sequential small ints (1.0, 2.0, ...) or
                          formula keys like ``7=4x6`` — the classic КСС
                          signature; always sits directly under the header.
  * unit-label row      - header's second line carrying measure names
                          (m/m2/евро) — not data.
  * section rows        - text-only rows (no unit, no numbers) that name a
                          work section; numbering restarts beneath them, so
                          ``pos`` is never the identity — row order is.
  * tail rows           - ОБЩО/всичко/ДДС/печалба/сбор terminator rows.
  * analysis sheets     - ``АНАЛИЗ`` + ТРУД/МАТЕРИАЛИ/МЕХАНИЗАЦИЯ sections
                          -> parsed into norm-precedent shaped records, not
                          catalog items.

Corpus law: this parser NEVER writes to the database. It returns
``ParsedFile``/``ParsedItem`` structures; the caller decides what is
admitted (catalogs receive everything, corpus receives promoted items via
the sanctioned write lanes only).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Iterator

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

_HEADER_TOKENS: dict[str, tuple[str, ...]] = {
    "no": ("№", "п/н", "поз", "no", "nr", "n ", "поз.", "п.н."),
    "desc": (
        "наименование", "вид работ", "видове работи", "вид на работ",
        "вид строително", "вид строителств", "наименование на работ",
        "вид на строителните",
        "описание", "вид дейност", "работа",
        "дейности", "предмет", "наимен", "description", "description of works",
        "смр", "с.м.р.",
    ),
    "unit": (
        "мярка", "единица", "ед.мярка", "ед. мярка", "м-ка", "ед.изм",
        "ед. изм", "ед", "ед. м.", "ед.м", "unit", "measure", "мерна единица",
    ),
    "qty": (
        "количество", "кол-во", "к-во", "к-ство", "к-ст.", "кол.", "кол",
        "колич", "колич.",
        "qty", "quantity", "по псд", "псд", "обем", "кол-ие",
    ),
    "price": (
        "ед.цена", "ед. цена", "единична цена", "един. цена", "цена за",
        "цена/ед", "цена на единица", "ед.цена на", "unit price", "price",
        "ед.цена(без ддс)",
    ),
    "amount": (
        "стойност", "обща стойност", "обща цена", "сума", "крайна цена",
        "общо",
        "стойност без ддс", "стойност с ддс", "amount", "total", "value",
        "стойност в евро", "стойност (евро)", "стойност евро",
    ),
    "mat": ("материал", "материали", "част материал"),
    # norm-code column (СЕК/шифър) — evidence linking the row to a norm
    # analysis; captured, never used as a price source.
    "code": ("шифър", "шиф", "шифра", "н.шифър", "шифър/код", "тарифен номер",
             "тарифен", "код на норм", "тдц", "тнц"),
}

# Roles are tried most-specific first: "ед. цена"/"единична цена" must
# claim a cell before the bare "ед" inside it can name it a unit column
# (measured: col 'Ед. Цена' was claimed as unit, price came out None).
# Short tokens (<=3 chars) match only by equality/prefix — never substring.
_ROLE_ORDER = ("amount", "price", "qty", "unit", "desc", "code", "no")


def _token_hit(cell: str, tok: str) -> bool:
    if len(tok) <= 3:
        return cell == tok or cell.startswith(tok + " ") or cell.startswith(tok + ".")
    return cell == tok or cell.startswith(tok) or tok in cell


# Latin->Cyrillic homoglyph fold: scanned or re-typed tenders mix scripts
# inside one word ("Eдинична цена" with a Latin E, "Oбща" with Latin O)
# and a byte-exact token can then never match the header it names. Both
# the cell text and the tokens fold through the same map, so matching is
# script-agnostic and genuine Latin tokens ("unit price") still work.
_HOMOGLYPH = str.maketrans({
    "a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х",
    "y": "у", "k": "к", "m": "м", "t": "т", "h": "н", "b": "в",
})


def _fold_script(s: str) -> str:
    return s.translate(_HOMOGLYPH)


_HEADER_TOKENS_F: dict[str, tuple[str, ...]] = {
    role: tuple(_fold_script(tok) for tok in toks)
    for role, toks in _HEADER_TOKENS.items()
}


_UNIT_CANON: dict[str, str] = {
    "м2": "м²", "кв.м": "м²", "кв м": "м²", "кв.м.": "м²", "кв.метра": "м²",
    "m2": "м²", "квм": "м²", "м.кв.": "м²", "м.кв": "м²", "кв": "м²",
    "м3": "м³", "куб.м": "м³", "куб м": "м³", "куб.м.": "м³", "m3": "м³",
    "куб.метра": "м³", "куб": "м³", "kbm": "м³",
    "м.": "м", "л.м.": "м", "л.м": "м", "м.д": "мд", "м.д.": "мд",
    "м'": "м", "м`": "м", "m'": "м", "m`": "м", "m.": "м",
    "бр.": "бр", "брои": "бр", "брой": "бр", "бр,": "бр",
    "ч.ч.": "чч", "ч.ч": "чч", "ч. ч.": "чч", "ч. ч": "чч", "чел.ч": "чч",
    "м.см": "мсм", "м.см.": "мсм", "маш.см": "мсм", "маш.см.": "мсм",
    "т.": "т", "тон": "т", "кг.": "кг", "л.": "л",
    "компл.": "компл", "к-т.": "к-т", "хл.": "хл",
    "м.л.": "мл", "м.л": "мл", "бр/м": "бр/м",
    "в %": "%", "в%": "%", "час": "ч", "ч.": "ч",
    "m²": "м²", "кв. м": "м²", "кв м": "м²", "м. кв.": "м²",
    "m³": "м³", "куб. м": "м³",
    "m": "м", "м": "м", "лин.м.": "м", "лин.м": "м",
    "kg": "кг", "t": "т", "тона": "т", "тон.": "т",
    "мз": "м³", "мл.": "мл", "комплект": "компл", "к-кт": "компл",
    "к-кт.": "компл", "компл,": "компл",
    # canonical self-maps: case/period variants fold to canon
    "бp": "бр", "бp.": "бр", "чч": "чч", "мсм": "мсм", "мсм.": "мсм",
    "бр": "бр", "м²": "м²", "м³": "м³", "мл": "мл", "кг": "кг",
    "л": "л", "компл": "компл", "к-т": "к-т", "мд": "мд", "км": "км",
    "т": "т", "ч": "ч", "%": "%", "м.куб.": "м³", "м.куб": "м³",
    "лм": "м", "л.м,": "м", "100 м.": "100м", "100 м": "100м",
}

# A unit cell that is only digits/separators ("18", "205.00x0.10x1",
# "20-30") is a mislabeled numeric column — never a unit of measure.
_JUNK_UNIT_RE = re.compile(r"^[0-9][0-9.,+\-x×/]*$")


def _is_junk_unit(raw: str) -> bool:
    return bool(_JUNK_UNIT_RE.match(raw.strip()))

_CURRENCY_TOKENS = (
    ("eur", "евро", "eur", "euro", "€"),
    ("bgn", "лв", "лева", "bgn", "лв.", "lv"),
)

_TAIL_RE = re.compile(
    r"(общо|всичко|крайна|обшо|ддс|печалба|сбор|интер|главен\s+сбор|"
    r"total|итог|разходи\s+за|непредвидени|прочее|обществен\s+поръч)",
    re.I,
)
_TITLE_RE = re.compile(
    r"(обект|възложител|участник|договор|проект|приложение|образец|"
    r"количествено|количествена|количествен|сметна|смета|оферта|"
    r"инвеститор|изпълнител|обектна)",
    re.I,
)
_COLNO_CELL = re.compile(r"^\d{1,2}(?:[.,]0+)?$")
_FORMULA_KEY = re.compile(r"^\d+\s*=\s*\d+\s*[xх*+\-/]\s*\d+")
_SECTION_NUM = re.compile(r"^(?:[ivx]{1,6}|[A-ZА-Я]|\d{1,2})\s*[\.\):-]?\s*$", re.I)
_POS_NO = re.compile(r"^\s*\d{1,4}(?:[.,]\d+)?\s*$")

_ANALYSIS_MARK = re.compile(r"анализ", re.I)
_ANALYSIS_SECTION = re.compile(r"труд|механизац|материал|машин", re.I)
_RESOURCE_HEADER = re.compile(r"код|наименовани|м-?ка|кол|коеф|цена|стойност", re.I)

_MAX_HEADER_SCAN = 60
_MAX_SHEETS = 24
_SAMPLE_ROWS = 60


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------

@dataclass
class ParsedItem:
    """One extracted bill row. ``price``/``amount`` stay None when the offer
    is a blank template — the row still carries desc+unit+qty value."""
    row: int
    pos: str
    desc: str
    unit: str | None
    qty: Decimal | None
    price: Decimal | None
    amount: Decimal | None
    code: str | None = None      # СЕК/шифър norm-code ref when the bill carries one
    mat_price: Decimal | None = None
    mat_amount: Decimal | None = None
    section: str | None = None
    checked: bool = False  # qty*price ~= amount validated


@dataclass
class ParsedResource:
    """One row of an АНАЛИЗ sheet (labor/material/machine breakdown)."""
    row: int
    section: str  # труд | материали | механизация
    code: str | None
    desc: str
    unit: str | None
    qty: Decimal | None
    coef: Decimal | None
    price: Decimal | None
    amount: Decimal | None


@dataclass
class AnalysisBlock:
    """One analyzed unit-price item (a СЕК block inside an АНАЛИЗ sheet):
    the item under dissection plus its resource rows and result totals."""
    code: str | None = None
    desc: str = ""
    unit: str | None = None
    result_unit_price: Decimal | None = None  # "Обща цена" closing figure
    resources: list[ParsedResource] = field(default_factory=list)
    totals: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class ParsedAnalysis:
    sheet: str
    title: str
    resources: list[ParsedResource] = field(default_factory=list)
    totals: dict[str, Decimal] = field(default_factory=dict)
    blocks: list[AnalysisBlock] = field(default_factory=list)


@dataclass
class ParsedSheet:
    name: str
    kind: str  # bill | analysis | resource | tail | empty | unknown
    header_row: int | None = None
    columns: dict[str, int] = field(default_factory=dict)
    items: list[ParsedItem] = field(default_factory=list)
    analysis: ParsedAnalysis | None = None


@dataclass
class ParsedFile:
    path: str
    tender_id: str | None
    currency: str | None
    sheets: list[ParsedSheet] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def items(self) -> list[ParsedItem]:
        out: list[ParsedItem] = []
        for s in self.sheets:
            out.extend(s.items)
        return out


# ---------------------------------------------------------------------------
# Grid helpers
# ---------------------------------------------------------------------------

def _norm_cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip()


def _to_dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        try:
            d = Decimal(str(v))
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    s = str(v).strip()
    if not s:
        return None
    s = s.replace("\xa0", "").replace(" ", "")
    # 1 234,56 / 1.234,56 / 1234,56 / 1234.56 shapes
    if s.count(",") == 1 and ("." not in s or s.rindex(",") > s.rindex(".")):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _canon_unit(raw: str) -> str:
    if _is_junk_unit(raw):
        return ""
    t = raw.strip().lower()
    t = t.rstrip(".")
    return _UNIT_CANON.get(t, _UNIT_CANON.get(t + ".", raw.strip()))


def _row_cells(row: Iterable[Any]) -> list[str]:
    return [_norm_cell(v) for v in row]


# ---------------------------------------------------------------------------
# Sheet classification
# ---------------------------------------------------------------------------

def _score_header_row(cells: list[str]) -> tuple[int, dict[int, str]]:
    """Score a row as a header; return (score, {col: role})."""
    roles: dict[int, str] = {}
    for idx, raw in enumerate(cells):
        t = _fold_script(raw.strip().lower())
        if not t or len(t) > 60:
            continue
        for role in _ROLE_ORDER:
            for tok in _HEADER_TOKENS_F[role]:
                if _token_hit(t, tok):
                    roles.setdefault(idx, role)
                    break
            if idx in roles:
                break
    distinct = len(set(roles.values()))
    return distinct, roles


def _is_colno_row(cells: list[str]) -> bool:
    """Row of sequential column numbers (1,2,3..) or formula keys (7=4x6)."""
    vals = [c for c in cells if c]
    if len(vals) < 4:
        return False
    nums = 0
    seq_ok = True
    expect = 1
    for c in vals:
        if _FORMULA_KEY.match(c):
            nums += 1
            continue
        if _COLNO_CELL.match(c):
            try:
                n = int(Decimal(c.replace(",", ".")))
            except InvalidOperation:
                return False
            if n < expect or n > 40:
                seq_ok = False
            expect = n + 1
            nums += 1
        else:
            return False
    return nums >= 4 and (seq_ok or len(vals) <= nums)


def _is_unitlabel_row(cells: list[str]) -> bool:
    vals = [c.strip().lower() for c in cells if c.strip()]
    if not vals:
        return False
    known = sum(
        1 for v in vals
        if v.rstrip(".") in _UNIT_CANON or v in ("евро", "лв", "лв.", "eur", "€", "-", "m", "m2", "m3")
    )
    return known >= max(2, len(vals) - 1)


def _classify_sheet(grid: list[list[str]], name: str) -> str:
    sample = grid[:_SAMPLE_ROWS]
    flat = [c for r in sample[:14] for c in r if c]
    if not flat:
        return "empty"
    # The sheet NAME is itself a mark ("Приложение -Анализи") — measured:
    # annexes whose first "Анализ N" block header sits past the old 14-row
    # window fell through to bill scoring and imported resource rows as
    # positions. The cell-content mark now scans the whole sample window.
    name_mark = bool(name and _ANALYSIS_MARK.search(name))
    joined = " ".join(c for r in sample for c in r if c).lower()
    if name_mark or _ANALYSIS_MARK.search(joined):
        # analysis wins over bill-shape headers: a СЕК|Наименование|Ед.мярка|
        # Разходни норми|Ед.цена|Сума row satisfies bill roles by coincidence
        # (measured: 354 "bill" sheets were actually inline АНАЛИЗ blocks).
        res_hits = sum(
            1 for r in sample
            for c in r
            if c and _RESOURCE_HEADER.fullmatch(c.lower())
        )
        norm_hdr = any(
            "разходн" in c.lower() or "норм" in c.lower()
            for r in sample[:12] for c in r if c
        )
        block_markers = sum(
            1 for r in sample
            if any(_ANALYSIS_MARK.match(c.strip().lower() or " ") for c in r[:3] if c)
            # a real АНАЛИЗ block header is a sparse row ("Анализ 1.01 …" —
            # a marker plus the line it dissects); an in-item 'Анализ' cell
            # in a ШИФЪР bill rides with qty/price/amount numbers on the
            # same row and must not hijack the sheet kind.
            and sum(1 for c in r if _to_dec(c) is not None) < 2
        )
        if (
            res_hits >= 3
            or norm_hdr
            or block_markers >= 1
            or (name_mark and res_hits >= 1)
        ):
            return "analysis"
    # A bill needs a mappable column set, not just keyword density: helper
    # sheets (помощни таблици / takeoffs) carry unit+qty but no price/amount
    # and no real description column — they are engineering sheets, not bills.
    best_roles: set[str] = set()
    for r in sample[:_MAX_HEADER_SCAN]:
        _, roles = _score_header_row(r)
        rs = set(roles.values())
        if len(rs) > len(best_roles):
            best_roles = rs
        if len(best_roles) >= 5:
            break
    if (
        "desc" in best_roles
        and (
            (("unit" in best_roles or "qty" in best_roles)
             and ("price" in best_roles or "amount" in best_roles))
            # An unpriced bill is still a bill: tender КСС files for the
            # bidder to price carry pos/desc/unit/qty and no money columns.
            # Requiring all three of unit+qty keeps takeoff/helper sheets
            # (which lack a real desc column) out.
            or ("unit" in best_roles and "qty" in best_roles)
        )
    ):
        return "bill"
    if sum(1 for r in sample[:10] for c in r if c and _RESOURCE_HEADER.fullmatch(c.lower())) >= 4:
        return "resource"
    n_nonempty = sum(1 for r in sample if any(r))
    if n_nonempty <= 10 and _TAIL_RE.search(joined):
        return "tail"
    return "unknown"


# ---------------------------------------------------------------------------
# Header location + column mapping
# ---------------------------------------------------------------------------

@dataclass
class _Header:
    row: int            # first header row (semantic labels)
    end: int            # last header row (inclusive)
    cols: dict[int, str]
    mat_cols: set[int]  # columns inside a "материали" group header


def _locate_header(grid: list[list[str]]) -> _Header | None:
    best_row = -1
    best_score = 0
    best_roles: dict[int, str] = {}
    for i, row in enumerate(grid[:_MAX_HEADER_SCAN]):
        score, roles = _score_header_row(row)
        rs = set(roles.values())
        if "desc" in rs and (
            ("unit" in rs or "qty" in rs)
            and ("price" in rs or "amount" in rs)
            or ("unit" in rs and "qty" in rs)
        ) and score > best_score:
            best_row, best_score, best_roles = i, score, roles
    if best_row < 0:
        return None

    cols = dict(best_roles)
    end = best_row
    mat_cols: set[int] = set()

    # Two-level headers: a group label (e.g. "Част Материали") one row up or
    # spanning, with sub-headers ("Единична цена", "Обща стойност") below it.
    for look in (best_row + 1, best_row + 2, best_row + 3):
        if look >= len(grid):
            break
        row = grid[look]
        if _is_colno_row(row) or _is_unitlabel_row(row):
            end = look
            continue
        score, roles = _score_header_row(row)
        # sub-header row: adds price/amount columns the first row missed
        new = {i: r for i, r in roles.items() if i not in cols}
        if score >= 1 and new:
            cols.update(new)
            end = look
            continue
        break

    # material group: find a "материал" label above the block; columns
    # beneath/right of it carrying price/amount roles get mat_* roles.
    for probe in grid[max(0, best_row - 2): best_row + 3]:
        for idx, raw in enumerate(probe):
            if raw and any(t in _fold_script(raw.lower()) for t in _HEADER_TOKENS_F["mat"]):
                mat_cols.add(idx)
    if mat_cols:
        mat_lo = min(mat_cols)
        for i in sorted(cols):
            if i > mat_lo and cols[i] in ("price", "amount"):
                cols[i] = "mat_" + cols[i]

    return _Header(row=best_row, end=end, cols=cols, mat_cols=mat_cols)


def _resolve_amount_vs_price(header: _Header, grid: list[list[str]]) -> None:
    """If a sheet labeled the price col 'цена' (ambiguous), disambiguate by
    fit: the column whose value * qty ~= another column is the unit price."""
    cols = header.cols
    price_cols = [i for i, r in cols.items() if r == "price"]
    amount_cols = [i for i, r in cols.items() if r == "amount"]
    if not price_cols or amount_cols:
        return
    qty_cols = [i for i, r in cols.items() if r == "qty"]
    if not qty_cols or len(price_cols) < 2:
        return
    qc = qty_cols[0]
    fits: dict[int, int] = {i: 0 for i in price_cols}
    for row in grid[header.end + 1: header.end + 30]:
        q = _to_dec(row[qc]) if qc < len(row) else None
        if q is None or q == 0:
            continue
        vals = {i: _to_dec(row[i]) for i in price_cols if i < len(row)}
        for i in price_cols:
            for j in price_cols:
                if i == j:
                    continue
                a, b = vals.get(i), vals.get(j)
                if a is None or b is None or a == 0:
                    continue
                if abs(b / a - q) / q < Decimal("0.02"):
                    fits[i] = fits.get(i, 0) + 1
    best = max(fits, key=fits.get, default=-1)
    if best >= 0 and fits[best] >= 2:
        cols[best] = "price"
        for i in price_cols:
            if i != best:
                cols[i] = "amount"


# ---------------------------------------------------------------------------
# Data-row walking
# ---------------------------------------------------------------------------

def _is_section_row(cells: list[str], desc_i: int) -> bool:
    non_desc = [c for i, c in enumerate(cells) if i != desc_i and c]
    if any(_to_dec(c) is not None for c in non_desc[1:]):
        return False
    d = cells[desc_i] if desc_i < len(cells) else ""
    if len(d) < 3:
        return False
    return len(non_desc) <= 1 or all(
        not c or _SECTION_NUM.match(c) for c in non_desc
    )


def _is_tail_row(cells: list[str]) -> bool:
    text = " ".join(c for c in cells if c).lower()
    return bool(_TAIL_RE.search(text))


# Overhead/subtotal labels of анализ sheets — bare bookkeeping lines
# ("Обща механизация", "Труд", "Печалба", "Доп.р.механизация", "няма"),
# never bill positions. Anchored full-string match: the same words used
# compositionally ("Транспорт на маси до депо") are real KCC lines and
# must survive. Python re folds Cyrillic case natively.
_OVERHEAD_LABEL_RE = re.compile(
    r"^[\s\d.,%:;\-_/()«»\"']*"
    r"(обща?\s+механизация|общо\s+механизация|механизация|труд|работна\s+ръка|"
    r"материал[и]?|оборудване|мрс|транспорт|печалба|нето|бруто|налог|ддс|"
    r"доп\.?\s*р\.?\s*механизация|допълнителни\s+разходи(\s+върху\s+\w+)?|"
    r"няма|сума|итого|общо|всичко|останал[ио]|отстъпка|възмездие|разходи|персонал|"
    r"material|labou?r|machinery|equipment|profit|overhead|total|sum|none|n/?a)"
    r"[\s\d.,%:;\-_/()«»\"']*$",
    re.IGNORECASE,
)


def _is_overhead_label(desc: str) -> bool:
    return bool(_OVERHEAD_LABEL_RE.match(" ".join(desc.split())))


def _looks_like_item_row(
    cells: list[str], cols: dict[int, str], desc_i: int, no_i: int
) -> bool:
    if desc_i >= len(cells):
        return False
    d = cells[desc_i].strip()
    if len(d) < 3 or _TITLE_RE.match(d) or _is_overhead_label(d):
        return False
    has_pos = no_i < len(cells) and bool(_POS_NO.match(cells[no_i]))
    unit_i = next((i for i, r in cols.items() if r == "unit"), -1)
    qty_i = next((i for i, r in cols.items() if r == "qty"), -1)
    has_unit = unit_i >= 0 and unit_i < len(cells) and bool(cells[unit_i].strip())
    has_qty = qty_i >= 0 and qty_i < len(cells) and _to_dec(cells[qty_i]) is not None
    return (has_pos and has_unit) or (has_unit and has_qty) or (has_pos and has_qty)


def _walk_bill_rows(
    grid: list[list[str]], header: _Header
) -> list[ParsedItem]:
    inv = {i: r for i, r in header.cols.items()}
    no_i = next((i for i, r in inv.items() if r == "no"), 0)
    desc_i = next((i for i, r in inv.items() if r == "desc"), -1)
    if desc_i < 0:
        # desc = widest text column
        desc_i = max(
            range(len(grid[header.row])),
            key=lambda i: len(grid[header.row][i]) if i < len(grid[header.row]) else 0,
            default=1,
        )
    pick = lambda r, role: next((i for i, x in inv.items() if x == role), -1)
    unit_i, qty_i = pick(inv, "unit"), pick(inv, "qty")
    price_i, amount_i = pick(inv, "price"), pick(inv, "amount")
    mp_i, ma_i = pick(inv, "mat_price"), pick(inv, "mat_amount")
    code_i = pick(inv, "code")

    items: list[ParsedItem] = []
    section: str | None = None
    for r_i in range(header.end + 1, len(grid)):
        cells = grid[r_i]
        d = cells[desc_i] if desc_i < len(cells) else ""
        if _is_colno_row(cells) or _is_unitlabel_row(cells):
            continue
        if _is_tail_row(cells) and not _looks_like_item_row(cells, inv, desc_i, no_i):
            # never break: КСС layouts put the grand total ABOVE the items
            # and stamp 'без ДДС' labels on section rows mid-table, both of
            # which match the tail tokens. A tail row is skipped, not a
            # terminator — post-table footer noise cannot fake an item row
            # anyway (strict pos+unit/qty gate below).
            continue
        if not _looks_like_item_row(cells, inv, desc_i, no_i):
            if _is_section_row(cells, desc_i):
                sec = d.strip().rstrip(":")
                if sec and not _TITLE_RE.match(sec):
                    section = (section + " / " + sec) if section else sec
                else:
                    section = sec or section
            continue
        qty = _to_dec(cells[qty_i]) if 0 <= qty_i < len(cells) else None
        price = _to_dec(cells[price_i]) if 0 <= price_i < len(cells) else None
        amount = _to_dec(cells[amount_i]) if 0 <= amount_i < len(cells) else None
        # amount fall-back: rightmost numeric to the right of price
        if amount is None and price_i >= 0:
            for i in range(len(cells) - 1, max(price_i, 0), -1):
                if i in (qty_i, mp_i):
                    continue
                v = _to_dec(cells[i])
                if v is not None:
                    amount = v
                    break
        checked = False
        if qty is not None and price is not None and amount is not None and qty > 0 and price > 0:
            expect = qty * price
            if amount > 0:
                checked = abs(amount - expect) / amount < Decimal("0.03")
        items.append(ParsedItem(
            row=r_i + 1,
            pos=(cells[no_i].strip() if no_i < len(cells) else "") or str(len(items) + 1),
            code=(cells[code_i].strip() if 0 <= code_i < len(cells) else None) or None,
            desc=d.strip(),
            unit=_canon_unit(cells[unit_i]) if 0 <= unit_i < len(cells) and cells[unit_i].strip() else None,
            qty=qty,
            price=price,
            amount=amount,
            mat_price=_to_dec(cells[mp_i]) if 0 <= mp_i < len(cells) else None,
            mat_amount=_to_dec(cells[ma_i]) if 0 <= ma_i < len(cells) else None,
            section=section,
            checked=checked,
        ))
    return items


# ---------------------------------------------------------------------------
# Currency + tender context
# ---------------------------------------------------------------------------

def _detect_currency(grid: list[list[str]], fname: str) -> str | None:
    text = " ".join(c for r in grid[:20] for c in r if c).lower() + " " + fname.lower()
    hits: dict[str, int] = {}
    for cur, *toks in _CURRENCY_TOKENS:
        hits[cur] = sum(text.count(t) for t in toks)
    if hits["bgn"] > hits["eur"] * 2:
        return "bgn"
    return "eur" if hits["eur"] else ("bgn" if hits["bgn"] else None)


def _tender_id(path: Path) -> str | None:
    m = re.match(r"^(\d{6,10})__", path.name)
    if m:
        return m.group(1)
    m = re.search(r"(\d{6,10})", path.name)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Analysis-sheet parsing (АНАЛИЗ / unit-price breakdowns)
# ---------------------------------------------------------------------------

def _walk_analysis(grid: list[list[str]], sheet_name: str) -> ParsedAnalysis:
    out = ParsedAnalysis(sheet=sheet_name, title="")
    header_cols: dict[int, str] = {}
    in_resource = False
    cur_section = "труд"
    cur_block: AnalysisBlock | None = None
    expect_item = False          # an АНАЛИЗ marker armed the next СЕК row
    for r_i, cells in enumerate(grid[:2500]):
        flat = [c for c in cells if c]
        joined = " ".join(flat).lower()
        if _ANALYSIS_MARK.search(joined):
            if not out.title:
                out.title = flat[0][:120] if flat else sheet_name
            expect_item = True     # next coded row is the analyzed item
            in_resource = False
            continue
        # СЕК-item row: coded prefix + desc + (usually empty cells + unit at
        # the far right). Lands right after an АНАЛИЗ marker.
        if expect_item and flat:
            code_i = next((i for i, c in enumerate(cells[:3]) if re.match(r"^\d{2}[.\d]*\d$", c.strip())), -1)
            desc_i = next((i for i, c in enumerate(cells[1:5], start=1) if len(c) >= 3), -1)
            if code_i >= 0 and desc_i >= 0:
                if cur_block:
                    out.blocks.append(cur_block)
                unit_v = next((_canon_unit(c) for c in reversed(cells) if c and c.strip().rstrip(".").lower() in _UNIT_CANON), None)
                cur_block = AnalysisBlock(code=cells[code_i].strip(), desc=cells[desc_i].strip(), unit=unit_v)
                expect_item = False
                in_resource = False
                continue
        if re.search(r"^(труд|работна\s+ръка)", joined):
            cur_section = "труд"; continue
        if re.search(r"допълнителни\s+разходи|доп\.?\s*р", joined):
            cur_section = "допълнителни"; continue
        if re.search(r"материал", joined):
            cur_section = "материали"; continue
        if re.search(r"механизац|машин", joined):
            cur_section = "механизация"; continue
        # block-closing / total rows: "Обща цена" seals the СЕК block with
        # its resulting unit price; other сбор rows land in block totals.
        if re.search(r"обща\s+цена", joined):
            v = next((_to_dec(c) for c in reversed(cells) if _to_dec(c) is not None), None)
            if cur_block:
                cur_block.result_unit_price = v
                out.blocks.append(cur_block)
                cur_block = None
            out.totals.setdefault("обща_цена", v)
            expect_item = True
            in_resource = False
            continue
        if re.search(r"всичко\s+преки|общо\s+допълнителни|начисления|печалба", joined):
            v = next((_to_dec(c) for c in reversed(cells) if _to_dec(c) is not None), None)
            key = flat[0].lower()[:40] if flat else "total"
            (cur_block.totals if cur_block else out.totals)[key] = v
            continue
        res_hits = sum(1 for c in flat[:8] if _RESOURCE_HEADER.fullmatch(c.lower()))
        if res_hits >= 3 or "разходни норми" in joined:
            header_cols = {}
            for i, c in enumerate(cells):
                t = c.strip().lower()
                if not t:
                    continue
                if t.startswith("код") or t == "шифр" or t == "сек": header_cols[i] = "code"
                elif t.startswith("наименовани"): header_cols[i] = "desc"
                elif t in ("м-ка", "мярка", "ед", "ед.мярка"): header_cols[i] = "unit"
                elif t.startswith("кол") or "разходни норми" in t or "норма" in t: header_cols[i] = "qty"
                elif t.startswith("коеф"): header_cols[i] = "coef"
                elif "цена" in t: header_cols[i] = "price"
                elif "стойност" in t or "сума" in t: header_cols[i] = "amount"
            in_resource = True
            continue
        # inline-block resource row: desc + unit + numeric inside an open
        # СЕК block even without a fresh header row (measured shape).
        if cur_block is not None and flat and not in_resource:
            desc_i = next((i for i, c in enumerate(cells[1:6], start=1) if len(c) >= 2), -1)
            if desc_i >= 0:
                unit_i = next((i for i, c in enumerate(cells) if c and c.strip().rstrip(".").lower() in _UNIT_CANON), -1)
                nums = [(i, _to_dec(c)) for i, c in enumerate(cells) if i > desc_i and _to_dec(c) is not None]
                if unit_i >= 0 and nums and not _TAIL_RE.search(joined):
                    res = ParsedResource(
                        row=r_i + 1, section=cur_section,
                        code=None, desc=cells[desc_i].strip(),
                        unit=cells[unit_i].strip(),
                        qty=nums[0][1] if nums else None,
                        coef=None,
                        price=nums[1][1] if len(nums) > 1 else None,
                        amount=nums[2][1] if len(nums) > 2 else (nums[-1][1] if nums else None),
                    )
                    cur_block.resources.append(res)
                    out.resources.append(res)
                    continue
        if in_resource and flat:
            desc_i = next((i for i, r in header_cols.items() if r == "desc"), 1)
            if desc_i < len(cells) and len(cells[desc_i]) >= 2 and not _TAIL_RE.search(joined):
                get = lambda role: next((i for i, r in header_cols.items() if r == role), -1)
                ci, di, ui = get("code"), desc_i, get("unit")
                qi, ki, pi, ai = get("qty"), get("coef"), get("price"), get("amount")
                numeric = sum(
                    1 for i in (qi, ki, pi, ai)
                    if 0 <= i < len(cells) and _to_dec(cells[i]) is not None
                )
                if numeric >= 1:
                    res = ParsedResource(
                        row=r_i + 1,
                        section=cur_section,
                        code=cells[ci] or None if 0 <= ci < len(cells) else None,
                        desc=cells[di].strip(),
                        unit=cells[ui].strip() or None if 0 <= ui < len(cells) else None,
                        qty=_to_dec(cells[qi]) if 0 <= qi < len(cells) else None,
                        coef=_to_dec(cells[ki]) if 0 <= ki < len(cells) else None,
                        price=_to_dec(cells[pi]) if 0 <= pi < len(cells) else None,
                        amount=_to_dec(cells[ai]) if 0 <= ai < len(cells) else None,
                    )
                    if cur_block is not None:
                        cur_block.resources.append(res)
                    out.resources.append(res)
                    continue
        m = re.match(r"^(сбор|общо|всичко|печалба|режходи|цена\s+за)\s*[:\-]?\s*(.*)", joined)
        if m:
            v = _to_dec(m.group(2))
            if v is not None:
                (cur_block.totals if cur_block else out.totals)[m.group(1).strip()] = v
    if cur_block is not None:
        out.blocks.append(cur_block)
    return out


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def _grid_from_openpyxl(path: Path) -> Iterator[tuple[str, list[list[str]]]]:
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        for ws in wb.worksheets[:_MAX_SHEETS]:
            grid: list[list[str]] = []
            for row in ws.iter_rows(values_only=True):
                grid.append(_row_cells(row))
                if len(grid) > 40000:
                    break
            yield ws.title, grid
    finally:
        wb.close()


def _grid_from_xlrd(path: Path) -> Iterator[tuple[str, list[list[str]]]]:
    import xlrd

    wb = xlrd.open_workbook(str(path), on_demand=True)
    for name in wb.sheet_names()[:_MAX_SHEETS]:
        ws = wb.sheet_by_name(name)
        grid = [
            [_norm_cell(ws.cell_value(r, c)) for c in range(ws.ncols)]
            for r in range(min(ws.nrows, 40000))
        ]
        yield name, grid


def _grid_from_calamine(path: Path) -> Iterator[tuple[str, list[list[str]]]]:
    """Fallback loader for workbooks that crash xlrd/openpyxl — calamine
    (Rust) tolerates the malformed BIFF8 SST records xlrd asserts on
    (measured: ``AssertionError: _unused_i == nstrings-1`` family)."""
    from python_calamine import load_workbook

    wb = load_workbook(str(path))
    for name in wb.sheet_names[:_MAX_SHEETS]:
        ws = wb.get_sheet_by_name(name)
        grid = [
            [_norm_cell(c) for c in row]
            for row in ws.to_python()[:40000]
        ]
        yield name, grid


def parse_workbook(path: str | Path) -> ParsedFile:
    """Parse one КСС workbook into catalog-shaped items + analysis records.

    Never touches the DB. ``ParsedFile.items`` flattens all bill sheets.
    """
    p = Path(path)
    out = ParsedFile(path=str(p), tender_id=_tender_id(p), currency=None)
    loaders = [
        _grid_from_xlrd if p.suffix.lower() == ".xls" else _grid_from_openpyxl,
    ]
    try:
        import python_calamine  # noqa: F401
        if p.suffix.lower() == ".xls":
            # xlrd handles BIFF8 fine; calamine stays the crash-fallback.
            loaders.append(_grid_from_calamine)
        else:
            # openpyxl is the timeout class (measured: 57.6s vs 2.3s on a
            # 5MB workbook, identical grids) — calamine (Rust) parses first,
            # openpyxl stays the crash-fallback for workbooks it rejects.
            loaders.insert(0, _grid_from_calamine)
    except ImportError:
        pass
    last_err: Exception | None = None
    for loader in loaders:
        try:
            for sheet_name, grid in loader(p):
                if not grid:
                    continue
                if out.currency is None:
                    out.currency = _detect_currency(grid, p.name)
                kind = _classify_sheet(grid, sheet_name)
                ps = ParsedSheet(name=sheet_name, kind=kind)
                if kind == "bill":
                    header = _locate_header(grid)
                    if header:
                        _resolve_amount_vs_price(header, grid)
                        ps.header_row = header.row + 1
                        ps.columns = {role: i for i, role in header.cols.items()}
                        ps.items = _walk_bill_rows(grid, header)
                elif kind == "analysis":
                    ps.analysis = _walk_analysis(grid, sheet_name)
                out.sheets.append(ps)
            return out
        except Exception as e:  # loader-level failure — next loader tries
            last_err = e
            out.sheets.clear()  # partial loader output is discarded whole
            out.errors.append(f"{type(e).__name__}: {e}"[:200])
    return out
