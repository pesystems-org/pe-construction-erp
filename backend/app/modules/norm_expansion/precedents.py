# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Аналог extraction — real priced analyses → ``oe_norm_precedent`` rows.

Two source layouts, one record shape:

* **xlsx analysis book** (``анализи ок``): analysis name in column A on a
  row of its own, ``за <unit>`` marker, section rows (Труд / Материали /
  Механизация / Допълнителни разходи / Общо) in column B, resource rows
  ``name | unit | РН | К | Цена | Общо``, ``върху <клас>`` % начисления,
  and a преки/допълнителни/печалба/Общо totals block.

* **Гауди/BM21 PDF print**: ``<10-digit шифър> <name> за <unit>`` headers
  (``Фирмен <name>`` for non-library work) above ruled resource tables
  (``Основание | Наименование | М-ка | Кол. | Коеф. | Ед. Цена | Стойност``),
  then ``Допълнителни разходи - <клас> : NN %`` / ``Печалба - <клас>`` and
  ``Общо за работата : N €``.

* **bill** (КСС xlsx): numbered rows; used by :func:`reconcile` to pair
  analyses with the positions they priced — the аналог link.

A parsed analysis is evidence of "a real bid charged this for this work".
``parse_*`` functions are pure (no I/O, no DB) so tests feed tuples/dicts
directly; thin ``load_*`` wrappers handle openpyxl/pdfplumber.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Iterator, Sequence

# ---------------------------------------------------------------------------
# shared types
# ---------------------------------------------------------------------------

_CLASS_BG = {
    "труд": "labor",
    "труда": "labor",
    "работна ръка": "labor",
    "материали": "materials",
    "материалите": "materials",
    "материал": "materials",
    "механизация": "machinery",
    "механизацията": "machinery",
    "транспорт": "transport",
    "услуги": "services",
}
_SECTION_WORDS = set(_CLASS_BG) | {"допълнителни разходи", "общо"}
_OVERHEAD_PREFIX = "върху "


def _pct(v: Any) -> float | None:
    """Charge rates come as 90.0 or as the fraction 0.9 — normalize."""
    n = _num(v)
    if n is None:
        return None
    return n * 100 if abs(n) <= 1 else n


@dataclass
class PrecedentDraft:
    """One parsed analysis, pre-dedupe."""

    name: str
    unit: str = ""
    jifwr: str | None = None
    resources: list[dict[str, Any]] = field(default_factory=list)
    charges: dict[str, Any] = field(default_factory=dict)
    direct_total: Decimal | None = None
    total: Decimal | None = None
    bill_refs: list[dict[str, Any]] = field(default_factory=list)
    instance_count: int = 1

    def content_hash(self) -> str:
        def _canon_num(v: Any) -> Any:
            # Parsers mix Decimal and float - json can't take Decimal, and
            # 4.5 vs Decimal('4.5') must hash the same draft identical.
            if isinstance(v, bool) or v is None or isinstance(v, str):
                return v
            if isinstance(v, (int, float, Decimal)):
                try:
                    return format(Decimal(str(v)).normalize(), 'f')
                except ArithmeticError:
                    return str(v)
            if isinstance(v, dict):
                return {k: _canon_num(x) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [_canon_num(x) for x in v]
            return v

        canon = json.dumps(
            {
                "jifwr": self.jifwr,
                "name": _fold(self.name),
                "unit": self.unit,
                "resources": _canon_num(self.resources),
                "charges": _canon_num(self.charges),
                "total": str(self.total) if self.total is not None else None,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()


@dataclass
class BillLine:
    no: str
    name: str
    unit: str
    qty: Decimal | None
    rate: Decimal | None
    sheet: str = ""
    # The stated 'Общо' / row-total column when the bill carries one —
    # kept verbatim so arithmetic flags compare qty*rate against the
    # bidder's own stated total instead of recomputing silently.
    total: Decimal | None = None
    # The КСС шифър column when the bill carries one - the authority's
    # own norm/analysis code ('8103131210', '*332303061', 'СЕК26.219').
    # Captured verbatim so a position's declared code can look its own
    # analysis up exactly, name-free.
    code: str = ""
    # Nearest chapter/part heading above the line ('ЧАСТ ЕЛЕКТРО',
    # 'ПОКРИВИ НА СГРАДАТА'). Feeds the family disambiguation context
    # (батерия/муфа under ELEKTRO) when rows are harvested standalone.
    section: str = ""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


_HOMO_MAP = str.maketrans(
    {"a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х", "y": "у", "k": "к", "m": "м", "t": "т", "h": "н"}
)


def _fold(s: str) -> str:
    low = re.sub(r"\s+", " ", (s or "").strip().lower())
    if re.search(r"[а-яё]", low):
        low = low.translate(_HOMO_MAP)
    return low


def _norm_name(s: str) -> str:
    return re.sub(r"[^0-9a-zа-я]+", " ", _fold(s)).strip()


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    s = str(v).strip().replace("€", "").replace("\xa0", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:  # 1.234,56
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _num(v: Any) -> float | None:
    d = _dec(v)
    return float(d) if d is not None else None


# ---------------------------------------------------------------------------
# xlsx analysis book  (values-only rows)
# ---------------------------------------------------------------------------


def parse_analysis_rows_xlsx(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """Parse the paired-xlsx analysis layout.

    ``rows`` is an iterable of cell-value tuples (openpyxl ``values_only``).
    Analysis header = column 0 non-empty text with every other cell empty.
    """
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    material = list(rows)

    def _col_b_header(i: int, b_s: str) -> bool:
        """Name in col B with everything else empty — a sloppy-authored
        header. Distinguished from a wrapped resource-name continuation by
        requiring a 'за <unit>' marker within the next few rows."""
        low_b = b_s.lower()
        if not b_s or not re.search(r"[A-Za-zА-Яа-я]", b_s):
            return False
        if (
            low_b in _SECTION_WORDS
            or low_b.startswith(_OVERHEAD_PREFIX)
            or low_b in ("преки", "допълнителни", "общо", "печалба")
        ):
            return False
        for look in material[i + 1 : i + 5]:
            cells2 = list(look) + [None] * (7 - len(look))
            if not any(x is not None and str(x).strip() for x in cells2):
                continue
            return any(
                isinstance(x, str) and x.strip().startswith("за ") for x in cells2
            )
        return False

    for i, r in enumerate(material):
        cells = list(r) + [None] * (7 - len(r))
        a, b, c, d, e, f, g = cells[:7]
        a_s = str(a).strip() if a is not None else ""
        b_s = str(b).strip() if b is not None else ""

        # 'Поз. N' in col A + work name in col B (+ optional 'за <unit>' in col G)
        if re.match(r"^поз\.?\s*\d+", a_s, re.I) and b_s:
            cur = PrecedentDraft(name=b_s)
            for cell in (g, f, e):
                if isinstance(cell, str) and cell.strip().lower().startswith("за "):
                    cur.unit = cell.strip()[3:].strip()
                    break
            out.append(cur)
            section = "other"
            continue
        # 'СЕК ...' in col A + work name in col B + 'за' in col F + unit in col G
        if (
            b_s
            and c is None
            and d is None
            and e is None
            and isinstance(f, str)
            and f.strip().lower() == "за"
            and g is not None
            and str(g).strip()
        ):
            cur = PrecedentDraft(name=b_s, unit=str(g).strip())
            if a_s:
                cur.charges["sector_ref"] = a_s
            out.append(cur)
            section = "other"
            continue
        # new analysis: col A text with a real letter, everything else empty
        # — except col G may repeat the stated total (Gaudy export quirk).
        # (lone '-'/dashes are empty-section markers, not headers — they
        # must not fork a draft and swallow the next block's totals)
        if (
            a_s
            and re.search(r"[A-Za-zА-Яа-я]", a_s)
            and a_s.lower() not in _CLASS_BG
            and not a_s.lower().startswith(("възложител", "анализни цени", "обект"))
            and not any(x is not None and str(x).strip() for x in cells[1:6])
            and (g is None or _dec(g) is not None or not str(g).strip())
        ):
            cur = PrecedentDraft(name=re.sub(r"\s*<<[^>]*>>\s*", " ", a_s).strip())
            m = re.search(r"<<\s*([\d\-–]{6,})\s*>>", a_s)
            if m:
                ref = m.group(1)
                digits = re.sub(r"\D", "", ref)
                # <<>> refs are the old РЦ chapter-item scheme (7 digits),
                # not oe_norm_task.jifwr — keep as evidence, never fake the join
                if len(digits) >= 8:
                    cur.jifwr = digits
                else:
                    cur.charges["norm_ref"] = ref
            if _dec(g) is not None:
                cur.total = _dec(g)  # header-line stated total; 'Общо' still wins
            out.append(cur)
            section = "other"
            continue
        # sloppy header variant: name in col B alone, 'за <unit>' follows
        if (
            not a_s
            and not any(x is not None and str(x).strip() for x in cells[2:])
            and _col_b_header(i, b_s)
        ):
            cur = PrecedentDraft(name=b_s)
            out.append(cur)
            section = "other"
            continue
        if cur is None:
            continue

        # unit marker lives in col G ('за м2') in this layout
        for cell in (g, f, e):
            if isinstance(cell, str) and cell.strip().startswith("за "):
                cur.unit = cell.strip()[3:].strip()
                break

        low = b_s.lower()
        low_a = a_s.lower()
        if low_a in _CLASS_BG and not b_s:
            section = _CLASS_BG[low_a]
            continue
        if low in _CLASS_BG:
            section = _CLASS_BG[low]
            continue
        if low == "допълнителни разходи":
            section = "overhead"
            continue
        if isinstance(e, str) and "допълнителни разходи" in e.lower():
            mm = re.search(r"(труд|механизац\w*|материал\w*)", e.lower())
            cls = _CLASS_BG.get(mm.group(1), mm.group(1)) if mm else section
            if _num(f) is not None:
                cur.charges.setdefault(cls, {})["overhead_pct"] = _num(f)
            if _num(g) is not None:
                cur.charges.setdefault(cls, {})["overhead_amt"] = _num(g)
            continue
        if isinstance(f, str) and f.strip().lower().startswith("печалба"):
            mp = re.search(r"(\d+(?:[.,]\d+)?)\s*%", f)
            if mp:
                cur.charges["profit_pct"] = float(mp.group(1).replace(",", "."))
            if _num(g) is not None:
                cur.charges["profit_amt"] = _num(g)
            continue
        if isinstance(f, str) and f.strip().lower().startswith("общо труд"):
            if _num(g) is not None:
                cur.total = _dec(g)
            continue
        if low == "общо" and g is None:
            continue
        if low.startswith(_OVERHEAD_PREFIX):
            cls = _CLASS_BG.get(low[len(_OVERHEAD_PREFIX):].strip(), low[len(_OVERHEAD_PREFIX):].strip())
            cur.charges.setdefault(cls, {})["overhead_pct"] = _num(d)
            continue
        # 'общо' / 'единична цена' with a value: direct+charges subtotal first,
        # grand total last — every hit overwrites, so the final total wins.
        if low in ("общо", "единична цена"):
            if _num(g) is not None:
                if cur.total is not None:
                    cur.charges["stated_subtotal"] = float(cur.total)
                cur.total = _dec(g)
            continue
        if low == "печалба":
            cur.charges["profit_pct"] = _num(d)
            continue
        if low == "преки":
            cur.direct_total = _dec(g)
            continue
        if low == "допълнителни":
            cur.charges["stated_overhead_total"] = _num(g)
            continue

        # resource row: name + unit + qty + rate (+optional amount)
        if b_s and c is not None and _dec(d) is not None and _dec(f) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": b_s,
                    "unit": str(c).strip(),
                    "qty": _num(d),
                    "koef": _num(e) if _num(e) is not None else 1.0,
                    "rate": _num(f),
                    "amount": _num(g),
                    "basis": a_s if a_s and a_s not in ("-", "—", "–") else None,
                }
            )
    return out


# ---------------------------------------------------------------------------
# bill (КСС) — header-detected numbered rows
# ---------------------------------------------------------------------------

_NAME_HDR = ("наименован", "видове", "вид работ", "вид строително", "описание", "вид смр", "смр", "кратък текст")
_UNIT_HDR = ("м-ка", "мярка", "м.ка", "мерка", "м.е.", "мерна единица", "бме")
_QTY_HDR = ("к-во", "количество", "коли", "кол")
_RATE_HDR = ("ед.цена", "ед. цена", "единична цена", "ед цена", "ед.цена в евро")
_TOT_HDR = ("ст-ст", "стойност", "обща цена", "обща стойност", "общо\nв евро")
# The КСС шифър column - same header vocabulary the BOQ importer uses.
_CODE_HDR = (
    "шифър", "шиф", "код", "шифър код", "шифър (код)",
    "нормен шифър", "код на позицията", "ксс код", "ксс",
    "sap №", "sap № на услугата",
)


def _find_bill_columns(rows: list[Sequence[Any]]) -> dict[str, int] | None:
    for r in rows[:15]:
        flat_top = " ".join(_fold(str(c)) for c in r if c is not None)
        if re.search(r"\bанализи\s+(на|за|към)\b|^анализи$", flat_top.strip()):
            return None
        if r and r[0] is not None and re.match(r"^n\.\d+(\.\d+)*$", str(r[0]).strip().lower()):
            return None
    for row_idx, r in enumerate(rows):
        folded = [_fold(str(c)) if c is not None else "" for c in r]
        # 'Основание'/'Коеф.' cells mark a recipe grid (гауди ресурсна
        # ведомост) — but only when the row carries no quantity header.
        # Priced bills legitimately add an 'Основание' norm-ref column next
        # to 'к-во'; recipe grids never do.
        has_qty_hdr = any(
            any(h in f for h in _QTY_HDR) or f.startswith("кол") for f in folded
        )
        if not has_qty_hdr and any(f == "основание" or f.startswith("коеф") for f in folded):
            continue
        cols: dict[str, int] = {}
        for i, cell in enumerate(r):
            s = _fold(str(cell)) if cell is not None else ""
            if not s:
                continue
            if s in ("№", "поз.", "поз", "no", "№ по ред", "ред", "ном.", "ном", "номер", "позиция") and "no" not in cols:
                cols["no"] = i
            elif any(h in s for h in _NAME_HDR) and "name" not in cols:
                cols["name"] = i
            elif (
                any(h == s or s.startswith(h) for h in _UNIT_HDR)
                or ("мярка" in s and "цена" not in s)
                or ("м-ка" in s and "цена" not in s)
                or re.match(r"^ед\.?\s*м\.?$", s)
            ) and "unit" not in cols:
                cols["unit"] = i
            elif any(h in s for h in _QTY_HDR) and "х " not in s and "* " not in s and "qty" not in cols:
                cols["qty"] = i
            elif (
                any(h in s for h in _TOT_HDR)
                or "обща" in s
                or "общо" in s
                or "стойност" in s
                or "ст-ст" in s
                or "х количество" in s
                or "х кол" in s
            ):
                if "total" not in cols:
                    cols["total"] = i
                elif "rate" not in cols and cols["total"] == i - 1:
                    cols["rate"] = cols["total"]
                    cols["total"] = i
            elif (
                (
                    any(h in s for h in _RATE_HDR)
                    or s == "цена"
                    or s.startswith("цена ")
                    or s.startswith("ед.")
                )
                and "актуална" not in s
                and "общ" not in s
                and "стойност" not in s
                and "ст-ст" not in s
            ):
                if "rate" not in cols:
                    cols["rate"] = i
                elif "total" not in cols:
                    cols["total"] = i
            elif (
                any(h == s or s.startswith(h) for h in _CODE_HDR)
                and "code" not in cols
            ):
                cols["code"] = i
        if {"unit", "qty", "rate"} <= set(cols) and "name" not in cols and cols["unit"] >= 1:
            cand_name = cols["unit"] - 1
            cand_txt = _fold(str(r[cand_name])) if cand_name < len(r) and r[cand_name] is not None else ""
            if cand_txt.startswith("обект"):
                cols["name"] = cand_name
        # headerless ед.цена column: sits between количество and ст-ст
        # with a blank header cell (КСС образец family), even when a hidden
        # engineer-estimate 'цена' column sits at total - 2.
        if "total" in cols and (
            "rate" not in cols or cols["total"] == cols["rate"] + 2
        ):
            cand = cols["total"] - 1
            if cand > cols.get("qty", -1):
                raw = r[cand] if cand < len(r) else None
                if raw is None or not str(raw).strip():
                    cols["rate"] = cand
        if {"name", "unit", "qty"} <= set(cols):
            if "no" not in cols:
                if "code" in cols and cols["code"] == cols["name"] - 1:
                    cols["no"] = max(0, cols["code"] - 1)
                else:
                    cols["no"] = max(0, cols["name"] - 1) if cols["name"] > 0 else 0
            cols["_hdr_row"] = row_idx
            return cols
    return None


def parse_bill_rows(rows: Iterable[Sequence[Any]], sheet: str = "") -> list[BillLine]:
    """Parse numbered (and unnumbered priced leaf) КСС positions after locating the header row's columns."""
    material = [list(r) for r in rows]
    cols = _find_bill_columns(material)
    if not cols:
        return []
    hdr_row = cols.get("_hdr_row", -1)
    out: list[BillLine] = []
    seen_header = False
    last_heading = ""
    chapter_heading = ""
    def _looks_chapter(t: str) -> bool:
        if re.match(r"^\s*част\b", t, re.I):
            return True
        alpha = [c for c in t if c.isalpha()]
        return len(alpha) >= 8 and sum(1 for c in alpha if c.isupper()) >= 0.8 * len(alpha)
    for row_idx, r in enumerate(material):
        raw_no = r[cols["no"]] if r and cols["no"] < len(r) else None
        row0 = str(raw_no).strip() if raw_no is not None else ""
        if not seen_header:
            if row_idx == hdr_row or any(h in _fold(str(v)) for v in r for h in _NAME_HDR if v is not None):
                seen_header = True
            continue
        def cell(k: str) -> Any:
            i = cols.get(k, -1)
            return r[i] if 0 <= i < len(r) else None
        raw_name = cell("name")
        name = str(raw_name).strip() if raw_name is not None else ""
        raw_unit = cell("unit")
        unit = str(raw_unit).strip() if raw_unit is not None else ""
        qty = _dec(cell("qty"))
        rate = _dec(cell("rate"))
        if (
            qty is not None
            and qty > 1
            and rate is not None
            and rate > 0
            and cols.get("rate", -1) > cols.get("qty", -1) + 1
        ):
            prev_cell = _dec(r[cols["rate"] - 1]) if cols["rate"] - 1 < len(r) else None
            if (
                prev_cell is not None
                and prev_cell > 0
                and abs(float(qty * prev_cell) - float(rate)) <= max(0.15, 0.01 * float(rate))
            ):
                rate = prev_cell
        if name and not unit and qty is None and (rate is None or rate == 0):
            if not re.match(r"^\d+(\.\d+)*\.?$", name):
                last_heading = name
                if _looks_chapter(name):
                    chapter_heading = name
            continue
        # pos ids are token-shaped: digits, roman/letter chapters and
        # sub-letter suffixes (I01.а., А2.б, 3.1) — one dot-separated run.
        numbered = bool(re.match(r"^[0-9A-Za-zА-Яа-я]+(\.[0-9A-Za-zА-Яа-я]+)*\.?$", row0))
        unnumbered_priced = (
            not row0
            and bool(name)
            and bool(unit)
            and not re.match(r"^\d+(\.\d+)*\.?$", unit)
            and qty is not None
            and qty > 0
            and rate is not None
            and rate > 0
            and not name.lower().startswith(("общо", "всичко", "ддс", "стойност"))
        )
        if not numbered and not unnumbered_priced:
            continue
        if not name:
            continue
        if re.match(r"^\d+(\.\d+)*\.?$", name):
            # "1.0|2.0|3.0|4.0|5.0" legend row has numeric unit ("3.0") — skip it.
            if re.match(r"^\d+(\.\d+)*\.?$", unit) or not last_heading or not rate or rate <= 0:
                continue
            name = f"{last_heading}; ф{name.rstrip('.')}"
        elif (name.startswith("-") or name.lower().startswith("за ")) and last_heading and len(name) < 40:
            name = f"{last_heading} {name}"
        else:
            last_heading = name
        no_str = row0.rstrip(".") if numbered else str(len(out) + 1)
        raw_code = cell("code")
        out.append(
            BillLine(
                no=no_str,
                name=name,
                unit=unit,
                qty=qty,
                rate=rate,
                sheet=sheet,
                code=str(raw_code).strip() if raw_code is not None else "",
                section=chapter_heading,
                total=_dec(cell("total")),
            )
        )
    return out


# ---------------------------------------------------------------------------
# Гауди PDF print — шифър-keyed analyses over ruled tables
# ---------------------------------------------------------------------------

_PDF_HDR = re.compile(r"^(\d{8,14})\s+(.+?)\s+за\s+(\S+)\s*$")
_PDF_FIRM = re.compile(r"^Фирмен\s+(.+?)\s+за\s+(\S+)\s*$", re.IGNORECASE)
_PDF_OVERHEAD = re.compile(r"Допълнителни разходи\s*-\s*(\S+)\s*:\s*([\d,]+)\s*%", re.IGNORECASE)
_PDF_PROFIT = re.compile(r"Печалба\s*-\s*(\S+)\s*:\s*([\d,]+)\s*%", re.IGNORECASE)
_PDF_TOTAL = re.compile(r"Общо за работата\s*:\s*([\d,]+(?:[.,]\d+)?)\s*€?", re.IGNORECASE)
_PDF_SECTIONS = set(_CLASS_BG)


def parse_pdf_pages(pages: Iterable[dict[str, Any]]) -> list[PrecedentDraft]:
    """Parse pre-extracted pages: ``{'lines': [(top, text)], 'tables': [{'top': y, 'rows': [[cells]]}]}``.

    Events (header lines, section captions, tables) merge by y-position;
    each ruled table lands on the analysis whose header precedes it, under
    the nearest preceding section caption. Y-positions reset every page —
    ordering is per-page, never across pages.
    """
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"

    for pg in pages:
        events: list[tuple[float, str, Any]] = [
            (float(top), "line", text) for top, text in pg.get("lines", [])
        ]
        events.extend(
            (float(tb.get("top", 0)), "table", tb.get("rows", []))
            for tb in pg.get("tables", [])
        )
        events.sort(key=lambda x: x[0])

        for _top, kind, payload in events:
            if kind == "line":
                line = str(payload).strip()
                m = _PDF_HDR.match(line)
                if m:
                    cur = PrecedentDraft(
                        name=m.group(2).strip(), unit=m.group(3).strip(), jifwr=m.group(1)
                    )
                    out.append(cur)
                    section = "other"
                    continue
                mf = _PDF_FIRM.match(line)
                if mf:
                    cur = PrecedentDraft(
                        name=mf.group(1).strip(), unit=mf.group(2).strip()
                    )
                    out.append(cur)
                    section = "other"
                    continue
                if cur is None:
                    continue
                low = line.lower()
                if low in _PDF_SECTIONS:
                    section = _CLASS_BG[low]
                    continue
                mo = _PDF_OVERHEAD.search(line)
                if mo:
                    cls = _CLASS_BG.get(mo.group(1).lower(), mo.group(1).lower())
                    cur.charges.setdefault(cls, {})["overhead_pct"] = _num(mo.group(2))
                    continue
                mp = _PDF_PROFIT.search(line)
                if mp:
                    cls = _CLASS_BG.get(mp.group(1).lower(), mp.group(1).lower())
                    cur.charges.setdefault(cls, {})["profit_pct"] = _num(mp.group(2))
                    continue
                mt = _PDF_TOTAL.search(line)
                if mt:
                    cur.total = _dec(mt.group(1))
                    continue
            else:  # table
                if cur is None:
                    continue
                for row in payload:
                    cells = [
                        ("" if c is None else " ".join(str(c).split()))
                        for c in (row or [])
                    ]
                    if len(cells) < 7 or cells[1].lower().startswith("наименован"):
                        continue
                    basis, name, unit, qty, koef, price, amount = cells[:7]
                    if not name or _dec(qty) is None or _dec(price) is None:
                        continue
                    cur.resources.append(
                        {
                            "cls": section,
                            "name": name,
                            "unit": unit,
                            "qty": _num(qty),
                            "koef": _num(koef) if _num(koef) is not None else 1.0,
                            "rate": _num(price),
                            "amount": _num(amount),
                            "basis": basis or None,
                        }
                    )

    for cur in out:
        if cur.direct_total is None and cur.resources:
            s = sum(Decimal(str(r["amount"] or 0)) for r in cur.resources)
            if s:
                cur.direct_total = s
    return out


# ---------------------------------------------------------------------------
# reconcile analyses ↔ bill lines
# ---------------------------------------------------------------------------


def _rate_kind(a_total: Decimal | None, b_rate: Decimal | None) -> str | None:
    """Rate agreement: 'exact' within ±0.02, 'rounded' when the bill carries
    the analysis total rounded to a friendly figure (bids round to whole or
    1-decimal euros), else None."""
    if a_total is None or b_rate is None:
        return None
    if abs(a_total - b_rate) <= Decimal("0.02"):
        return "exact"
    for q in (Decimal("1"), Decimal("0.1")):
        if abs(a_total.quantize(q) - b_rate) <= Decimal("0.005"):
            return "rounded"
    return None


def reconcile(
    analyses: Iterable[PrecedentDraft], bill: Iterable[BillLine]
) -> dict[str, Any]:
    """Pair each analysis to bill lines by normalized name; flag rate agreement.

    Names reconcile exact-normalized first, then prefix either direction
    (bills truncate qualifiers like 'с фугорезачка'). ``bill_refs`` land on
    the draft. Returns a coverage report.
    """
    bill_list = list(bill)
    by_name: dict[str, list[BillLine]] = {}
    for b in bill_list:
        by_name.setdefault(_norm_name(b.name), []).append(b)

    report = {"analyses": 0, "exact": 0, "prefix": 0, "unmatched": 0, "rate_ok": 0, "rate_off": 0}
    for a in analyses:
        report["analyses"] += 1
        n = _norm_name(a.name)
        hits = by_name.get(n)
        how = "exact"
        if not hits:
            hits = [
                b
                for k, v in by_name.items()
                for b in v
                if n and k and (n.startswith(k) or k.startswith(n))
            ]
            how = "prefix"
        if not hits:
            report["unmatched"] += 1
            continue
        report[how] += 1
        for b in hits:
            kind = _rate_kind(a.total, b.rate)
            a.bill_refs.append(
                {
                    "no": b.no,
                    "name": b.name,
                    "qty": str(b.qty) if b.qty is not None else None,
                    "rate": str(b.rate) if b.rate is not None else None,
                    "unit": b.unit,
                    "code": b.code or None,
                    "match": how,
                    "rate_ok": kind is not None,
                    "rate_kind": kind,
                }
            )
            report["rate_ok" if kind else "rate_off"] += 1
    return report


# ---------------------------------------------------------------------------
# dedupe — repeated prints of the same analysis
# ---------------------------------------------------------------------------


def dedupe(drafts: Iterable[PrecedentDraft]) -> list[PrecedentDraft]:
    """Collapse identical analysis content into one row + instance_count."""
    seen: dict[str, PrecedentDraft] = {}
    counts: dict[str, int] = {}
    order: list[str] = []
    for d in drafts:
        h = d.content_hash()
        if h not in seen:
            seen[h] = d
            counts[h] = 0
            order.append(h)
        counts[h] += 1
        seen[h].bill_refs.extend(d.bill_refs)
    out = []
    for h in order:
        seen[h].instance_count = counts[h]
        out.append(seen[h])
    return out





# ---------------------------------------------------------------------------
# layout 3 — contractor workbook (АНАЛИЗ N.n / ШИФЪР: / МЯРКА: blocks)
# ---------------------------------------------------------------------------

_WB_SECTIONS = {
    "труд:": "labor",
    "материали:": "materials",
    "механизация:": "machinery",
    "транспорт:": "transport",
    "услуги:": "services",
    "услуги :": "services",
    "услуга:": "services",
}
_WB_SKIP_PREFIXES = ("общо", "доп.", "печалба", "анализ")


def parse_analysis_rows_workbook(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """Contractor workbook layout (анализи емт строй): 'АНАЛИЗ N.n' +
    'ШИФЪР: <ref>' + 'МЯРКА: <unit>' + name, then ТРУД:/МАТЕРИАЛИ:/
    МЕХАНИЗАЦИЯ: sections with resource rows
    ``ном | · | име | мярка | р.н. | цена | коеф. | стойн. | формула``,
    ДОП.Р.<клас> (%) начисления and an ОБЩО EUR ladder."""
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    awaiting = ""

    for r in rows:
        cells = list(r) + [None] * (10 - len(r))
        num0, c2, c3, c4, c5, c6, c7 = (
            cells[0], cells[2], cells[3], cells[4], cells[5], cells[6], cells[7]
        )
        t = str(c2).strip() if c2 is not None else ""
        low = t.lower()

        if low.startswith("анализ"):
            cur = PrecedentDraft(name="")
            out.append(cur)
            section, awaiting = "other", "head"
            continue
        if cur is None:
            continue
        if low.startswith("шифър"):
            ref = t.split(":", 1)[1].strip() if ":" in t else ""
            digits = re.sub(r"\D", "", ref)
            if ref and len(digits) >= 8 and re.match(r"^[\d\s\-]*$", ref):
                cur.jifwr = digits
            elif ref:
                # СЕК/РЦ schemes don't join oe_norm_task — evidence only
                cur.charges["norm_ref"] = ref
            continue
        if low.startswith("мярка"):
            cur.unit = t.split(":", 1)[1].strip() if ":" in t else ""
            continue
        if awaiting == "head" and t and not cur.name:
            if not low.startswith(_WB_SKIP_PREFIXES) and low not in _WB_SECTIONS:
                cur.name = t
                awaiting = "body"
            continue
        if low in _WB_SECTIONS:
            section = _WB_SECTIONS[low]
            continue
        if low.startswith("общо преки"):
            cur.direct_total = _dec(c7)
            continue
        if low.startswith("общо допълнителни") or low.startswith("общо доп."):
            cur.charges["stated_overhead_total"] = _num(c7)
            continue
        if low.startswith("общо разходи"):
            cur.charges["stated_subtotal"] = _num(c7)
            continue
        if low.startswith("доп.р.") or low.startswith("доп.разходи"):
            mm = re.match(r"доп\.р\.\s*([а-я]+)", low)
            cls = _CLASS_BG.get(mm.group(1), mm.group(1)) if mm else "other"
            pct = _num(c4)
            if pct is not None or cls != "other":
                ent = cur.charges.setdefault(cls, {})
                ent["overhead_pct"] = pct
                amt = _num(c7)
                if amt is not None:
                    ent["overhead_amt"] = amt
            continue
        if low.startswith("печалба"):
            cur.charges["profit_pct"] = _num(c4)
            pamt = _num(c7)
            if pamt is not None:
                cur.charges["profit_amt"] = pamt
            continue
        if low.startswith("общо eur") or low.startswith("общо за работата"):
            cur.total = _dec(c7)
            continue
        if low.startswith("общо"):
            continue  # ОБЩО ТРУД / ОБЩО МАТЕРИАЛИ section subtotals

        # resource row: ном | (blank) | име | мярка | р.н. | цена | коеф. | стойн.
        if t and c3 is not None and _dec(c4) is not None and _dec(c5) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": t,
                    "unit": str(c3).strip(),
                    "qty": _num(c4),
                    "koef": _num(c6) if _num(c6) is not None else 1.0,
                    "rate": _num(c5),
                    "amount": _num(c7),
                    "basis": str(num0).strip() if num0 is not None else None,
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout 3b — workbook shifted a column left (Анализни цени ЕТАП… xls)
# ---------------------------------------------------------------------------


def parse_analysis_rows_workbook_b(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """БИТУМИНА-style workbook: work name col1 + unit col2, sections
    'МЕХАНИЗАЦИЯ:'/'ТРУД:'/'МАТЕРИАЛИ:' col1, resources
    ``ном|име|мярка|р.н.|цена|·|коеф|стойн.`` (rate col4, amount col7),
    ДОП.Р.<клас> (%) rows pct col3, ОБЩО РАЗХОДИ/ПЕЧАЛБА/ОБЩО ЕВРО ladder.
    Stage captions ('Етап 1 — от км …') sit in col1 too — a name row is one
    whose first non-empty follower is a section row."""
    out: list[PrecedentDraft] = []
    material = list(rows)
    cur: PrecedentDraft | None = None
    section = "other"

    def _c(row: Sequence[Any], i: int) -> Any:
        return row[i] if i < len(row) else None

    def _txt(row: Sequence[Any], i: int) -> str:
        v = _c(row, i)
        return str(v).strip() if v is not None else ""

    for i, r in enumerate(material):
        b = _txt(r, 1)
        low = b.lower()
        if not b and not any(_txt(r, k) for k in range(9)):
            continue
        if low in _WB_SECTIONS:
            section = _WB_SECTIONS[low]
            continue
        if low == "доп.разходи" or low.startswith("доп.разходи"):
            section = "other"
            continue
        if cur is not None:
            if low.startswith("общо допълнителни"):
                cur.charges["stated_overhead_total"] = _num(_c(r, 7))
                continue
            if low.startswith("общо разходи"):
                cur.charges["stated_subtotal"] = _num(_c(r, 7))
                continue
            if low.startswith("доп.р."):
                mm = re.match(r"доп\.р\.\s*([а-я]+)", low)
                cls = _CLASS_BG.get(mm.group(1), mm.group(1)) if mm else "other"
                ent = cur.charges.setdefault(cls, {})
                ent["overhead_pct"] = _num(_c(r, 3))
                amt = _num(_c(r, 7))
                if amt is not None:
                    ent["overhead_amt"] = amt
                continue
            if low.startswith("печалба"):
                cur.charges["profit_pct"] = _num(_c(r, 3))
                pamt = _num(_c(r, 7))
                if pamt is not None:
                    cur.charges["profit_amt"] = pamt
                continue
            if low.startswith("общо eвро") or low.startswith("общо евро") or low.startswith("общо eur"):
                cur.total = _dec(_c(r, 7))
                continue
            if low.startswith("общо"):
                continue  # ОБЩО <section> subtotals
            # resource row: numeric qty c3 + rate c4 + amount c7
            if b and _dec(_c(r, 3)) is not None and _dec(_c(r, 4)) is not None and _dec(_c(r, 7)) is not None:
                cur.resources.append(
                    {
                        "cls": section,
                        "name": b,
                        "unit": _txt(r, 2),
                        "qty": _num(_c(r, 3)),
                        "koef": _num(_c(r, 6)) if _num(_c(r, 6)) is not None else 1.0,
                        "rate": _num(_c(r, 4)),
                        "amount": _num(_c(r, 7)),
                        "basis": _txt(r, 0) or None,
                    }
                )
                continue
        # header candidate: col1 text + col2 unit, next non-empty row a section
        if (
            b
            and re.search(r"[A-Za-zА-Яа-я]", b)
            and not low.startswith(_WB_SKIP_PREFIXES)
            and low not in _WB_SECTIONS
            and _txt(r, 2)
        ):
            nxt = next(
                (m for m in material[i + 1 :] if any(_txt(m, k) for k in range(9))),
                None,
            )
            nxt_low = _txt(nxt, 1).lower() if nxt is not None else ""
            if nxt_low in _WB_SECTIONS or nxt_low.startswith("доп.разходи"):
                cur = PrecedentDraft(name=b, unit=_txt(r, 2))
                out.append(cur)
                section = "other"
    return [d for d in out if d.name and (d.resources or d.total is not None)]


# ---------------------------------------------------------------------------
# layout 3c — 'No.N' workbook (sections col1, КРАЙНА ЦЕНА ladder)
# ---------------------------------------------------------------------------


def parse_analysis_rows_nonum(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """'No.N'/шифър/серв.колона analysis workbooks — one grid family with a
    floating name column. nc is discovered from the first section caption
    ('ТРУД:'/'МЕХАНИЗАЦИЯ:'/'МАТЕРИАЛИ:' sits at col1 in Анализи_ОП/ЕТАП
    files, col2 in ОП серв.колона files). Header shapes:
      - 'No.N'/'N.N'/numeric col0 + name col nc
      - letters col0 ('Вътрешно фирмени норми') + numeric код col1 + name col2
    Resources ``…|име|мярка|норма|цена|…|коеф|стойн`` (qty nc+2, rate nc+3,
    koef nc+5, amount = last numeric); 'Доп.разх. (<клас>), %' pct nc+2;
    ladder keywords: 'всичко преки', 'общо преки', 'общо доп.', 'печалба',
    'начисления', 'крайна цена', 'общо евро', 'обща цена'."""
    material = list(rows)
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"

    def _tx(row: Sequence[Any], i: int) -> str:
        v = row[i] if i < len(row) else None
        return str(v).strip() if v is not None else ""

    def _amt(row: Sequence[Any]) -> float | None:
        for i in range(len(row) - 1, 3, -1):
            if _num(row[i]) is not None:
                return _num(row[i])
        return None

    # find the name column: the column holding a section caption first
    nc = 1
    for r in material[:80]:
        for i in (1, 2):
            v = _tx(r, i).lower().rstrip(":").strip()
            if v in _CLASS_BG:
                nc = i
                break
        else:
            continue
        break

    for i, r in enumerate(material):
        cells = list(r) + [None] * (10 - len(r))
        a_s = _tx(r, 0)
        b_s = _tx(r, nc)
        low = b_s.lower()
        amt = _amt(cells)

        # header: position marker col0 + name at nc + next non-empty row a
        # section at nc. '2000' chapters carry no unit/name → skipped by
        # the letters test on the name cell.
        hdr = False
        if a_s and b_s and re.search(r"[A-Za-zА-Яа-я]", b_s):
            if re.match(r"^(no\.?\s*\d+|\d+(\.\d+)*)$", a_s.lower()):
                hdr = True
            elif re.search(r"[A-Za-zА-Яа-я]", a_s) and _num(cells[1]) is not None:
                hdr = True  # серв.колона: text basis + numeric code
        if hdr:
            nxt = next(
                (m for m in material[i + 1 :] if any(_tx(m, k) for k in range(10))),
                None,
            )
            nxt_bare = _tx(nxt, nc).lower().rstrip(":").strip() if nxt is not None else ""
            if nxt_bare in _CLASS_BG:
                cur = PrecedentDraft(
                    name=b_s,
                    unit=_tx(r, nc + 1),
                )
                # серв.колона code is evidence, not a library jifwr
                if _num(cells[1]) is not None and re.search(r"[A-Za-zА-Яа-я]", a_s):
                    cur.charges["norm_ref"] = a_s
                out.append(cur)
                section = "other"
                continue
            hdr = False
        if cur is None:
            continue
        bare = low.rstrip(":").strip()
        if bare in _CLASS_BG:
            section = _CLASS_BG[bare]
            continue
        if bare.startswith("доп") and bare.endswith("разходи"):
            continue  # 'ДОП. РАЗХОДИ:'/'ДОПЪЛНИТЕЛНИ РАЗХОДИ:' section marker
        if (
            low.startswith("доп.разх")
            or low.startswith("доп.р.")
            or low.startswith("доп.р-ди")
            or low.startswith("допълн")
        ):
            mm = re.search(r"(механизац\w*|мех\b|материал\w*|услуг\w*|труд\w*|транспорт\w*)", low)
            g = mm.group(1) if mm else "other"
            cls = "machinery" if g.startswith("мех") else _CLASS_BG.get(g, g)
            pct = _pct(cells[nc + 2])
            if pct is not None or cls != "other":
                cur.charges.setdefault(cls, {})["overhead_pct"] = pct
            continue
        if low.startswith("начисления"):
            cur.charges["profit_pct"] = _pct(cells[nc + 2])
            continue
        if low.startswith("всичко преки"):
            cur.direct_total = _dec(amt)
            continue
        if low.startswith("всичко"):
            cur.charges["stated_subtotal"] = amt
            continue
        if low.startswith("общо преки"):
            cur.direct_total = _dec(amt)
            continue
        if low.startswith("общо доп"):
            cur.charges["stated_overhead_total"] = amt
            continue
        if low.startswith("печалба"):
            cur.charges["profit_pct"] = _pct(cells[nc + 2])
            continue
        if low.startswith("крайна цена") or low.startswith("общо евро") or low.startswith("обща цена"):
            cur.total = _dec(amt)
            continue
        if low.startswith("общо") or low.startswith("-"):
            continue  # ОБЩО <section> and the '- <cls>' breakdown rows
        if b_s and _dec(cells[nc + 2]) is not None and _dec(cells[nc + 3]) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": b_s,
                    "unit": _tx(r, nc + 1),
                    "qty": _num(cells[nc + 2]),
                    "koef": _num(cells[nc + 5]) if _num(cells[nc + 5]) is not None else 1.0,
                    "rate": _num(cells[nc + 3]),
                    "amount": amt,
                    "basis": a_s or None,
                }
            )
    return [d for d in out if d.name and (d.resources or d.total is not None)]


# ---------------------------------------------------------------------------
# layout 4 — Гауди xls export (numbered position blocks, Основание codes)
# ---------------------------------------------------------------------------

_XG_CHARGE = re.compile(r"допълнителни разходи\s*-\s*([а-я]+)\s*:?", re.IGNORECASE)


def parse_analysis_rows_gaudi_xls(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """Гауди xls export (анализи САДОВО): '1.0 <name>' headers, Труд/
    Материали/Механизация section rows in col 0, 'Основание|Наименование|
    М-ка|Кол.|Коеф.|Ед. Цена|Стойност' resource grids (col 0 carries the
    basis code), per-section 'Общо: ', 'Допълнителни разходи - <клас> :' +
    'Доставно складови разходи :', 'Сбор : ', 'Печалба NN%: ',
    'Общо за работата : '."""
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    material = list(rows)

    _GAUDI_MARKERS = set(_CLASS_BG) | {"основание"}
    _GAUDI_HDR = re.compile(r"^(раздел|анализ)", re.IGNORECASE)

    # file-level param block (Строеж header rows): 'Доставно Складови
    # Разходи' 0.1, 'Допълнителни труд' 1.0, 'Печалба' 0.1 …— fraction rates
    file_params: dict[str, float] = {}
    for r in material[:24]:
        cells = list(r) + [None] * (8 - len(r))
        name = str(cells[1]).strip().lower() if cells[1] is not None else ""
        v = _num(cells[2])
        if name and v is not None and abs(v) <= 1:
            file_params[name] = v

    def _is_header(i: int, a_s: str, b_s: str) -> bool:
        """'N.N <name>' or 'Раздел I - Анализ №N <name>' is a position
        header only when the first non-empty row after it is a section
        caption or the 'Основание' column header — basis codes like
        '08.043' share the N.N shape but lead into data."""
        num_shape = bool(re.match(r"^\d+\.\d+$", a_s)) or bool(_GAUDI_HDR.match(a_s))
        if not (num_shape and b_s and re.search(r"[A-Za-zА-Яа-я]", b_s)):
            return False
        for look in material[i + 1 :]:
            if not any(v is not None and str(v).strip() for v in look):
                continue  # fully blank spacer row
            c0 = str(look[0]).strip().lower() if look and look[0] is not None else ""
            return c0 in _GAUDI_MARKERS
        return False

    for i, r in enumerate(material):
        cells = list(r) + [None] * (8 - len(r))
        c0, c1, c2, c3, c4, c5, c6 = cells[:7]
        a_s = str(c0).strip() if c0 is not None else ""
        b_s = str(c1).strip() if c1 is not None else ""
        low_a = a_s.lower()

        if _is_header(i, a_s, b_s):
            cur = PrecedentDraft(name=b_s)
            # 'Раздел I - Анализ №N' headers carry 'за <unit>' in trailing
            # cells of the same row ('за ' + 'м2' pair or 'за м2' single)
            for k, v in enumerate(cells):
                if isinstance(v, str) and v.strip() == "за" and k + 1 < len(cells):
                    cur.unit = str(cells[k + 1] or "").strip()
                elif isinstance(v, str) and v.strip().startswith("за "):
                    cur.unit = v.strip()[3:].strip()
            out.append(cur)
            section = "other"
            continue
        if cur is None:
            continue
        if low_a in _CLASS_BG:
            section = _CLASS_BG[low_a]
            continue
        if low_a == "основание":
            continue

        tail = str(c4).strip().lower() if c4 is not None else ""
        tail5 = str(c5).strip().lower() if c5 is not None else ""
        mc = _XG_CHARGE.search(tail) or _XG_CHARGE.search(tail5)
        if mc:
            cls = _CLASS_BG.get(mc.group(1).lower(), mc.group(1).lower())
            cur.charges.setdefault(cls, {})["overhead_pct"] = _pct(c5)
            continue
        if "доставно складови" in tail or "доставно складови" in tail5:
            cur.charges.setdefault("materials", {})["delivery_pct"] = _pct(c5)
            continue
        if tail5.startswith("сбор"):
            cur.charges["stated_subtotal"] = _num(c6)
            continue
        if tail5.startswith("печалба"):
            mp = re.search(r"([\d,\.]+)\s*%", tail5)
            cur.charges["profit_pct"] = _num(mp.group(1)) if mp else None
            continue
        if tail5.startswith("общо за работата"):
            cur.total = _dec(c6)
            continue
        if tail5.startswith("общо"):
            continue  # per-section total

        if b_s and c2 is not None and _dec(c3) is not None and _dec(c5) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": b_s,
                    "unit": str(c2).strip(),
                    "qty": _num(c3),
                    "koef": _num(c4) if _num(c4) is not None else 1.0,
                    "rate": _num(c5),
                    "amount": _num(c6),
                    "basis": a_s if a_s and a_s not in ("-", "—", "–") else None,
                }
            )
    # profit lives only in the file-level params for this layout variant —
    # apply it where the block ladder stayed silent
    prof = file_params.get("печалба")
    for d in out:
        if d.charges.get("profit_pct") is None and prof is not None:
            d.charges["profit_pct"] = prof * 100
    return out


# ---------------------------------------------------------------------------
# layout 6 — roman-section single-analysis sheets (Анализи ВиК 57104117)
# ---------------------------------------------------------------------------


def parse_analysis_rows_roman(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """One analysis per sheet: 'АНАЛИЗ' col0 banner, next col0-letter row =
    work name, '1 м3' qty+unit row; sections 'I'/'II'/'III' col0 +
    'ТРУД'/'МЕХАНИЗАЦИЯ'/'МАТЕРИАЛИ' col1; resources name col1, unit col2,
    qty col3, rate col4, amount col5; 'ДОП.РАЗХОДИ' rows carry pct col4 +
    amount col5 ('доставно - складови'/'труд'/'м-ция'); 'Сума:' subtotal,
    'Печалба:' pct col4, 'ВСИЧКО ЕВРО БЕЗ ДДС' total — all col5."""
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    in_overhead = False

    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        c0, c1, c2, c3, c4, c5 = cells[:6]
        a_s = str(c0).strip() if c0 is not None else ""
        b_s = str(c1).strip() if c1 is not None else ""
        low_a, low_b = a_s.lower(), b_s.lower()

        if low_a == "анализ":
            cur = PrecedentDraft(name="")
            out.append(cur)
            section, in_overhead = "other", False
            continue
        if cur is None:
            continue
        if not cur.name and a_s and re.search(r"[A-Za-zА-Яа-я]", a_s) and not low_a.startswith("анализ"):
            cur.name = a_s
            continue
        if re.match(r"^\d+\s*\S*$", a_s) and not b_s and not cur.unit and cur.name:
            cur.unit = a_s.split(maxsplit=1)[-1]  # '1 м3' → unit м3
            continue
        if low_b in _CLASS_BG and not cur.name:
            cur.name = a_s
        if low_b in _CLASS_BG:
            section = _CLASS_BG[low_b]
            in_overhead = False
            continue
        if low_b.startswith("доп.разходи") or low_b == "доп.разходи":
            in_overhead = True
            continue
        if low_b.startswith("доставно") and "складов" in low_b:
            cur.charges.setdefault("materials", {})["delivery_pct"] = _pct(c4)
            continue
        if in_overhead and low_b.rstrip() in ("труд", "м-ция", "механизация", "материали"):
            g = low_b.rstrip()
            cls = "machinery" if g.startswith("м") and "тял" not in g else _CLASS_BG.get(g, g)
            if g == "м-ция":
                cls = "machinery"
            cur.charges.setdefault(cls, {})["overhead_pct"] = _pct(c4)
            continue
        if low_b.startswith("доп.р-ди") or low_b.startswith("доп.р."):
            cur.charges["stated_overhead_total"] = _num(c5)
            continue
        if low_b.startswith("сума"):
            cur.charges["stated_subtotal"] = _num(c5)
            continue
        if low_b.startswith("печалба"):
            cur.charges["profit_pct"] = _pct(c4)
            continue
        if low_b.startswith("всичко"):
            cur.total = _dec(c5)
            continue
        if b_s and _dec(c3) is not None and _dec(c4) is not None:
            cur.resources.append(
                {
                    "cls": "overhead" if in_overhead else section,
                    "name": b_s,
                    "unit": str(c2 or "").strip(),
                    "qty": _num(c3),
                    "koef": 1.0,
                    "rate": _num(c4),
                    "amount": _num(c5),
                    "basis": a_s or None,
                }
            )
    return out


# ---------------------------------------------------------------------------
# layout 7 — 'АНАЛИЗ № N' col0 single-analysis sheets (Суворово)
# ---------------------------------------------------------------------------


def parse_analysis_rows_suvorovo(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """'АНАЛИЗ № N' col0 banner; work name = next col0-letter row;
    'за <unit>' in a trailing cell; sections 'I. Труд'/'II. Механизация'
    col0; resources name col0, unit col1, qty col2, rate col3, koef col4,
    amount col5; 'Допълнителни разходи в…' inline charge rows (pct col2,
    amount col5); 'ОБЩО:' subtotal, 'ПЕЧАЛБА:' pct col2, 'ВСИЧКО:' total."""
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"

    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        c0, c1, c2, c3, c4, c5 = cells[:6]
        a_s = str(c0).strip() if c0 is not None else ""
        low_a = a_s.lower()

        if low_a.startswith("анализ"):
            cur = PrecedentDraft(name="")
            out.append(cur)
            section = "other"
            continue
        if cur is None:
            continue
        for v in cells:
            if isinstance(v, str) and v.strip().startswith("за "):
                cur.unit = v.strip()[3:].strip()
        if not cur.name and a_s and re.search(r"[A-Za-zА-Яа-я]", a_s) and not low_a.startswith(("анализ", "за ")):
            cur.name = a_s
            continue
        if low_a in ("вид на разхода",):
            continue
        msec = re.match(r"^[ivx]+\.\s*(.+)$", low_a)
        if msec:
            cls = _CLASS_BG.get(msec.group(1).strip(), "other")
            section = cls
            continue
        if low_a.startswith("допълнителни разходи"):
            mm = re.search(r"в\s*([а-я]+)", low_a)
            g = mm.group(1) if mm else "other"
            cls = _CLASS_BG.get(g, g)
            cur.charges.setdefault(cls, {})["overhead_pct"] = _pct(c2)
            continue
        if low_a.startswith("общо"):
            cur.charges["stated_subtotal"] = _num(c5)
            continue
        if low_a.startswith("печалба"):
            cur.charges["profit_pct"] = _pct(c2)
            continue
        if low_a.startswith("всичко"):
            cur.total = _dec(c5)
            continue
        if a_s and c1 is not None and _dec(c2) is not None and _dec(c3) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": a_s,
                    "unit": str(c1).strip(),
                    "qty": _num(c2),
                    "koef": _num(c4) if _num(c4) is not None else 1.0,
                    "rate": _num(c3),
                    "amount": _num(c5),
                }
            )
    return [d for d in out if d.name]


# ---------------------------------------------------------------------------
# layout 4c — 'Анализ поз.N' single-position sheets (May-2026 АОП cluster)
# ---------------------------------------------------------------------------
#
# 'Анализ № | N' banner sits in col1/2; the next row is 'шифър | <name> |
# … | ед. мярка | <unit>' ('фа' in the шифър cell = фирмен анализ —
# evidence, not a library jifwr). Sections are roman-prefixed class
# names ('I . Труд', 'II.Механизация') at c0 or c1. Resource rows carry
# an index at c1 then name c2, unit c3, qty c4, koef c5, rate c6,
# amount c7+ (last numeric wins - merged cells shift). Ladder:
# 'Сума' class subtotal, 'Допълнителни разходи' (fraction form 0.9=90%),
# 'Всичко <клас>', 'Сбор', 'Печалба % :' fraction, 'Обща цена' total.
# Signature tail ('Изпълнител:', 'подпис и печат') ends the block.


def parse_analysis_rows_poz(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    want_name = False

    for r in rows:
        cells = list(r) + [None] * (9 - len(r))
        texts = [
            str(v).strip() if v is not None else "" for v in cells
        ]
        nums = [_num(v) for v in cells]
        last_num = next(
            (nums[i] for i in range(len(cells) - 1, 1, -1) if nums[i] is not None),
            None,
        )
        joined = " ".join(t for t in texts if t).lower()

        m = re.match(r"^анализ\s*(№|no|поз)", " ".join(texts[1:4]).strip().lower())
        if m and (cur is None or cur.resources):
            cur = PrecedentDraft(name="")
            out.append(cur)
            want_name = True
            continue
        if cur is None:
            continue
        if want_name is True:
            # 'шифър | Наименование на работа | … | ед. мярка' is the
            # column header; the NEXT row carries the data: code c1,
            # name c2, unit trailing after 'ед. мярка'.
            if any(t.lower() == "шифър" for t in texts[:4]):
                want_name = "datarow"
                continue
            # form B: 'АНАЛИЗ №' → '26.119-1 <name>' ref+name rows →
            # 'МЯРКА <unit>' → 'наименование|мярка|р.н.|…' labels row.
            if texts[1].lower().startswith(("наименование", "име")):
                want_name = False
                continue
            mm = re.match(r"^(?:ед\.?\s*)?мярка\s+(\S+)\s*$", joined)
            if mm:
                cur.unit = mm.group(1)
                continue
            if texts[1].lower() == "мярка" and texts[2]:
                cur.unit = texts[2]
                continue
            if joined in _CLASS_BG or re.match(r"^[ivx]+\s*\.\s*", joined):
                want_name = False  # class section reached - fall through
            elif any(texts):
                # '26.119-1 Пътни и …' — leading ref is evidence, the
                # remaining words are name text
                t1 = texts[1] or texts[0]
                mref = (
                    re.match(r"^(\d[\d.]*\d+-\d+|сек\S*|\d{6,})\s+(.+)$", t1)
                    if t1
                    else None
                )
                if mref:
                    cur.charges["norm_ref"] = mref.group(1)
                    t1 = mref.group(2)
                if t1 and re.search(r"[A-Za-zА-Яа-я]", t1):
                    cur.name = (cur.name + " " + t1).strip()
                extra = " ".join(
                    t for t in texts[2:6] if re.search(r"[A-Za-zА-Яа-я]", t)
                )
                if extra:
                    cur.name = (cur.name + " " + extra).strip()
                continue
        if want_name == "datarow":
            if not any(texts):
                continue
            code, name = texts[1], next(
                (t for t in texts[2:6] if re.search(r"[A-Za-zА-Яа-я]", t)),
                "",
            )
            if not name:
                continue
            cur.name = name
            if code and code != name:
                cur.charges["norm_ref"] = code
            for i, t in enumerate(texts):
                if t.lower().startswith("ед") and i + 1 < len(texts):
                    if texts[i + 1].strip():
                        cur.unit = texts[i + 1].strip()
            if cur.unit is None:
                tail = [t for t in texts[3:] if t]
                if tail:
                    cur.unit = tail[-1]
            want_name = False
            continue
        if joined.startswith(("изпълнител", "подпис", "(подпис")):
            cur = None  # signature tail ends the analysis block
            continue
        if joined in _CLASS_BG:
            section = _CLASS_BG[joined]
            continue
        msec = re.match(r"^[ivx]+\s*\.\s*(.+?)\s*$", joined)
        if msec:
            cls = _CLASS_BG.get(msec.group(1).strip().rstrip(":"), "other")
            if cls != "other":
                section = cls
                continue
        if joined.startswith("сума"):
            continue  # per-class subtotal - the 'Всичко' row carries it
        if joined.startswith("допълнителни разходи") or joined.startswith("доставно"):
            frac = next(
                (n for n in nums if n is not None and 0 < n < 5), None
            )
            cls = (
                "materials"
                if joined.startswith("доставно")
                else section
            )
            cur.charges.setdefault(cls, {})[
                "delivery_pct" if cls == "materials" else "overhead_pct"
            ] = (frac or 0) * 100 if frac is not None and frac <= 1 else frac
            continue
        if joined.startswith("всичко"):
            continue  # class rollup, evidence only
        if joined.startswith("сбор"):
            cur.charges["stated_subtotal"] = last_num
            continue
        if joined.startswith("печалба"):
            frac = next(
                (n for n in nums if n is not None and 0 < n < 1), None
            )
            cur.charges["profit_pct"] = (
                frac * 100 if frac is not None else _pct(last_num)
            )
            continue
        if joined.startswith(("обща цена", "общо", "крайна цена", "единична цена")):
            cur.total = _dec(last_num)
            continue
        # resource row — form A indexed '1|name|unit|qty|koef|rate|amt'
        # (c1…c7), form B bare 'name|unit|qty|koef|rate|amt' (c1…c6).
        base = (
            2
            if _num(texts[1]) is not None and re.search(r"[A-Za-zА-Яа-я]", texts[2] or "")
            else 1
        )
        name = texts[base] if len(texts) > base else ""
        if name and re.search(r"[A-Za-zА-Яа-я]", name) and not name.lower().startswith(
            ("наименование", "мярка", "шифър", "ед.")
        ):
            q, k, rt = nums[base + 2], nums[base + 3], nums[base + 4]
            if q is not None and (rt is not None or last_num is not None):
                cur.resources.append(
                    {
                        "cls": section,
                        "name": name,
                        "unit": texts[base + 1] if len(texts) > base + 1 else None,
                        "qty": q,
                        "koef": k if k is not None else 1.0,
                        "rate": rt,
                        "amount": last_num,
                    }
                )
    return [d for d in out if d.name]


# ---------------------------------------------------------------------------
# layout 4d — 'Анализи поз.N' paired grid (ном.|ном.ном.|№|име|мярка|р.н.)
# ---------------------------------------------------------------------------
#
# The КНЯЗ БОРИС / paired-bill family: each analysis header is
# 'N.<n> | <СЕК ref or jifwr> | <№> | <name> | <unit> | <bill qty>'.
# A 'ном.' column-header row and 'I. РЕМОНТНИ…' section titles decorate
# the grid (skipped). Class labels and charges sit in c3:
# 'МЕХАНИЗАЦИЯ :'/'ТРУД :'/'МАТЕРИАЛИ :' sections, 'доп.разходи
# механ|труд <pct>' overhead rows, ladder 'всичко преки' → 'печалба
# (%) <pct>' → 'ОБЩА ЦЕНА :'. Resource rows: index c0, name c3,
# unit c4, qty(р.н.) c5, rate c6, amount(ДСР) c7, koef c8. Some
# submissions ship uncached formulas — totals blank; those stay
# evidence-only (recipe_complete needs a stated total).

_KCC_CLASS = {
    "труд": "labor",
    "механизация": "machinery",
    "материали": "materials",
    "материал": "materials",
    "услуги": "services",
    "транспорт": "transport",
    "комплекти": "assembly",
}


def _kcc_name_col(rows: Iterable[Sequence[Any]]) -> int:
    """Locate the name column on this file's 'N.<n>' header rows.

    КНЯЗ БОРИС ships 'N.x | ref | № | name | unit | …' (name c3); the
    ЕД ЦЕНИ family drops the № column - 'N.x | ref | name | unit | …'
    (name c2). The long alphabetic cell between c2/c3 is the name.
    """
    for r in rows:
        cells = list(r) + [None] * (4 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells[:4]]
        if re.match(r"^n\.\d+(\.\d+)*$", texts[0].lower()) and (texts[2] or texts[3]):
            t2, t3 = texts[2], texts[3]
            if t3 and re.search(r"[A-Za-zА-Яа-я]", t3) and (
                not t2
                or not re.search(r"[A-Za-zА-Яа-я]", t2)
                or len(t3) >= len(t2)
            ):
                return 3
            if t2 and re.search(r"[A-Za-zА-Яа-я]", t2):
                return 2
            return 3
    return 3


def parse_analysis_rows_kcc(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    material = list(rows)
    nc = _kcc_name_col(material)
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    overhead = False

    for r in material:
        cells = list(r) + [None] * (9 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells[:9]]
        nums = [_dec(c) for c in cells[:9]]
        low3 = texts[nc].lower().rstrip(":").strip()

        # analysis header: 'N.<n>' at c0, ref c1, name at nc, unit nc+1
        if re.match(r"^n\.\d+(\.\d+)*$", texts[0].lower()) and texts[nc]:
            name = texts[nc]
            if not re.search(r"[A-Za-zА-Яа-я]", name) or name.lower().startswith(
                ("наименование", "име", "мярка")
            ):
                continue
            cur = PrecedentDraft(name=name, unit=texts[nc + 1])
            ref = texts[1]
            if ref:
                if re.match(r"^сек", ref.lower()):
                    cur.charges["norm_ref"] = ref
                elif re.fullmatch(r"\d{6,}", ref):
                    cur.jifwr = ref
                else:
                    cur.charges["norm_ref"] = ref
            if nums[nc + 2] is not None:
                cur.charges["bill_qty"] = float(nums[nc + 2])
            out.append(cur)
            section = "other"
            overhead = False
            continue
        if cur is None:
            continue

        if low3 in _KCC_CLASS:
            section = _KCC_CLASS[low3]
            overhead = False
            continue
        if low3.startswith("доп.разходи") and nums[nc + 3] is None and nums[nc + 2] is None:
            overhead = True
            continue
        # 'доп.разходи механизация 30' / 'доп.разходи труд 100' — pct rides
        # the rate col; 'доп.р.труд (%) | % | pct | base | | amt' — pct
        # rides the р.н. col
        if re.match(r"^доп\.?\s*р", texts[nc].lower()) and (
            nums[nc + 3] is not None or texts[nc + 1].strip() == "%"
        ):
            pct = nums[nc + 2] if texts[nc + 1].strip() == "%" else nums[nc + 3]
            word = texts[nc].lower()
            cls = (
                "machinery"
                if "механ" in word
                else "labor"
                if "труд" in word
                else "materials"
                if "матер" in word
                else section
            )
            cur.charges.setdefault(cls, {})["overhead_pct"] = pct * (
                100 if pct <= 1 else 1
            )
            continue
        if low3.startswith("всичко преки"):
            cur.direct_total = _dec(nums[nc + 3]) or _dec(nums[nc + 4])
            continue
        if low3.startswith("печалба"):
            p = nums[nc + 2] if texts[nc + 1].strip() == "%" else (
                nums[nc + 3] if nums[nc + 3] is not None else nums[nc + 2]
            )
            if p is not None:
                cur.charges["profit_pct"] = p * (100 if p <= 1 else 1)
            continue
        if low3.startswith(("всичко", "сбор", "обща цена преди")):
            continue  # intermediate rollups - evidence only
        if low3.startswith(("обща цена", "общо", "крайна цена")):
            v = nums[nc + 3] if nums[nc + 3] is not None else nums[nc + 4]
            cur.total = _dec(v)
            continue

        # resource row: index c0, name nc, unit nc+1, qty nc+2, rate nc+3,
        # amount nc+4, koef nc+5
        if (
            texts[nc]
            and re.search(r"[A-Za-zА-Яа-я]", texts[nc])
            and nums[nc + 2] is not None
            and nums[nc + 3] is not None
            and not texts[nc].lower().startswith(
                ("наименование", "име", "доп.", "всичко", "печалба", "общ")
            )
        ):
            cur.resources.append(
                {
                    "cls": "overhead" if overhead else section,
                    "name": texts[nc],
                    "unit": texts[nc + 1] or None,
                    "qty": float(nums[nc + 2]),
                    "koef": float(nums[nc + 5]) if nums[nc + 5] is not None else 1.0,
                    "rate": float(nums[nc + 3]),
                    "amount": float(nums[nc + 4]) if nums[nc + 4] is not None else None,
                }
            )
    return [d for d in out if d.name]


# ---------------------------------------------------------------------------
# layout 4e — 'Анализни цени' grid (ном.|име|мярка|р.н.|цена|коеф.|СУМА)
# ---------------------------------------------------------------------------
#
# Big multi-sheet tender grids (the 56348325 КЛОН family): header
# 'N.<n> | <name> | <unit>' (no ref column), class captions
# 'МАТЕРИАЛИ:'/'МЕХАНИЗАЦИЯ:'/'ТРУД:' at c1, resources
# 'idx | name | unit | р.н.(qty) | цена(rate) | коеф | СУМА(amt)' at
# c0…c6, class sums 'ОБЩО <клас>', charge block 'ДОП.РАЗХОДИ' →
# 'ДОП.Р.<клас> (%) | % | pct | base | | amt' and ladder
# 'ОБЩО ДОПЪЛНИТЕЛНИ РАЗХОДИ' → 'ОБЩО РАЗХОДИ' (subtotal) →
# 'ПЕЧАЛБА % | pct | base | | amt' → 'ОБЩО ЕВРО' (total).


# ---------------------------------------------------------------------------
# layout 'analizn' — 'Анализ N | <name> … | <unit>' grid (АНАЛИЗИ.doc
# exports): column header 'Ред | Ресурс / разход | Мярка | Разходна норма
# / % | Ед. цена / база | Стойност'; class captions at c0 ('ТРУД', no
# colon); resources 'ред | име | мярка | норма(qty) | цена(rate) |
# стойност(amt)' at c0…c5; charges 'N | Допълнителни разходи <клас> | % |
# pct | база | сума'; ladder 'Всичко <клас>' (class subtotal, skipped),
# 'Общо допълнителни разходи', 'ОБЩА ЦЕНА' (total at c5).
# ---------------------------------------------------------------------------


def parse_analysis_rows_analizn(
    rows: Iterable[Sequence[Any]],
) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    overhead = False
    for r in rows:
        cells = list(r) + [None] * (7 - len(r))
        a_s = str(cells[0]).strip() if cells[0] is not None else ""
        b_s = str(cells[1]).strip() if cells[1] is not None else ""
        nums = [_dec(c) for c in cells[:7]]
        low_a = a_s.lower().rstrip(":").strip()
        low_b = b_s.lower().rstrip(":").strip()

        if (
            re.match(r"^анализ\s*\d+", low_a)
            and b_s
            and re.search(r"[A-Za-zА-Яа-я]", b_s)
        ):
            cur = PrecedentDraft(
                name=b_s,
                unit=(str(cells[4]).strip() if cells[4] is not None else "")
                or None,
            )
            out.append(cur)
            section = "other"
            overhead = False
            continue
        if cur is None:
            continue
        if low_a in _CLASS_BG:
            section = _CLASS_BG[low_a]
            overhead = False
            continue
        if low_a.startswith(("допълнителни разходи", "доп. разходи", "доп.разходи")):
            overhead = True
            continue
        if low_b.startswith(
            ("допълнителни разходи", "доставно", "доп.р", "доп ")
        ):
            g = re.search(
                r"(механизац\w*|мех\b|материал\w*|услуг\w*|труд\w*|транспорт\w*|складов\w*)",
                low_b,
            )
            g = g.group(1) if g else "other"
            cls = (
                "machinery"
                if g.startswith("мех")
                else "materials"
                if g.startswith(("матер", "складов"))
                else _CLASS_BG.get(g, g)
            )
            if nums[3] is not None:
                cur.charges.setdefault(cls, {})["overhead_pct"] = float(
                    nums[3]
                ) * (100 if nums[3] <= 1 else 1)
            continue
        if low_b.startswith("печалба"):
            if nums[3] is not None:
                cur.charges["profit_pct"] = float(nums[3]) * (
                    100 if nums[3] <= 1 else 1
                )
            continue
        if low_a.startswith("всичко"):
            continue  # class subtotals - evidence only
        if low_a.startswith("общо доп"):
            cur.charges["stated_overhead_total"] = (
                float(nums[5]) if nums[5] is not None else None
            )
            continue
        if low_a.startswith(("обща цена", "общо", "крайна цена")):
            cur.total = _dec(nums[5] if nums[5] is not None else nums[6])
            continue
        if low_b.startswith("ресурс") or low_a in ("ред", "ном."):
            continue  # column header
        if (
            b_s
            and re.search(r"[A-Za-zА-Яа-я]", b_s)
            and nums[3] is not None
            and nums[4] is not None
        ):
            cur.resources.append(
                {
                    "cls": "overhead" if overhead else section,
                    "name": b_s,
                    "unit": str(cells[2]).strip() if cells[2] is not None else None,
                    "qty": float(nums[3]),
                    "koef": 1.0,
                    "rate": float(nums[4]),
                    "amount": float(nums[5]) if nums[5] is not None else None,
                }
            )
    return [d for d in out if d.name]


def parse_analysis_rows_kcc2(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    want_name = False

    for r in rows:
        cells = list(r) + [None] * (7 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells[:7]]
        nums = [_num(c) for c in cells[:7]]
        low0 = texts[0].lower().rstrip(":").strip()
        low1 = texts[1].lower().rstrip(":").strip()

        # 'АНАЛИЗ - <title>' / 'АНАЛИЗ № N' preamble opens a work block;
        # the name rides the next alpha row, the unit a 'за 1 <unit>' line.
        ma = re.match(r"^анализи?\s*[-–—№]?\s*(.*)$", low0)
        if ma and (low0.startswith("анализ")):
            cur = PrecedentDraft(
                name=re.sub(r"^[№\-–—\d.\s]+", "", ma.group(1)).strip(),
                unit=None,
            )
            out.append(cur)
            section = "other"
            want_name = True
            continue
        if cur is not None and want_name:
            mz = re.match(r"^за\s+\d+(?:[.,]\d+)?\s*(\S.*)$", texts[0].lower())
            if mz:
                cur.unit = cur.unit or mz.group(1).strip() or None
                continue
            if texts[0] and re.search(r"[A-Za-zА-Яа-я]", texts[0]) and nums[0] is None:
                if re.match(r"^(подобект|обект|етап|участък|„|«|n\.)", low0) or texts[
                    0
                ].lower() in ("ном.", "ресурс", "име"):
                    pass  # structural captions, not names
                else:
                    # An explicit name row outranks post-dash title text.
                    cur.name = texts[0]
                    want_name = False
                    continue
        if re.match(r"^n\.\d+(\.\d+)*$", texts[0].lower()) and re.search(
            r"[A-Za-zА-Яа-я]", texts[1]
        ):
            cur = PrecedentDraft(name=texts[1], unit=texts[2])
            out.append(cur)
            section = "other"
            want_name = False
            continue
        # 'Единична цена за м2'-style position row: numeric index, name,
        # unit, bill qty - but no rate/koef/amount, so not a resource.
        if (
            nums[0] is not None
            and texts[1]
            and re.search(r"[A-Za-zА-Яа-я]", texts[1])
            and texts[2]
            and nums[4] is None
            and nums[6] is None
            and nums[3] is not None
        ):
            cur = PrecedentDraft(name=texts[1], unit=texts[2])
            out.append(cur)
            section = "other"
            want_name = False
            continue
        if cur is None:
            continue
        if re.match(r"^(подобект|обект|етап|участък)", low0):
            continue
        # 'за 1 <unit>' may arrive after the name - it only carries the unit
        mz2 = re.match(r"^за\s+\d+(?:[.,]\d+)?\s*(\S.*)$", low0)
        if mz2:
            cur.unit = cur.unit or mz2.group(1).strip() or None
            continue
        if texts[0].lower() == "ном." or low1 in ("име", "доп.разходи"):
            continue
        if low1 in _KCC_CLASS:
            section = _KCC_CLASS[low1]
            continue
        if low1.startswith("доп.р"):
            mm = re.search(
                r"(механизац\w*|мех\b|материал\w*|услуг\w*|труд\w*|транспорт\w*)",
                low1,
            )
            g = mm.group(1) if mm else "other"
            cls = "machinery" if g.startswith("мех") else _CLASS_BG.get(g, g)
            pct = nums[3] if nums[3] is not None else nums[4]
            if pct is not None:
                cur.charges.setdefault(cls, {})["overhead_pct"] = pct * (
                    100 if pct <= 1 else 1
                )
            if nums[6] is not None:
                cur.charges.setdefault(cls, {})["amount"] = nums[6]
            continue
        if low1.startswith("печалба"):
            p = nums[3] if nums[3] is not None else nums[4]
            if p is not None:
                cur.charges["profit_pct"] = p * (100 if p <= 1 else 1)
            if nums[6] is not None:
                cur.charges["profit_amount"] = nums[6]
            continue
        if low1.startswith("общо допълнителни") or low1.startswith("общо доп"):
            cur.charges["stated_overhead_total"] = nums[6]
            continue
        if low1.startswith("общо разходи"):
            cur.charges["stated_subtotal"] = nums[6]
            continue
        if re.match(r"^общо\b.*\b(евро|eur)\b", low1) or low1 == "общо":
            v = _dec(nums[6])
            if v is not None:
                cur.total = v
            continue
        if low1.startswith("общо"):
            continue  # 'ОБЩО МАТЕРИАЛИ' class sums - evidence only
        if low1.startswith(("всичко преки", "преки")):
            v = _dec(nums[6])
            if v is not None:
                cur.direct_total = v
            continue
        if low1.startswith("доставно"):
            cur.charges["delivery"] = {
                "overhead_pct": nums[3],
                "amount": _dec(nums[6]),
            }
            continue
        if cur is not None and not cur.jifwr and re.match(
            r"^шифър\s*:?\s*(\d{4,})", low0
        ):
            cur.jifwr = re.match(r"^шифър\s*:?\s*(\d{4,})", low0).group(1)
            continue

        # resource: index c0, name c1, unit c2, qty c3, rate c4, koef c5,
        # amount c6
        if (
            texts[1]
            and re.search(r"[A-Za-zА-Яа-я]", texts[1])
            and nums[3] is not None
            and nums[4] is not None
        ):
            cur.resources.append(
                {
                    "cls": section,
                    "name": texts[1],
                    "unit": texts[2] or None,
                    "qty": float(nums[3]),
                    "koef": float(nums[5]) if nums[5] is not None else 1.0,
                    "rate": float(nums[4]),
                    "amount": float(nums[6]) if nums[6] is not None else None,
                }
            )
    return [d for d in out if d.name]


# ---------------------------------------------------------------------------
# layout — ВОЛФБАУ grid (Босна/Слатина xls, same shape prints to PDF):
# 'АНАЛИЗ № N' → name row → 'фирмена норма'/'СЕК <ref> за 1 <unit>' →
# roman sections 'І.Труд' (Cyrillic iota) → resources
# 'name | unit | qty | х | rate | | amount' → '% допълнит.р-ди' charges
# with the percent embedded in the label → bare amount cells are running
# section sums → 'Сбор:' subtotal → 'N% печалба' → 'Всичко:' total.
# ---------------------------------------------------------------------------

_VOLF_ROMAN_SEC = re.compile(
    r"^\s*[iі]+\s*[.\s]\s*(труд|механизац\w*|материал\w*|услуги|транспорт|комплекти)",
    re.IGNORECASE,
)
_VOLF_PCT_LBL = re.compile(
    r"^(\d+(?:[.,]\d+)?)\s*%\s*(доп\w*\.?\s*р\w*|печалба)", re.IGNORECASE
)


def _volf_resource(texts: list[str], nums: list, section: str) -> dict | None:
    """'name unit qty х rate … amount' — the х is a literal separator."""
    xi = next((i for i, t in enumerate(texts) if t.lower() in ("х", "x", "×")), -1)
    if xi < 0:
        return None
    before = [n for n in nums[:xi] if n is not None]
    after = [n for n in nums[xi:] if n is not None]
    if not before or len(after) < 2:
        return None
    name = next((t for t in texts if re.search(r"[A-Za-zА-Яа-я]", t)), "")
    unit = texts[1] if len(texts) > 1 else ""
    return {
        "cls": section,
        "name": name,
        "unit": unit or None,
        "qty": float(before[-1]),
        "koef": 1.0,
        "rate": float(after[0]),
        "amount": float(after[-1]),
    }


def parse_analysis_rows_volf(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    want_name = False

    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells]
        nums = [_num(c) for c in cells]
        last_num = next(
            (n for n in reversed(nums) if n is not None), None
        )
        low0 = texts[0].lower().rstrip(":").strip()

        if re.match(r"^анализ\s*(№|no|поз)", low0):
            cur = PrecedentDraft(name="")
            out.append(cur)
            section = "other"
            want_name = True
            continue
        if cur is None:
            continue

        ms = _VOLF_ROMAN_SEC.match(low0)
        if ms:
            section = _KCC_CLASS.get(ms.group(1).rstrip("и"), "other") or "other"
            want_name = False
            continue

        if want_name:
            if re.match(r"^(фирмен|сек\b|\d[\d.]*-\d+)", low0):
                mz = re.search(r"за\s+\d+(?:[.,]\d+)?\s+(\S+)", low0)
                if mz:
                    cur.unit = cur.unit or mz.group(1)
                cur.charges.setdefault("norm_ref", texts[0].strip())
                continue
            if texts[0] and re.search(r"[A-Za-zА-Яа-я]", texts[0]) and nums[0] is None:
                mz = re.search(r"за\s+\d+(?:[.,]\d+)?\s+(\S+)", texts[0].lower())
                if mz:
                    cur.unit = cur.unit or mz.group(1)
                    cur.name = (cur.name + " " + texts[0][: mz.start()]).strip()
                else:
                    cur.name = (cur.name + " " + texts[0]).strip()
                continue
            want_name = False

        mc = _VOLF_PCT_LBL.match(low0)
        if mc:
            pct = float(mc.group(1).replace(",", "."))
            what = "profit" if mc.group(2).lower().startswith("печ") else section
            if what == "profit":
                cur.charges["profit_pct"] = pct
                if last_num is not None:
                    cur.charges["profit_amount"] = last_num
            else:
                c = cur.charges.setdefault(what, {})
                c["overhead_pct"] = pct
                if last_num is not None:
                    c["amount"] = last_num
            continue
        if low0.startswith(("допълнит", "доп.р")):
            c = cur.charges.setdefault(section, {})
            if last_num is not None:
                c["amount"] = last_num
            continue
        if low0.startswith("сбор"):
            if last_num is not None:
                cur.charges["stated_subtotal"] = last_num
            continue
        if low0.startswith("всичко"):
            cur.total = _dec(last_num)
            continue

        res = _volf_resource(texts, nums, section)
        if res and res["name"]:
            cur.resources.append(res)
    return [d for d in out if d.name or d.resources]




# ---------------------------------------------------------------------------
# layout — 'АНАЛИЗНА ЦЕНА' family (Анализи_7.x): banner → 'І.<group>' →
# 'N|<work name>' → 'единична мярка: <unit>' → sections 'I . ТРУД'/
# 'II .МАТЕРИАЛИ'/'III. МЕХАНИЗАЦИЯ' each carrying its OWN label row
# ('№|…|ЕД. М|РАЗХОДНА НОРМА|ЦЕНА ЗА ЕД.|КОЕФ.|СТОЙНОСТ' — mech puts
# КОЕФ. before РАЗХОДНА НОРМА, so columns map from labels, not position).
# Per-section 'СУМА'/'ДОПЪЛН. РАЗХОДИ - <pct>'/'ВСИЧКО', then
# 'ВСИЧКИ I+II+III' → 'ПЕЧАЛБА-%' → 'ЕД.ЦЕНА:'.
# ---------------------------------------------------------------------------

_ACENA_SEC = re.compile(
    r"^\s*[ivxі]+\s*[.\s]\s*(труд|механизац\w*|материал\w*|услуги|транспорт|комплекти)\s*:?\s*$",
    re.IGNORECASE,
)


def _acena_colmap(texts: list[str]) -> dict[str, int] | None:
    """Build a column map from a section label row ('№|име|…')."""
    if not any(t.strip() in ("№", "no", "n") for t in texts[:1]):
        return None
    m: dict[str, int] = {}
    for i, t in enumerate(texts):
        v = t.lower().rstrip(":.").strip()
        if v.startswith(("наимен", "работник", "видове", "вид ", "ресурс")):
            m.setdefault("name", i)
        elif v in ("ед. м", "ед.м", "мярка", "ед"):
            m["unit"] = i
        elif v.startswith(("норма време", "разходна норма", "в.н", "р.н", "количество")):
            m["qty"] = i
        elif v.startswith(("часова ставка", "цена за ед", "цена за мс", "ед. цена", "цена")):
            m["rate"] = i
        elif v.startswith(("коеф", "коеф")):
            m["koef"] = i
        elif v.startswith(("стойност", "сума")):
            m["amount"] = i
    return m if "qty" in m and "rate" in m else None


def parse_analysis_rows_acena(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    colmap: dict[str, int] | None = None
    want_name = False
    after_group = False

    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells]
        nums = [_num(c) for c in cells]
        last_num = next((n for n in reversed(nums) if n is not None), None)
        low = [t.lower().rstrip(":").strip() for t in texts]
        joined = " ".join(t for t in low if t)

        if "анализна цена" in joined:
            cur = PrecedentDraft(name="")
            out.append(cur)
            section = "other"
            colmap = None
            want_name = True
            after_group = False
            continue
        if cur is None:
            continue

        # 'Позиция №N: «group»' / 'І.<group>' captions - skipped, but the
        # next numbered row carries the work name.
        if re.match(r"^(позиция\s*№|[iі]+\s*[.\s]\s*\S)", joined) and not _ACENA_SEC.match(
            low[1]
        ):
            after_group = True
            continue
        if want_name and nums[0] is not None and any(
            re.search(r"[A-Za-zА-Яа-я]", t) for t in texts[1:]
        ):
            cur.name = next(
                (t for t in texts[1:] if re.search(r"[A-Za-zА-Яа-я]", t)), ""
            )
            want_name = False
            continue
        if "единична мярка" in joined:
            mi = low.index(next(v for v in low if "единична мярка" in v))
            unit = next((texts[j] for j in range(mi + 1, len(texts)) if texts[j]), "")
            cur.unit = unit or cur.unit
            continue
        ms = _ACENA_SEC.match(low[1]) or _ACENA_SEC.match(low[0])
        if ms:
            section = _KCC_CLASS.get(ms.group(1).rstrip("и"), "other") or "other"
            colmap = None
            continue
        if low[0].strip(".:") in ("№", "no", "n"):
            colmap = _acena_colmap(texts)
            continue
        if cur.name is None:
            continue

        if "сума" in joined and not texts[0]:
            continue  # section sum
        if "допълн" in joined and "разход" in joined:
            vals = [(i, n) for i, n in enumerate(nums) if n is not None]
            if vals:
                c = cur.charges.setdefault(section, {})
                c["overhead_pct"] = vals[0][1] * (100 if vals[0][1] <= 1 else 1)
                if len(vals) > 1:
                    c["amount"] = vals[-1][1]
            continue
        if "всички" in joined:
            if last_num is not None:
                cur.charges["stated_subtotal"] = last_num
            continue
        if "печалба" in joined:
            vals = [(i, n) for i, n in enumerate(nums) if n is not None]
            if vals:
                cur.charges["profit_pct"] = vals[0][1] * (100 if vals[0][1] <= 1 else 1)
                if len(vals) > 1:
                    cur.charges["profit_amount"] = vals[-1][1]
            continue
        if "ед.цена" in joined or "ед. цена" in joined:
            cur.total = _dec(last_num)
            continue
        if "всичко" in joined:
            continue  # class subtotal

        if colmap and nums[0] is not None:
            name = texts[colmap.get("name", 1)]
            if not name or not re.search(r"[A-Za-zА-Яа-я]", name):
                continue
            qty = nums[colmap["qty"]]
            rate = nums[colmap["rate"]]
            if qty is None and rate is None:
                continue
            cur.resources.append(
                {
                    "cls": section,
                    "name": name,
                    "unit": texts[colmap["unit"]] if "unit" in colmap else ("ч.ч." if section == "labor" else None),
                    "qty": float(qty) if qty is not None else None,
                    "koef": float(nums[colmap["koef"]]) if "koef" in colmap and nums[colmap["koef"]] is not None else 1.0,
                    "rate": float(rate) if rate is not None else None,
                    "amount": float(nums[colmap["amount"]]) if "amount" in colmap and nums[colmap["amount"]] is not None else None,
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout — 'АНАЛИЗИ на ЦЕНИ' param-block family (БелиМел/Превала): a file-
# level charge block first ('Допълнителни разходи - труд|механизация',
# 'Доставно складови', 'Печалба', 'Часова Ставка' as fractions), then
# 'АНАЛИЗ № N' → name → 'Шифър [<ref>] за 1 <unit>' → 'ТРУД :'/
# 'МАТЕРИАЛИ:' sections → 'N name unit qty rate koef amount' resources →
# 'ВСИЧКО ПРЕКИ РАЗХОДИ' → 'доп.р-ди <cls> (%)' → 'ОБЩО ПРЕКИ и
# ДОПЪЛНИТЕЛНИ' → 'печалба (%)' → 'Обща цена :'.
# ---------------------------------------------------------------------------


def parse_analysis_rows_belimel(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    want_name = False
    params: dict[str, float] = {}

    def _seed_params(d: PrecedentDraft) -> None:
        for cls in ("labor", "machinery", "materials"):
            k = f"overhead_{cls}"
            if k in params:
                d.charges.setdefault(cls, {})["overhead_pct"] = params[k]
        if "dsr" in params:
            d.charges.setdefault("materials", {})["delivery_pct"] = params["dsr"]
        if "profit" in params:
            d.charges["profit_pct"] = params["profit"]

    for r in rows:
        cells = list(r) + [None] * (9 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells[:8]]
        nums = [_num(c) for c in cells[:8]]
        last_num = next((n for n in reversed(nums) if n is not None), None)
        low = [t.lower().rstrip(":").strip() for t in texts]
        low0, low1 = low[0], low[1]
        joined = " ".join(t for t in low if t)

        # file-level params, anywhere in the preamble
        if cur is None and (low0.startswith(("допълнителни", "доставно", "печалба"))):
            p = last_num
            if p is not None:
                pct = p * (100 if p <= 1 else 1)
                if "труд" in low0:
                    params["overhead_labor"] = pct
                elif "механизац" in low0:
                    params["overhead_machinery"] = pct
                elif "материал" in low0:
                    params["overhead_materials"] = pct
                elif "доставно" in low0:
                    params["dsr"] = pct
                elif "печалба" in low0:
                    params["profit"] = pct
            continue
        if cur is None and low0.startswith("часова ставка"):
            continue  # labor rate banner - evidence context only

        if re.match(r"^анализ\s*(№|no|поз)", low0):
            cur = PrecedentDraft(name="")
            _seed_params(cur)
            out.append(cur)
            section = "other"
            want_name = True
            continue
        if cur is None:
            continue

        ms = _VOLF_ROMAN_SEC.match(low0) or _VOLF_ROMAN_SEC.match(low1)
        if ms:
            section = _KCC_CLASS.get(ms.group(1).rstrip("и"), "other") or "other"
            want_name = False
            continue
        if low1 in _KCC_CLASS or low0 in _KCC_CLASS:
            section = _KCC_CLASS[low1] if low1 in _KCC_CLASS else _KCC_CLASS[low0]
            want_name = False
            continue

        if want_name:
            if re.match(r"^шифър", low0):
                mz = re.search(r"за\s+\d+(?:[.,]\d+)?\s+(\S+)", joined)
                if mz:
                    cur.unit = cur.unit or mz.group(1)
                if texts[1] and re.search(r"[A-Za-zА-Яа-я]", texts[1]) and not cur.name:
                    cur.name = texts[1]
                ref = re.sub(r"^шифър\s*", "", texts[0]).strip()
                if ref:
                    cur.charges.setdefault("norm_ref", ref)
                continue
            if low0 in _KCC_CLASS or low1 in _KCC_CLASS or any(
                w in joined
                for w in ("разходна норма", "доставно складови", "коефициент", "втн", "ном.")
            ):
                want_name = False
                continue
            if texts[0] and re.search(r"[A-Za-zА-Яа-я]", texts[0]) and nums[0] is None:
                cur.name = (cur.name + " " + texts[0]).strip()
                continue
            if any(texts):
                want_name = False  # a non-name row, not a blank spacer

        if "всичко преки" in joined or "всички преки" in joined:
            cur.charges["stated_direct"] = last_num
            continue
        if low0.startswith("доп") or low1.startswith("доп"):
            src = low0 if low0.startswith("доп") else low1
            mm = re.search(r"(труд|механизац\w*|материал\w*)", src)
            cls = _KCC_CLASS.get(mm.group(1), section) if mm else section
            c = cur.charges.setdefault(cls, {})
            vals = [n for n in nums if n is not None]
            if vals:
                c["overhead_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                c["amount"] = vals[-1]
            continue
        if "общо преки" in joined or ("преки" in joined and "допълнителни" in joined):
            if last_num is not None:
                cur.charges["stated_subtotal"] = last_num
            continue
        if low0.startswith("печалба") or low1.startswith("печалба"):
            vals = [n for n in nums if n is not None]
            if vals:
                cur.charges["profit_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                if len(vals) > 1:
                    cur.charges["profit_amount"] = vals[-1]
            continue
        if low0.startswith(("обща цена", "общо", "крайна цена")):
            cur.total = _dec(last_num)
            continue
        # wrapped colmap header lines - skip
        if any(w in joined for w in ("разходна норма", "доставно складови", "коефициент", "втн")):
            continue

        # 'N name unit qty rate [доставно] koef amount'
        if (
            nums[0] is not None
            and texts[1]
            and re.search(r"[A-Za-zА-Яа-я]", texts[1])
            and nums[3] is not None
            and nums[4] is not None
        ):
            tail = [n for n in nums[5:] if n is not None]
            cur.resources.append(
                {
                    "cls": section,
                    "name": texts[1],
                    "unit": texts[2] or None,
                    "qty": float(nums[3]),
                    "koef": float(nums[6]) if nums[6] is not None else 1.0,
                    "rate": float(nums[4]),
                    "amount": float(nums[7]) if nums[7] is not None else (float(tail[-1]) if len(tail) > 1 else None),
                }
            )
            continue
        # bare-number rows are running section sums - skip
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout — 'АНАЛИЗНИ ЦЕНИ' compact grid: 'АНАЛИЗ N.N — <name>' (or name on
# the next row), colmap 'Ресурс|Мярка|Норма|Ед. цена|Стойност', class
# captions 'Труд'/'Материали'…, resources 'name unit qty rate amount'.
# ---------------------------------------------------------------------------


def parse_analysis_rows_anacomp(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"

    for r in rows:
        cells = list(r) + [None] * (7 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells]
        nums = [_num(c) for c in cells]
        low0 = texts[0].lower().rstrip(":").strip()
        last_num = next((n for n in reversed(nums) if n is not None), None)

        ma = re.match(r"^анализ\s+(\d+(?:\.\d+)*)(?:\s+\d+)?\s*(?:[—–-]\s*(.*))?$", low0)
        if ma:
            nm = ""
            if len(texts) > 1 and texts[1]:
                nm = texts[1]
            mnm = re.match(
                r"^анализ\s+\d+(?:\.\d+)*(?:\s+\d+)?\s*[—–-]\s*(.+)$",
                texts[0],
                re.IGNORECASE,
            )
            if mnm:
                nm = mnm.group(1).strip()
            cur = PrecedentDraft(name=nm)
            out.append(cur)
            section = "other"
            continue
        if cur is None:
            continue
        if not cur.name and texts[0] and re.search(r"[A-Za-zА-Яа-я]", texts[0]) and nums[0] is None:
            cur.name = texts[0]
            continue
        if low0 in ("ресурс", "наименование"):
            continue
        if low0 in _KCC_CLASS:
            section = _KCC_CLASS[low0]
            continue
        if low0.startswith(("доп", "доставно")):
            vals = [n for n in nums if n is not None]
            c = cur.charges.setdefault(section, {})
            if vals:
                c["amount"] = vals[-1]
            continue
        if low0.startswith(("обща цена", "общо", "крайна цена", "единична цена", "всичко")):
            if last_num is not None:
                cur.total = _dec(last_num)
            continue
        if low0.startswith("печалба"):
            vals = [n for n in nums if n is not None]
            if vals:
                cur.charges["profit_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                if len(vals) > 1:
                    cur.charges["profit_amount"] = vals[-1]
            continue
        # resource: name|unit|qty|rate|amount  (no index col)
        if (
            texts[0]
            and re.search(r"[A-Za-zА-Яа-я]", texts[0])
            and nums[0] is None
            and nums[2] is not None
            and nums[3] is not None
        ):
            cur.resources.append(
                {
                    "cls": section,
                    "name": texts[0],
                    "unit": texts[1] or None,
                    "qty": float(nums[2]),
                    "koef": 1.0,
                    "rate": float(nums[3]),
                    "amount": float(nums[4]) if nums[4] is not None else None,
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout — 'АНАЛИЗНИ ЦЕНИ ПО ВИДОВЕ РАБОТИ' (Добротица family): position
# 'N | name | | unit | qty', colmap 'р.н.|ед.цена|коеф|ст-ст', sections
# 'МАТЕРИАЛИ:' at c1, resources '|name|unit|qty|rate|koef|amt' at c2-c7,
# 'Всичко <cls>:' class sums, 'ДОП.РАЗХОДИ:' block 'доп.р.<cls> (%)' →
# 'всичко преки' → 'общо допълнителни' → 'начисления (%)' →
# 'Обща цена (<unit>) :'.
# ---------------------------------------------------------------------------


def parse_analysis_rows_analc(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"

    for r in rows:
        cells = list(r) + [None] * (9 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells[:8]]
        nums = [_num(c) for c in cells[:8]]
        last_num = next((n for n in reversed(nums) if n is not None), None)
        low1 = texts[1].lower().rstrip(":").strip()
        low2 = texts[2].lower().rstrip(":").strip()

        # position header: numeric index c1, name c2, unit c4, bill qty c5
        if (
            nums[1] is not None
            and texts[2]
            and re.search(r"[A-Za-zА-Яа-я]", texts[2])
            and nums[2] is None
            and (texts[4] or texts[3])
        ):
            cur = PrecedentDraft(name=texts[2], unit=texts[4] or texts[3] or None)
            out.append(cur)
            section = "other"
            continue
        if cur is None:
            continue
        if low1 in ("р.н.", "р.н") or low2 in ("наименование", "ресурс"):
            continue
        if low1 in _KCC_CLASS:
            section = _KCC_CLASS[low1]
            continue
        if low1.startswith("всичко "):
            continue  # 'Всичко материали:' class sums
        if low1.startswith("доп") or low1 == "доп.разходи":
            mm = re.search(r"(труд|механизац\w*|материал\w*|услуги|транспорт)", low1)
            cls = _KCC_CLASS.get(mm.group(1), section) if mm else section
            c = cur.charges.setdefault(cls, {})
            vals = [n for n in nums if n is not None]
            if vals:
                if len(vals) > 1:
                    c["overhead_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                c["amount"] = vals[-1]
            continue
        if low1.startswith(("всичко преки", "всички преки")):
            cur.charges["stated_direct"] = last_num
            continue
        if low1.startswith(("общо допълнителни", "общо доп")):
            cur.charges["stated_overhead_total"] = last_num
            continue
        if low1.startswith("начисления"):
            vals = [n for n in nums if n is not None]
            if vals:
                cur.charges["profit_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                if len(vals) > 1:
                    cur.charges["profit_amount"] = vals[-1]
            continue
        if low1.startswith(("обща цена", "общо за работата", "крайна цена")):
            mu = re.search(r"\(([^)]*)\)", texts[1])
            if mu and not cur.unit:
                cur.unit = mu.group(1).strip()
            cur.total = _dec(last_num)
            continue
        # resource: name c2, unit c3, qty c4, rate c5, koef c6, amount c7
        if (
            texts[2]
            and re.search(r"[A-Za-zА-Яа-я]", texts[2])
            and nums[4] is not None
            and nums[5] is not None
        ):
            cur.resources.append(
                {
                    "cls": section,
                    "name": texts[2],
                    "unit": texts[3] or None,
                    "qty": float(nums[4]),
                    "koef": float(nums[6]) if nums[6] is not None else 1.0,
                    "rate": float(nums[5]),
                    "amount": float(nums[7]) if nums[7] is not None else None,
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout — 'Анализ'+'Код'+'ВФН' family: banner 'Анализ', 'Код|Наименование'
# header, 'ВФН|<work name>', 'ед мярка|<unit>', roman sections, colmap
# 'Основание|Наименование|Мярка|Количество|Коефициент|Ед. цена|Стойност',
# ladder 'Сума'→'Допълнителни разходи'→'Общо <cls>'→…
# ---------------------------------------------------------------------------


def parse_analysis_rows_vfn(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    want_name = False

    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells]
        nums = [_num(c) for c in cells]
        last_num = next((n for n in reversed(nums) if n is not None), None)
        low0 = texts[0].lower().rstrip(":").strip()
        low4 = texts[4].lower().rstrip(":").strip()
        low5 = texts[5].lower().rstrip(":").strip()
        joined = " ".join(t for t in texts if t).lower()

        # 'Анализ №' in ANY cell (position floats c0-c2); bare 'Анализ'
        # c0 is the same banner in the ОП1 variant.
        if re.match(r"^анализ\s*(№|no|поз)", joined) or (low0 == "анализ" and cur is None):
            cur = PrecedentDraft(name="")
            out.append(cur)
            section = "other"
            want_name = True
            continue
        if cur is None:
            continue
        if low0.startswith("код"):
            want_name = True  # 'Код|Наименование на работа' header - name next
            continue
        if want_name:
            um = next(
                (i for i, t in enumerate(texts) if t.lower() in ("ед мярка", "ед.мярка", "ед. мярка", "мярка")),
                -1,
            )
            if um >= 0:
                unit = next((texts[j] for j in range(um + 1, len(texts)) if texts[j]), "")
                cur.unit = unit or cur.unit
                want_name = False
                continue
            if texts[1] and re.search(r"[A-Za-zА-Яа-я]", texts[1]) and nums[1] is None:
                cur.name = (cur.name + " " + texts[1]).strip()
                continue
            if any(texts):
                want_name = False
        if low0.startswith(("вфн", "шифър", "сек")):
            if texts[1] and re.search(r"[A-Za-zА-Яа-я]", texts[1]):
                cur.name = texts[1]
            if texts[0].lower() != "вфн":
                cur.charges.setdefault("norm_ref", texts[0].strip())
            continue
        ms = _VOLF_ROMAN_SEC.match(low0)
        if ms:
            section = _KCC_CLASS.get(ms.group(1).rstrip("и"), "other") or "other"
            continue
        if low0.startswith("основание"):
            continue
        if low4.startswith("сума") or low5.startswith("сума"):
            continue  # section sums
        if low4.startswith("доставно") or low5.startswith("доставно"):
            vals = [n for n in nums if n is not None]
            c = cur.charges.setdefault("materials", {})
            if vals:
                c["delivery_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                if len(vals) > 1:
                    c["delivery_amount"] = vals[-1]
            continue
        if low4.startswith("допълнителни") or low5.startswith("допълнителни") or low0.startswith("допълнителни"):
            c = cur.charges.setdefault(section, {})
            vals = [n for n in nums if n is not None]
            if vals:
                c["overhead_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                if len(vals) > 1:
                    c["amount"] = vals[-1]
            continue
        if low4.startswith(("общо за работата", "обща цена", "крайна цена", "единична цена")) or low0.startswith(
            ("общо за работата", "обща цена", "крайна цена", "единична цена")
        ):
            cur.total = _dec(last_num)
            continue
        if low4.startswith("сбор") or low5.startswith("сбор"):
            if last_num is not None:
                cur.charges["stated_subtotal"] = last_num
            continue
        if "печалба" in joined:
            vals = [n for n in nums if n is not None]
            if vals:
                cur.charges["profit_pct"] = vals[0] * (100 if vals[0] <= 1 else 1)
                if len(vals) > 1:
                    cur.charges["profit_amount"] = vals[-1]
            continue
        if low4.startswith("общо") or low5.startswith("общо"):
            if last_num is not None:
                cur.charges.setdefault(section, {})["class_total"] = last_num
            continue
        # resource: ''|name|unit|qty|koef|rate|amount
        if texts[1] and re.search(r"[A-Za-zА-Яа-я]", texts[1]) and nums[3] is not None and (
            nums[5] is not None or nums[6] is not None
        ):
            cur.resources.append(
                {
                    "cls": section,
                    "name": texts[1],
                    "unit": texts[2] or None,
                    "qty": float(nums[3]),
                    "koef": float(nums[4]) if nums[4] is not None else 1.0,
                    "rate": float(nums[5]) if nums[5] is not None else None,
                    "amount": float(nums[6]) if nums[6] is not None else None,
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout — 'АНАЛИЗ № N' + 'за|<qty><unit>' + 'Основание' colmap (етап
# family): roman sections at c2, resources 'ВФСН|c3 name|c4 unit|c5 qty|
# c6 koef|c7 rate|c8 amount', ladder 'Сума'→'Допълнителни разходи'→
# 'I .Общо <cls>:'→'Печалба N% :'→'Общо за работата :'.
# ---------------------------------------------------------------------------


def parse_analysis_rows_etap(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    want_name = False

    for r in rows:
        cells = list(r) + [None] * (10 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells[:9]]
        nums = [_num(c) for c in cells[:9]]
        last_num = next((n for n in reversed(nums) if n is not None), None)
        low0 = texts[0].lower().rstrip(":").strip()
        low2 = texts[2].lower().rstrip(":").strip()
        low6 = texts[6].lower().rstrip(":").strip()

        if re.match(r"^анализ\s*(№|no|поз)", low0):
            cur = PrecedentDraft(name="")
            out.append(cur)
            section = "other"
            want_name = True
            continue
        if cur is None:
            continue
        ms = _VOLF_ROMAN_SEC.match(low2) or _VOLF_ROMAN_SEC.match(low0)
        if ms:
            section = _KCC_CLASS.get(ms.group(1).rstrip("и"), "other") or "other"
            want_name = False
            continue
        if low2 == "основание":
            want_name = False
            continue
        if want_name:
            if texts[3].lower() == "за" and texts[4]:
                m = re.match(r"^\d+(?:[.,]\d+)?\s*(\D.*)$", texts[4])
                cur.unit = m.group(1).strip() if m else texts[4]
                continue
            if texts[0] and re.search(r"[A-Za-zА-Яа-я]", texts[0]) and nums[0] is None:
                cur.name = (cur.name + " " + texts[0]).strip()
                continue
            if any(texts):
                want_name = False
        if low6.startswith("сума"):
            continue
        if low6.startswith("допълнителни") or low0.startswith("допълнителни"):
            c = cur.charges.setdefault(section, {})
            if last_num is not None:
                c["amount"] = last_num
            continue
        mp = re.match(r"(?:[ivxі]+\s*[.\s]\s*)?печалба\s*(\d+(?:[.,]\d+)?)?", low6) or re.match(
            r"печалба\s*(\d+(?:[.,]\d+)?)?", low0
        )
        if mp:
            if mp.group(1):
                cur.charges["profit_pct"] = float(mp.group(1).replace(",", "."))
            if last_num is not None:
                cur.charges["profit_amount"] = last_num
            continue
        if re.match(r"[ivxі]+\s*[.\s]\s*общо", low6):
            continue  # class totals
        if low6.startswith(("общо за работата", "обща цена", "общо", "крайна цена")) or low0.startswith(
            ("общо за работата", "обща цена", "крайна цена")
        ):
            cur.total = _dec(last_num)
            continue
        # resource: [c2 ref/'' ] c3 name c4 unit c5 qty c6 koef c7 rate c8 amt
        if (
            texts[3]
            and re.search(r"[A-Za-zА-Яа-я]", texts[3])
            and nums[5] is not None
            and nums[7] is not None
        ):
            cur.resources.append(
                {
                    "cls": section,
                    "name": texts[3],
                    "unit": texts[4] or None,
                    "qty": float(nums[5]),
                    "koef": float(nums[6]) if nums[6] is not None else 1.0,
                    "rate": float(nums[7]),
                    "amount": float(nums[8]) if nums[8] is not None else None,
                    "basis": texts[2] or None,
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout 5 — 'Образец № 2.1' buyer template (Анализ № N / roman sections)
# ---------------------------------------------------------------------------

_OBRAZEC_SECTIONS = {
    "труд": "labor",
    "материали": "materials",
    "механизация": "machinery",
    "услуги": "services",
    "транспорт": "transport",
}


def parse_analysis_rows_obrazec(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """Buyer-issued 'Образец № 2.1' analysis sheet (blank forms circulate
    widely; filled copies carry real rates): 'Анализ № N' col0 + name col1,
    'Мярка:' col0 + unit col1, roman-numbered section captions
    ('I.','ТРУД'), resources ``·|име|мярка|норма|цена|стойн`` (name col1,
    qty col3, rate col4, amount col5), absolute-amount charge rows
    (Доставно-складови / Допълнителни върху X / Печалба), 'ЕДИНИЧНА ЦЕНА'
    = the total. All-zero template rows yield empty drafts and are dropped."""
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"

    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        c0, c1, c2, c3, c4, c5 = cells[:6]
        a_s = str(c0).strip() if c0 is not None else ""
        b_s = str(c1).strip() if c1 is not None else ""
        low_a, low_b = a_s.lower(), b_s.lower()

        if low_a.startswith("анализ №") or low_a.startswith("анализ no"):
            cur = PrecedentDraft(name=b_s)
            out.append(cur)
            section = "other"
            continue
        if cur is None:
            continue
        if low_a.startswith("мярка"):
            cur.unit = b_s
            continue
        if low_b in _OBRAZEC_SECTIONS:
            section = _OBRAZEC_SECTIONS[low_b]
            continue
        if low_b.startswith("общо"):
            continue  # 'Общо труд' per-section subtotals
        if low_b.startswith("доставно-складови") or low_b.startswith("доставно складови"):
            cur.charges.setdefault("materials", {})["delivery_amount"] = _num(c5)
            continue
        if low_b.startswith("допълнителни разходи"):
            mm = re.search(r"върху\s+([а-я]+)", low_b)
            cls = _CLASS_BG.get(mm.group(1), mm.group(1)) if mm else "other"
            cur.charges.setdefault(cls, {})["overhead_amount"] = _num(c5)
            continue
        if low_b == "печалба":
            cur.charges["stated_profit"] = _num(c5)
            continue
        if low_b.startswith("единична цена"):
            cur.total = _dec(c5)
            continue
        if b_s and c2 is not None and _dec(c3) is not None and _dec(c4) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": b_s,
                    "unit": str(c2).strip(),
                    "qty": _num(c3),
                    "koef": 1.0,
                    "rate": _num(c4),
                    "amount": _num(c5),
                    "basis": a_s or None,
                }
            )
    return out


# ---------------------------------------------------------------------------
# layout 'an7' — 'АНАЛИЗИ НА ЕДИНИЧНИ ЦЕНИ' (Анализи 7.N series):
#   position row 'N.<n>' c0, name c1, echoed total c3, unit c5
#   sections 'ТРУД :'/'МАТЕРИАЛИ:'/'МЕХАНИЗАЦИЯ :' at c1 (colmap on same row)
#   resources: name c1 | unit c2 | qty c3 | rate c4 | amount c5
#   'доп.р.<cls> (%)' c1, pct c3, amount c5; bare c5 rows = class subtotal
#   'Всичко' c1 → subtotal; 'печалба' pct c3 amount c5; 'Обща цена :' → c5
# ---------------------------------------------------------------------------


def parse_analysis_rows_an7(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        c0, c1, c2, c3, c4, c5 = cells[:6]
        a_s = str(c0).strip() if c0 is not None else ""
        b_s = str(c1).strip() if c1 is not None else ""
        low_a, low_b = a_s.lower(), b_s.lower()

        if re.match(r"^n\.\d+(\.\d+)*$", low_a):
            cur = PrecedentDraft(name=b_s)
            out.append(cur)
            if c5 is not None and str(c5).strip():
                cur.unit = str(c5).strip()
            section = "other"
            continue
        if cur is None or not b_s:
            continue
        if re.match(r"^(труд|материали|механизация|услуги|транспорт)\s*:?$", low_b):
            section = _KCC_CLASS.get(low_b.rstrip(":").rstrip("и") if low_b.rstrip(":").endswith("и") else low_b.rstrip(":"), "other") or "other"
            continue
        if low_b.startswith(("мярка", "наимен")):
            continue  # colmap rows
        if low_b.startswith("доп.р"):
            mm = re.search(r"(труд|механизац\w*|материал\w*|услуги|транспорт)", low_b)
            cls = _KCC_CLASS.get(mm.group(1).rstrip("и"), section) if mm else section
            c = cur.charges.setdefault(cls, {})
            if _num(c3) is not None:
                c["overhead_pct"] = _num(c3) * (100 if (_num(c3) or 0) <= 1 else 1)
            if _num(c5) is not None:
                c["amount"] = _num(c5)
            continue
        if low_b == "всичко":
            if _num(c5) is not None:
                cur.charges["stated_subtotal"] = _num(c5)
            continue
        if low_b.startswith("печалба"):
            if _num(c3) is not None:
                cur.charges["profit_pct"] = _num(c3) * (100 if (_num(c3) or 0) <= 1 else 1)
            if _num(c5) is not None:
                cur.charges["profit_amount"] = _num(c5)
            continue
        if low_b.startswith("обща цена"):
            cur.total = _dec(c5)
            continue
        if low_b.startswith(("общо", "всичко ")):
            continue  # per-class subtotals
        if c2 is not None and _num(c3) is not None and _num(c4) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": b_s,
                    "unit": str(c2).strip(),
                    "qty": _num(c3),
                    "koef": 1.0,
                    "rate": _num(c4),
                    "amount": _num(c5),
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# layout 'nnom' — estimator analysis book, 'Анализи на единичните цени':
#   header 'ном. | ном.ном. | … | име | мярка | р.н. | цена | ДСР'
#   analysis row 'N.<n> | <СЕК-or-book code> | <bill pos №> | <шифър|Анализ>
#     | <name> | <unit> | <bill qty>' — c1 is the firm's sector-norm ref,
#     c3 the УСН шифър the bill declared ('Анализ' = bespoke price).
#   class headers at c4 ('МАТЕРИАЛИ:'/'МЕХАНИЗАЦИЯ :'/'ТРУД :'); resource
#   rows 'N | <name> | <unit> | <р.н. qty> | <rate>' at c4..c7 (no amount
#   col - amount is qty*rate); 'доставно-складови/доп.разходи <клас> (%)'
#   and 'печалба' pcts at c7; totals rows may leave c7 empty - direct_total
#   falls back to the resource sum.
# ---------------------------------------------------------------------------


_NNOM_OVERHEAD = (
    ("доставно-складови", "materials"),
    ("доп.разходи механизация", "machinery"),
    ("доп.разходи труд", "labor"),
    ("доп.разходи материал", "materials"),
)


def parse_analysis_rows_nnom(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    for r in rows:
        cells = list(r) + [None] * (9 - len(r))
        a_s = str(cells[0]).strip() if cells[0] is not None else ""
        name_c = str(cells[4]).strip() if cells[4] is not None else ""
        low_name = name_c.lower().rstrip(":").strip()

        if re.match(r"^n\.\d+(\.\d+)*$", a_s.lower()):
            sek = str(cells[1]).strip() if cells[1] is not None else ""
            pos_no = str(cells[2]).strip() if cells[2] is not None else ""
            shif = str(cells[3]).strip() if cells[3] is not None else ""
            # The book шифър is the authority code; on bespoke 'Анализ'
            # rows c1 may carry it instead (a plain digit code, not a
            # СЕК-derived ref which stays provenance-only).
            if re.fullmatch(r"\d{5,}", shif):
                jifwr = shif
            elif re.fullmatch(r"\d{5,}", sek):
                jifwr = sek
            else:
                jifwr = None
            cur = PrecedentDraft(
                name=name_c,
                unit=str(cells[5]).strip() if cells[5] is not None else "",
                jifwr=jifwr,
            )
            if pos_no:
                cur.bill_refs.append({"no": pos_no})
            if sek and not re.fullmatch(r"\d{5,}", sek):
                cur.charges["sector_ref"] = sek
            out.append(cur)
            section = "other"
            continue
        if cur is None or not name_c:
            continue
        if low_name in _KCC_CLASS or low_name + "и" in _KCC_CLASS:
            section = (
                _KCC_CLASS.get(low_name)
                or _KCC_CLASS.get(low_name + "и")
                or "other"
            )
            continue
        # 'доставно-складови …' is the materials markup - it does not
        # carry the 'доп.разходи' prefix the others do.
        if low_name.startswith("доп.разходи") or low_name.startswith(
            "доставно-складови"
        ):
            for prefix, cls in _NNOM_OVERHEAD:
                if low_name.startswith(prefix):
                    pct = _num(cells[7])
                    if pct is not None:
                        cur.charges.setdefault(cls, {})["overhead_pct"] = (
                            pct * 100 if abs(pct) <= 1 else pct
                        )
                    break
            continue
        if low_name.startswith("печалба"):
            pct = _num(cells[7])
            if pct is not None:
                cur.charges["profit_pct"] = pct * 100 if abs(pct) <= 1 else pct
            continue
        if low_name.startswith("обща цена"):
            if _num(cells[7]) is not None:
                cur.total = _dec(cells[7])
            continue
        if low_name.startswith(("всичко", "общо", "доп.разходи:")):
            continue
        qty, rate = _num(cells[6]), _num(cells[7])
        if qty is not None and rate is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": name_c,
                    "unit": str(cells[5]).strip() if cells[5] is not None else "",
                    "qty": qty,
                    "koef": 1.0,
                    "rate": rate,
                    "amount": qty * rate,
                }
            )
    for d in out:
        if d.resources and d.direct_total is None:
            d.direct_total = Decimal(
                str(round(sum(r["amount"] for r in d.resources), 4))
            )
        # The print carries the charge ladder but no 'Обща цена' figure -
        # the billed ед.цена lives on the bill sheet. Rebuild the total:
        # per-class direct × (1 + overhead%) then × (1 + profit%). Marked
        # derived so nothing mistakes it for a printed number.
        if d.total is None and d.resources:
            by_cls: dict[str, float] = {}
            for res in d.resources:
                by_cls[res["cls"]] = by_cls.get(res["cls"], 0.0) + (
                    res["amount"] or 0.0
                )
            taxed = sum(
                amt
                * (
                    1
                    + (d.charges.get(cls) or {}).get("overhead_pct", 0) / 100
                )
                for cls, amt in by_cls.items()
            )
            prof = d.charges.get("profit_pct", 0) / 100
            d.total = Decimal(str(round(taxed * (1 + prof), 4)))
            d.charges["ladder_derived"] = True
    return [d for d in out if d.name and d.resources]


# ---------------------------------------------------------------------------
# layout 'opr' — 'А Н А Л И З И ОП N' work-time-norm analyses:
#   position 'N | name | unit' (c0 int, c3+ empty), 'ОСНОВАНИЕ СЕК x' ref
#   section+colmap one row: '№ | РАБОТНА РЪКА|МЕХАНИЗАЦИЯ|МАТЕРИАЛИ | МЯРКА | …'
#   resources 'N | name | unit | норма | един.цена | общо' c0-c5
#   'ДОПЪЛНИТЕЛНИ РАЗХОДИ' c1 amt c5; 'ОБЩО <cls>'; 'ОБЩО ПРЕКИ РАЗХОДИ';
#   'ПЕЧАЛБА - 8 % х' ; 'ВСИЧКО НАЧИСЛЕНИЯ' c5 → total
# ---------------------------------------------------------------------------


_OPR_SECTIONS = {
    "работна рък": "labor",
    "механизац": "machinery",
    "материал": "materials",
    "услуг": "services",
    "транспорт": "transport",
}


def parse_analysis_rows_opr(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    for r in rows:
        cells = list(r) + [None] * (7 - len(r))
        c0, c1, c2, c3, c4, c5 = cells[:6]
        a_s = str(c0).strip() if c0 is not None else ""
        b_s = str(c1).strip() if c1 is not None else ""
        low_b = b_s.lower()

        if c0 is not None and re.match(r"^\d+$", a_s) and b_s and c2 is not None and c3 is None:
            cur = PrecedentDraft(name=b_s)
            cur.unit = str(c2).strip()
            out.append(cur)
            section = "other"
            continue
        if cur is None:
            continue
        if low_b.startswith("основание"):
            cur.charges["basis"] = b_s
            continue
        if c0 is not None and a_s.startswith("№"):
            for stem, cls in _OPR_SECTIONS.items():
                if stem in low_b:
                    section = cls
                    break
            continue  # colmap header row (carries the section name at c1)
        if low_b.startswith(("време", "един.", "общо")) or (
            not b_s and c3 is not None and str(c3).strip().lower() in ("време", "норма")
        ):
            continue  # two-line colmap tail
        if low_b.startswith("допълнителни разходи"):
            if _num(c5) is not None:
                cur.charges.setdefault(section, {})["overhead_amount"] = _num(c5)
            continue
        if low_b.startswith(("доставно", "доставно-складови")):
            if _num(c5) is not None:
                cur.charges.setdefault("materials", {})["delivery_amount"] = _num(c5)
            continue
        if low_b.startswith("общо преки"):
            if _num(c5) is not None:
                cur.charges["stated_direct"] = _num(c5)
            continue
        if low_b.startswith("общо "):
            mm = re.search(r"(труд|механизац\w*|материал\w*|услуги|транспорт)", low_b)
            if mm and _num(c5) is not None:
                cls = _KCC_CLASS.get(mm.group(1).rstrip("и"), "other") or "other"
                cur.charges.setdefault(cls, {})["class_total"] = _num(c5)
            continue
        if low_b.startswith("печалба"):
            mpct = re.search(r"(\d+(?:[.,]\d+)?)\s*%", b_s)
            if mpct:
                cur.charges["profit_pct"] = float(mpct.group(1).replace(",", "."))
            if _num(c5) is not None:
                cur.charges["profit_amount"] = _num(c5)
            continue
        if low_b.startswith(("всичко начисления", "всичко", "обща цена")):
            if _num(c5) is not None:
                cur.total = _dec(c5)
            continue
        if c0 is not None and re.match(r"^\d+$", a_s) and b_s and _num(c4) is not None:
            cur.resources.append(
                {
                    "cls": section,
                    "name": b_s,
                    "unit": str(c2).strip() if c2 is not None else None,
                    "qty": _num(c3),
                    "koef": 1.0,
                    "rate": _num(c4),
                    "amount": _num(c5),
                }
            )
    return [d for d in out if d.name or d.resources]


# ---------------------------------------------------------------------------
# thin file wrappers
# ---------------------------------------------------------------------------


def _read_sheet_rows(path: str, sheet: str | None = None) -> tuple[list[str], list[list[tuple[Any, ...]]]]:
    """Values-only rows for .xlsx/.xlsm (openpyxl) and legacy .xls (xlrd).
    Returns (sheet_names, [(sheet, rows)])."""
    suffix = path.lower().rsplit(".", 1)[-1]
    out: list[tuple[str, list[tuple[Any, ...]]]] = []
    if suffix == "xls":
        import xlrd

        wb = xlrd.open_workbook(path)
        names = wb.sheet_names()
        for name in names:
            if sheet and name != sheet:
                continue
            ws = wb.sheet_by_name(name)
            out.append((name, [tuple(ws.row_values(i)) for i in range(ws.nrows)]))
        return names, out
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if not wb.sheetnames:
        wb.close()
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(path, "r") as zin, zipfile.ZipFile(buf, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename.endswith((".xml", ".rels")):
                    data = (
                        data.replace(
                            b"http://purl.oclc.org/ooxml/spreadsheetml/main",
                            b"http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                        )
                        .replace(
                            b"http://purl.oclc.org/ooxml/officeDocument/relationships",
                            b"http://schemas.openxmlformats.org/officeDocument/2006/relationships",
                        )
                        .replace(
                            b"http://purl.oclc.org/ooxml/drawingml/main",
                            b"http://schemas.openxmlformats.org/drawingml/2006/main",
                        )
                        .replace(b'conformance="strict"', b"")
                    )
                zout.writestr(item, data)
        buf.seek(0)
        wb = openpyxl.load_workbook(buf, read_only=True, data_only=True)
    names = wb.sheetnames
    for name in names:
        if sheet and name != sheet:
            continue
        out.append((name, [tuple(r) for r in wb[name].iter_rows(values_only=True)]))
    wb.close()
    return names, out


def detect_analysis_layout(rows: Iterable[Sequence[Any]]) -> str:
    """Probe the first rows to pick a parser: 'workbook' (АНАЛИЗ N.n),
    'workbook_b' (sections in col1, no markers), 'obrazec' (Анализ № N),
    'gaudi_xls' (Основание grids), 'bill' (a priced КСС — not analyses),
    else 'paired_xlsx'."""
    material = list(rows)[:60]
    # Analysis-banner families BEFORE poz/bill - their markers are more
    # specific than a bare 'АНАЛИЗ №' cell, and their resource colmaps
    # ('основание|наименование|…' / 'ном.|име|…') look bill-like.
    joined_cells = [
        [str(c).strip().lower() for c in r[:9] if c is not None]
        for r in material
    ]
    flat = [" ".join(row) for row in joined_cells]
    has_analiz_hdr = any(
        ln.startswith(("анализ №", "анализ no", "анализ поз")) for ln in flat
    )
    if any(
        row and re.match(r"^анализ\s*\d+$", row[0]) for row in joined_cells
    ) and any(
        len(row) > 1 and row[0] == "ред" and row[1].startswith("ресурс")
        for row in joined_cells
    ):
        return "analizn"
    if any(
        "работна рък" in " ".join(row) or "основание  сек" in " ".join(row) or "основание сек" in " ".join(row)
        for row in joined_cells
    ):
        return "opr"
    if any("анализна цена" in ln for ln in flat):
        return "acena"
    if any(ln.startswith(("анализи на цени", "анализи на единичн")) for ln in flat):
        # 'ном.|ном.ном.|…|име|мярка|р.н.|цена|ДСР' estimator grids carry a
        # шифър column an7 lacks: the N.x header puts СЕК/bill-pos/шифър in
        # c1..c3 and the name at c4.
        if any(
            row[:2] == ["ном.", "ном.ном."] for row in joined_cells
        ) or any(
            len(row) > 4
            and re.match(r"^n\.\d+(\.\d+)*$", row[0])
            and row[3] and row[4]
            for row in joined_cells
        ):
            return "nnom"
        if any(
            row and re.match(r"^n\.\d+(\.\d+)*$", row[0]) for row in joined_cells
        ):
            return "an7"
        return "belimel"
    if any("анализни цени" in ln for ln in flat):
        if any(
            row[:1] == ["ресурс"] or ("норма" in row and "мярка" in row)
            for row in joined_cells
        ):
            return "anacomp"
        if any(ln.startswith("всичко ") for ln in flat) or any(
            "р.н." in row for row in joined_cells
        ):
            return "analc"
    if has_analiz_hdr and any(
        "ед мярка" in ln or (row[:1] == ["код"] and len(row) > 1)
        for row, ln in zip(joined_cells, flat)
    ):
        return "vfn"
    if any(row[:1] == ["анализ"] for row in joined_cells) and any(
        row[:1] == ["код"] for row in joined_cells
    ) and any(row[:1] == ["вфн"] for row in joined_cells):
        return "vfn"
    if has_analiz_hdr and (
        any(ln.startswith("фирмена норма") for ln in flat)
        or any(" х " in f" {ln} " or ln.split()[0:1] == ["х"] for ln in flat)
    ):
        return "volf"
    if has_analiz_hdr and any(
        row[:1] == ["основание"] for row in joined_cells
    ):
        return "etap"
    # 'Анализ №'/'Анализ поз.N' banner in c1/c2: single-position sheet.
    # Checked BEFORE the bill gate - its 'шифър|Наименование' header row
    # looks like a КСС to _find_bill_columns.
    for r in material:
        for i in (1, 2):
            v = str(r[i]).strip().lower() if len(r) > i and r[i] is not None else ""
            if re.match(r"^анализ\s*(№|no|поз)", v):
                return "poz"
    if _find_bill_columns(material):
        return "bill"
    # 'Позиция: <ref>, Основание: <basis> … за <unit>' rows are unique to the
    # EMT-Stroi 'АНАЛИЗНИ ЦЕНИ С ФОРМУЛИ' grid.
    if any(
        re.match(
            r"^позиция\s*:",
            str(r[i]).strip().lower() if len(r) > i and r[i] is not None else "",
        )
        for r in material
        for i in (0, 1)
    ):
        return "formuli"
    for r in material:
        c0 = str(r[0]).strip().lower() if r and r[0] is not None else ""
        c1 = str(r[1]).strip().lower() if len(r) > 1 and r[1] is not None else ""
        c2 = str(r[2]).strip().lower() if len(r) > 2 and r[2] is not None else ""
        c3 = str(r[3]).strip().lower() if len(r) > 3 and r[3] is not None else ""
        if c2.startswith("анализ") or c2.startswith("шифър"):
            return "workbook"
        if (c0.startswith("анализ №") or c0.startswith("анализ no")) and c1:
            return "obrazec"
        if c0.startswith("анализ №") or c0.startswith("анализ no"):
            return "suvorovo"
        if c0 == "анализ":
            return "roman"
        if c0 == "основание" and c1.startswith("наимен"):
            return "gaudi_xls"
        if c0 == "ном." and c1 == "име":
            return "kcc2"
        if (c0 == "осн." and c1 == "описание") or (c0 in _CLASS_BG and not c1):
            return "paired_xlsx"
        if re.match(r"^n\.\d+(\.\d+)*$", c0) or (c0 == "ном." and c1.startswith("ном.")):
            return "kcc"
        if re.match(r"^no\.?\s*\d+", c0):
            return "nonum"
        if re.match(r"^\d+(\.\d+)*$", c0) and c1 and c2:
            return "nonum"
        if c2 in _WB_SECTIONS or c3 in _WB_SECTIONS:
            return "nonum"
        if c1 in _WB_SECTIONS:
            return "workbook_b"
    return "paired_xlsx"


# ---------------------------------------------------------------------------
# layout 9 — text PDF in 'No.N' print form (Анализи Етап / Пътна база printouts)
# ---------------------------------------------------------------------------

_PDFNU_NUM = re.compile(r"^-?\d[\d\s]*[.,]?\d*$|^-\d+$")
_PDFNU_JIFWR = re.compile(r"^'?\s*'?(\d{6,})\s*$")
_PDFNU_HDR = re.compile(r"^(\d+(?:\.\d+)*\.?)\s+(.+)$")
_PDFNU_LABELS = re.compile(
    r"^(р\.н\.|наименование|ед\.?\s*м\.|№|име\s+мяр|разходни|норми|ед\.?\s*цена|цена\s*\(|ст-ст|стойност)",
    re.IGNORECASE,
)
_PDFNU_TOTAL = re.compile(
    r"^(обща цена|крайна цена|общо евро|общо за работата|стойност на работата|единична цена)",
    re.IGNORECASE,
)
_PDFNU_ZA = re.compile(r"^за\s+\d+(?:[.,]\d+)?\s+(\S.*)$", re.IGNORECASE)
_PDFNU_FIRMEN = re.compile(r"^фирмен\s+анализ\b", re.IGNORECASE)
_PDFNU_SEK = re.compile(r"^сек\s+", re.IGNORECASE)
_PDFNU_PARAMS = re.compile(
    r"(показатели|часова\s+ставка|в/у\s|цената\s+включва|без\s+ддс|доставно|складови|печалба)",
    re.IGNORECASE,
)
_PDFNU_SKIP = re.compile(
    r"^(нов проект\b|инвеститор\b|изпълнител\b|страница\s*\d|стр\.?\s*\d+(\s*от\s*\d+)?|ддс\b|общо с ддс|с ддс\b)",
    re.IGNORECASE,
)
_PDFNU_CURR = {"евро", "лв", "лева", "eur", "bgn", "€"}
_PDFNU_UNITS = {
    "ч.ч", "чч", "мсм", "маш.см", "м3", "м³", "м2", "м²", "м", "мм", "см",
    "кг", "т", "тон", "бр", "л", "км", "хл.м", "час", "кв.м", "куб.м",
}
_PDFNU_LABEL_TOKS = {
    "р.н", "р-н", "норма", "наименование", "ед", "м-ка", "мяр", "мярка", "кол",
    "колич", "количество", "к-во", "коеф", "цена", "ставка", "ст-ст", "стойност",
    "стойн", "сума", "основание", "име", "№", "разходен", "елемент", "база",
    "забележка", "ед.цена", "ед.ц",
}


def _pdfnu_is_label_line(toks: list[str]) -> bool:
    return sum(1 for t in toks if t.rstrip(":.").lower() in _PDFNU_LABEL_TOKS) >= 3


def _pdfnu_col_order(toks: list[str]) -> list[str] | None:
    """Read the numeric-column order off a labels row: 'р.н. цена коеф
    ст-ст' → qty rate koef amt; 'Кол. Коеф. Ед. Цена Стойност' → qty koef
    rate amt; 'р.н. цена ст-ст' → qty rate amt."""
    seq: list[str] = []
    skip = False
    for k, t in enumerate(toks):
        if skip:
            skip = False
            continue
        tl = t.rstrip(":.").lower()
        nxt = toks[k + 1].rstrip(":.").lower() if k + 1 < len(toks) else ""
        if tl in ("р.н", "р-н", "норма", "кол", "колич", "количество", "к-во"):
            seq.append("qty")
        elif tl in ("коеф", "коефиц", "коефициент", "к"):
            seq.append("koef")
        elif tl == "ед" and nxt == "цена":
            seq.append("rate")
            skip = True
        elif tl in ("цена", "ставка", "ед.цена", "ед.ц"):
            seq.append("rate")
        elif tl in ("ст-ст", "стойност", "стойн", "сума"):
            seq.append("amt")
    return seq if "qty" in seq and "rate" in seq else None


def _pdfnu_tail(toks: list[str]) -> int:
    n = 0
    for t in reversed(toks):
        if _PDFNU_NUM.match(t.replace(",", ".")):
            n += 1
        else:
            break
    return n


def parse_pdf_lines_nonum(lines: Iterable[str]) -> list[PrecedentDraft]:
    """Text-PDF 'No.N' analysis printouts (Анализи Етап/Пътна база). One
    analysis per numbered block: name text wraps over lines and the final
    name line carries the position number + unit; a `'NNNNNN` line is the
    шифър. Sections 'ТРУД :'/'МАТЕРИАЛИ :'/…; resources are
    ``name unit qty rate koef [amount]`` (amount often wraps to the next
    page/line as a lone number); charges 'доп.р-ди <клас> (%) p a';
    'начисления (%)' = profit; 'всичко преки' = direct; 'Обща цена' = total."""
    material = [str(s).strip() for s in lines]
    material = [s for s in material if s]
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    pending: list[str] = []
    last_res: dict[str, Any] | None = None

    def _next_nonempty(i: int) -> str:
        for j in range(i + 1, len(material)):
            return material[j]
        return ""

    dop = False  # inside a 'ДОП.РАЗХОДИ:' charge block (family C bare 'NN%' rows)
    name_tail = False  # dotted-header name still wrapping onto next lines
    want_pdf_name = False  # 'Анализ №' banner seen, name lines still collecting
    col_order = ["qty", "rate", "koef", "amt"]  # 'р.н. цена коеф ст-ст' default

    def _pct_amt(toklist: list[str]) -> tuple[float | None, float | None]:
        """Extract (pct, amount) — 'NN%' token wins as pct, else first
        numeric; amount = last remaining numeric."""
        pct = amt = None
        pct_i = -1
        for k, t in enumerate(toklist):
            if t.endswith("%") and _num(t[:-1]) is not None:
                pct = _num(t[:-1])
                pct_i = k
        nums_idx = [k for k, t in enumerate(toklist) if _PDFNU_NUM.match(t)]
        if pct is None and nums_idx:
            pct_i = nums_idx[0]
            pct = _num(toklist[pct_i])
        tail = [k for k in nums_idx if k != pct_i]
        if tail:
            amt = _num(toklist[tail[-1]])
        return pct, amt

    for i, line in enumerate(material):
        low = line.lower()
        toks = line.split()
        bare = low.rstrip(":").strip()
        if _PDFNU_SKIP.match(low):
            continue
        # currency tokens ('евро'/'лв'/'€') decorate numbers — strip them
        # for every numeric test; names keep the raw tokens
        ntoks = [t for t in toks if t.lower().rstrip(":.").lower() not in _PDFNU_CURR]

        # 'Анализ № N' banner (САМУИЛ/подробни printouts): name follows on
        # the next lines until the 'ед мярка <unit>' marker
        if re.match(r"^анализ\s*(№|no)\s*\d*\s*[:.]?\s*$", low):
            cur = PrecedentDraft(name="")
            out.append(cur)
            pending.clear()
            section = "other"
            last_res = None
            dop = False
            name_tail = False
            want_pdf_name = True
            continue
        if want_pdf_name:
            mu = re.match(r"^ед\.?\s*м(?:ярка|\.?\s*ка|-ка)\s+(\S+)\s*$", low)
            if mu:
                cur.unit = mu.group(1)
                want_pdf_name = False
                continue
            if low.startswith("наименование") or _pdfnu_is_label_line(toks):
                continue
            msec = re.match(r"^[ivx]+\s*\.\s*(.+?)\s*:?\s*$", bare)
            if bare in _CLASS_BG or (msec and msec.group(1).strip() in _CLASS_BG):
                want_pdf_name = False  # fall through to normal handling
            else:
                cur.name = (cur.name + " " + line).strip()
                continue

        # шифър for the open draft
        mj = _PDFNU_JIFWR.match(line)
        if mj and cur is not None and not re.match(r"^\d+\s", line):
            cur.jifwr = mj.group(1)
            pending.clear()
            continue
        if bare in _CLASS_BG:
            section = _CLASS_BG[bare]
            last_res = None
            name_tail = False
            dop = False
            continue
        # roman-numbered class captions 'I . Труд' / 'II . Материали'
        msec = re.match(r"^[ivx]+\s*\.\s*(.+?)\s*:?\s*$", bare)
        if msec and msec.group(1).strip() in _CLASS_BG:
            section = _CLASS_BG[msec.group(1).strip()]
            last_res = None
            name_tail = False
            dop = False
            continue
        if re.match(r"^[ivx]+\s*\.\s*общо\b", low):
            continue  # 'I . Общо труд : N' class rollup - evidence only
        if low.startswith("сума"):
            continue  # 'Сума : N' class subtotal - 'Сбор' carries the real sum
        # section caption fused with column labels on one line
        # ('МАТЕРИАЛИ р.н. цена коеф. ст-ст'), or carrying stated section
        # totals ('Труд 0,0410 0,42')
        bare0 = bare.split()[0] if bare else ""
        bare1 = toks[1].rstrip(":.").lower() if len(toks) > 1 else ""
        if bare0 in _CLASS_BG and (
            bare1 in _PDFNU_LABEL_TOKS or all(_PDFNU_NUM.match(t) for t in toks[1:])
        ):
            section = _CLASS_BG[bare0]
            last_res = None
            name_tail = False
            dop = False
            if bare1 in _PDFNU_LABEL_TOKS:
                co = _pdfnu_col_order(toks[1:])
                if co:
                    col_order = co
            continue
        # empty slot rows '1. 0,0000' — index + numbers only, never a
        # resource and never name text (whitespace after the dot is what
        # separates this from a lone wrapped amount like '9.71')
        if re.match(r"^\d+\.\s+[\d\s.,]+$", line):
            continue
        if _pdfnu_is_label_line(toks):
            co = _pdfnu_col_order(toks)
            if co:
                col_order = co
            continue
        if low.startswith("основание"):
            if cur is not None:
                cur.charges["norm_ref"] = line.split(":", 1)[-1].strip()
            continue
        if _PDFNU_SEK.match(low):
            if cur is not None:
                cur.charges["norm_ref"] = line.strip()
            continue
        if _PDFNU_FIRMEN.match(low):
            # 'фирмен анализ [зам2]' — етрополе-style: name lines already
            # accumulated; this line is the header trigger AND the ref
            if pending:
                cur = PrecedentDraft(name=" ".join(pending).strip(), unit="")
                out.append(cur)
                pending.clear()
                section = "other"
                last_res = None
                dop = False
                name_tail = False
            if cur is not None:
                cur.charges["norm_ref"] = line.strip()
            continue
        # 'за N <unit>' — калкулац-style header: no position number, the
        # 'за' marker closes the accumulated name
        mz = _PDFNU_ZA.match(line)
        if mz and pending:
            look = any(
                material[j].lower().rstrip(":").strip() in _CLASS_BG
                or material[j].lower().startswith(("сек", "основание", "фирмен"))
                or _pdfnu_is_label_line(material[j].split())
                for j in range(i + 1, min(i + 5, len(material)))
            )
            if look:
                cur = PrecedentDraft(
                    name=" ".join(pending).strip(), unit=mz.group(1).strip()
                )
                out.append(cur)
                section = "other"
                pending.clear()
                last_res = None
                dop = False
                name_tail = False
                continue
        if bare.startswith("доп") and bare.endswith("разходи"):
            dop = True
            continue

        # numbered position header: 'N <name tail> <unit>' followed by a
        # шифър / section caption / column labels / основание; dotted
        # 'N.N.' headers carry the full name and wrap onto next lines
        mh = _PDFNU_HDR.match(line)
        if mh:
            nxt = _next_nonempty(i)
            nxlow = nxt.lower().rstrip(":").strip()
            dotted = "." in mh.group(1)
            lookahead = any(
                _PDFNU_JIFWR.match(material[j])
                or material[j].lower().rstrip(":").strip() in _CLASS_BG
                or _PDFNU_LABELS.match(material[j].lower())
                for j in range(i + 1, min(i + (5 if dotted else 2), len(material)))
            )
            if (
                _PDFNU_JIFWR.match(nxt)
                or nxlow in _CLASS_BG
                or _PDFNU_LABELS.match(nxlow)
                or nxlow.startswith("основание")
                or (dotted and lookahead)
            ):
                parts = mh.group(2).split()
                # ≥2-number tail = indexed resource row ('1. РАБОТНИК ЧЧАС
                # 0,22…'), not a position header; real headers may carry a
                # single trailing '1' flag after the unit
                if (
                    len(parts) >= 2
                    and _pdfnu_tail(parts) < 2
                    and not _PDFNU_TOTAL.match(mh.group(2).lower())
                ):
                    if dotted:
                        # 'N.N.' headers: all parts are name — the unit wraps
                        # onto the continuation lines
                        unit = ""
                        name_parts = pending + parts
                    else:
                        name_toks = parts
                        if _PDFNU_NUM.match(name_toks[-1]):
                            name_toks = name_toks[:-1]
                        unit = name_toks[-1]
                        name_parts = pending + name_toks[:-1]
                    cur = PrecedentDraft(
                        name=" ".join(name_parts).strip(),
                        unit=unit,
                    )
                    out.append(cur)
                    section = "other"
                    pending.clear()
                    last_res = None
                    dop = False
                    name_tail = dotted
                    continue

        if cur is None:
            # pre-first-draft lines are document title / object metadata —
            # never name text for the analysis that follows
            if not (
                re.match(r"^анализи?\b", low)
                or _PDFNU_PARAMS.search(low)
                or re.search(
                    r"(км\s*\d|/iii?-?\d|етап\s*[-–]?\s*\d|възложител|обществен\w*\s+поръчк|предмет|ул\.|гр\.|обект)",
                    low,
                )
                or line.startswith("„")
            ):
                pending.append(line)
                if len(pending) > 8:
                    pending = pending[-8:]
            continue

        if name_tail and not _PDFNU_LABELS.match(low):
            cur.name = (cur.name + " " + line).strip()
            continue

        # 'доп.р-ди (вс.) 11,66' — the charge-block SUM, not a class charge
        if low.startswith("доп") and "(вс" in low:
            nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
            if nums:
                cur.charges["stated_overhead_total"] = _num(nums[-1])
            continue
        # 'върху <клас> % <pct> <base> <amt>' — етрополе charge rows
        mv = re.match(r"^върху\s+(\S+)", low)
        if mv:
            mm = re.match(r"(механизац\w*|мех\b|материал\w*|услуг\w*|труд\w*|транспорт\w*)", mv.group(1))
            if mm:
                g = mm.group(1)
                cls = "machinery" if g.startswith("мех") else _CLASS_BG.get(g, g)
                pct, amt = _pct_amt(ntoks)
                entry = cur.charges.setdefault(cls, {})
                entry["overhead_pct"] = _pct(pct)
                if amt is not None:
                    entry["amount"] = amt
            continue
        # charge rows: 'доп.р-ди труд (%) 100 8.64' / 'доп.р.механизация (%) 50 4.86'
        if low.startswith(("доп.р", "доп.разх")):
            mm = re.search(r"(механизац\w*|мех\b|материал\w*|услуг\w*|труд\w*|транспорт\w*)", low)
            g = mm.group(1) if mm else "other"
            cls = "machinery" if g.startswith("мех") else _CLASS_BG.get(g, g)
            pct, amt = _pct_amt(ntoks)
            if pct is not None or cls != "other":
                entry = cur.charges.setdefault(cls, {})
                entry["overhead_pct"] = _pct(pct)
                if amt is not None:
                    entry["amount"] = amt
            continue
        # 'Доставно - складови разходи %: p% a' — standalone in the poz/
        # САМУИЛ ladder (the dop-block copy below covers family C)
        if low.startswith("доставно"):
            pct, amt = _pct_amt(ntoks)
            e = cur.charges.setdefault("materials", {})
            e["delivery_pct"] = _pct(pct)
            if amt is not None:
                e["delivery_amount"] = amt
            continue
        if low.startswith("допълн"):
            # 'допълнителни разходи - <клас> : p% amt' = class charge;
            # bare 'допълнителни разходи <amt>' = charge-block summary
            mm = re.search(r"(механизац\w*|мех\b|материал\w*|услуг\w*|труд\w*|транспорт\w*)", low)
            if mm:
                g = mm.group(1)
                cls = "machinery" if g.startswith("мех") else _CLASS_BG.get(g, g)
                pct, amt = _pct_amt(ntoks)
                entry = cur.charges.setdefault(cls, {})
                entry["overhead_pct"] = _pct(pct)
                if amt is not None:
                    entry["amount"] = amt
            else:
                nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
                if nums:
                    cur.charges["stated_overhead_total"] = _num(nums[-1])
            dop = False
            continue
        # family C: inside ДОП.РАЗХОДИ block, '<клас> NN% <amt>' / 'Доставно-складови разходи NN%'
        if dop:
            if low.startswith("доставно"):
                pct, amt = _pct_amt(ntoks)
                e = cur.charges.setdefault("materials", {})
                e["delivery_pct"] = _pct(pct)
                if amt is not None:
                    e["delivery_amount"] = amt
                continue
            mm = re.match(r"^(механизац\w*|материал\w*|услуг\w*|труд\w*|транспорт\w*)\b", low)
            if mm and any(t.endswith("%") or _PDFNU_NUM.match(t) for t in ntoks[1:]):
                g = mm.group(1)
                cls = "machinery" if g.startswith("мех") else _CLASS_BG.get(g, g)
                pct, amt = _pct_amt(ntoks)
                entry = cur.charges.setdefault(cls, {})
                entry["overhead_pct"] = _pct(pct)
                if amt is not None:
                    entry["amount"] = amt
                continue
            dop = False  # unrecognized line ends the charge block
        if low.startswith(("начисления", "утежнен")):
            pct, amt = _pct_amt(ntoks)
            nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
            has_pct = any(t.endswith("%") or t == "%" for t in ntoks)
            if low.startswith("утежнен"):
                cur.charges.setdefault("other", {})["utejneni_amount"] = amt if amt is not None else (_num(nums[-1]) if nums else None)
            elif has_pct or len(nums) > 1:
                cur.charges["profit_pct"] = _pct(pct)
                if amt is not None:
                    cur.charges["profit_amount"] = amt
            elif nums:
                cur.charges["profit_amount"] = _num(nums[-1])
            continue
        if low.startswith("печалба"):
            pct, amt = _pct_amt(ntoks)
            nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
            has_pct = any(t.endswith("%") or t == "%" for t in ntoks)
            if has_pct or len(nums) > 1:
                cur.charges["profit_pct"] = _pct(pct)
                if amt is not None:
                    cur.charges["profit_amount"] = amt
            elif nums:
                cur.charges["profit_amount"] = _num(nums[-1])
            continue
        if low.startswith("всичко преки") or low.startswith("общо преки") or re.match(r"^преки\b", low):
            nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
            if nums:
                cur.direct_total = _dec(_num(nums[-1]))
            continue
        if low.startswith("общо доп") or low.startswith("допълнителни"):
            nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
            if nums:
                cur.charges["stated_overhead_total"] = _num(nums[-1])
            continue
        if _PDFNU_TOTAL.match(low) or low.startswith("всичко"):
            nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
            if nums:
                cur.total = _dec(_num(nums[-1]))
            pending.clear()
            last_res = None
            dop = False
            name_tail = False
            continue
        if bare.startswith("общо") or bare.startswith("сбор"):
            # 'ОБЩО <amt>' — subtotal before profit, or the FINAL total in
            # the етрополе ladder (преки/допълнителни/общо/печалба/Общо)
            nums = [t for t in ntoks if _PDFNU_NUM.match(t)]
            if nums:
                if "profit_pct" in cur.charges or "profit_amount" in cur.charges:
                    cur.total = _dec(_num(nums[-1]))
                    pending.clear()
                    last_res = None
                    dop = False
                    name_tail = False
                else:
                    cur.charges["stated_subtotal"] = _num(nums[-1])
            continue
        if bare == "-":
            continue

        # lone trailing number after a resource whose amount wrapped
        if len(ntoks) == 1 and _PDFNU_NUM.match(ntoks[0]) and last_res is not None and last_res.get("amount") is None:
            last_res["amount"] = _num(ntoks[0])
            last_res = None
            continue

        # resource: <name words> <unit> <numerics in col_order>;
        # a short tail maps onto the first positions of col_order (the
        # amount column is the one that wraps away)
        ntail = _pdfnu_tail(ntoks)
        if 3 <= ntail <= 4 and len(ntoks) > ntail + 1:
            nums = [_num(t) for t in ntoks[-ntail:]]
            name = " ".join(pending + ntoks[: -ntail - 1]).strip()
            name = re.sub(r"^\d+\.\s*", "", name)  # '1. РАБОТНИК' row index
            pending.clear()
            vals = dict(zip(col_order, nums))
            if (
                ntail == len(col_order) - 1
                and col_order[-2:] == ["rate", "amt"]
                and "koef" in col_order
            ):
                # short tail in a 4-col grid: either koef or amt is the
                # missing column. 'qty rate amt' (koef cell left blank,
                # САМУИЛ) verifies arithmetically; 'qty koef rate' (amt
                # wrapped to the next line) does not.
                q, v2, v3 = nums[0], nums[-2], nums[-1]
                if (
                    q is not None
                    and v2 is not None
                    and v3 is not None
                    and abs(q * v2 - v3) <= max(0.03 * abs(v3), 0.005)
                ):
                    vals = {"qty": q, "rate": v2, "amt": v3, "koef": 1.0}
            res = {
                "cls": section,
                "name": name,
                "unit": ntoks[-ntail - 1],
                "qty": vals.get("qty"),
                "rate": vals.get("rate"),
                "koef": vals.get("koef", 1.0),
                "amount": vals.get("amt"),
            }
            cur.resources.append(res)
            last_res = res
            continue
        last_res = None
        # lone numbers (wrapped amount/страница), lone unit tokens ('ч.ч.'
        # for an empty labor row), doc-title lines and bare all-caps bill
        # sections ('ПЪТНИ РАБОТИ') are never name text
        if len(ntoks) == 1 and _PDFNU_NUM.match(ntoks[0]):
            continue
        if len(toks) == 1 and low.rstrip(".:") in _PDFNU_UNITS:
            continue
        if len(toks) <= 3 and line == line.upper() and any(c.isalpha() for c in line):
            continue
        pending.append(line)
        if len(pending) > 8:
            pending = pending[-8:]
    return [d for d in out if d.name and (d.resources or d.total is not None)]


def load_analyses_xlsx(path: str) -> list[PrecedentDraft]:
    """Kept for callers: auto-detects the analysis layout of the first sheet."""
    return load_analyses_any(path)


def _prnom_to_kcc_cols(rows):
    """'ном.|пр.ном.|име|мярка|р.н.|цена|коеф.|стойн.' grids (EMT-Stroi
    ANALIZI books) remap to the fixed kcc column shape. The пр.ном. cell on
    the N.<n> header row is the bill position ref - it lands at c1 where the
    kcc parser already reads refs/jifwrs."""
    rows = [tuple(r) for r in rows]
    for r in rows[:12]:
        c = [str(x).strip().lower() if x is not None else "" for x in r[:4]]
        if c[:3] == ["ном.", "пр.ном.", "име"]:
            break
    else:
        return rows
    # Same header exists on workbook-shaped sheets ('АНАЛИЗ N.n' in the име
    # col) - only remap when analysis headers are 'N.<n>' rows at c0.
    if not any(
        re.match(
            r"^n\.\d+(\.\d+)*$",
            str(r[0]).strip().lower() if r and r[0] is not None else "",
        )
        for r in rows[:200]
    ):
        return rows
    out = []
    for r in rows:
        c = list(r) + [None] * (9 - len(r))
        out.append((c[0], c[1], None, c[2], c[3], c[4], c[5], c[7], c[6]))
    return out


def parse_analysis_rows_formuli(rows: Iterable[Sequence[Any]]) -> list[PrecedentDraft]:
    """'АНАЛИЗНИ ЦЕНИ С ФОРМУЛИ' grid (EMT-Stroi formula analyses):
    a name row at c0, then 'Позиция: <ref>, Основание: <basis>' at c0 with
    'за <unit>' in the last cell; class blocks 'Труд'/'Материали'/
    'Механизация' at c1; resources 'code | name | unit | qty | koef |
    rate | amount'; 'върху <class>' overhead-pct rows; an 'Общо' ladder
    ending 'Общо | <total>' at c6."""
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    name_parts: list[str] = []

    cls_map = {
        "труд": "labor",
        "материали": "materials",
        "механизация": "machinery",
        "услуги": "services",
        "транспорт": "transport",
    }

    for r in rows:
        cells = list(r) + [None] * (8 - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells[:8]]
        nums = [_num(c) for c in cells[:8]]
        low0 = texts[0].lower()
        low1 = texts[1].lower().rstrip(":").strip()

        mp = None
        for i in (0, 1):
            mp = re.match(
                r"^позиция\s*:\s*(.*?)(?:,\s*основание\s*:\s*(.+))?\s*$",
                texts[i],
                re.IGNORECASE,
            )
            if mp:
                break
        if mp:
            name = " ".join(name_parts).strip()
            name_parts = []
            ref = re.sub(r"[\s,]+$", "", mp.group(1)).strip()
            if not name and ref:
                nm = re.split(r"\s+[—–-]\s+", ref, maxsplit=1)
                if len(nm) == 2 and re.search(r"[A-Za-zА-Яа-я]", nm[1]):
                    ref, name = nm[0].strip(), nm[1].strip()
            if not name:
                cur = None
                continue
            cur = PrecedentDraft(name=name)
            if ref:
                cur.charges["pos_ref"] = ref
            if mp.group(2):
                cur.charges["norm_ref"] = mp.group(2).strip()
            for c in texts[1:]:
                um = re.match(r"^за\s+(\S+)", c.lower())
                if um:
                    cur.unit = um.group(1)
            out.append(cur)
            section = "other"
            continue

        if not texts[0] and low1 in cls_map:
            section = cls_map[low1]
            continue
        if low1.startswith("допълнителни"):
            continue

        mv = re.match(r"^върху\s+(\w+)", low1)
        if mv and cur is not None:
            c = cls_map.get(mv.group(1), "other")
            charges = cur.charges.setdefault(
                c, {"qty": None, "amount": None, "overhead_pct": None}
            )
            if nums[3] is not None:
                charges["overhead_pct"] = nums[3]
            if nums[6] is not None:
                charges["amount"] = nums[6]
            continue

        if low1.startswith("преки") and cur is not None:
            cur.direct_total = _dec(nums[6])
            continue
        if low1.startswith("доставно") and cur is not None:
            cur.charges["delivery"] = {
                "overhead_pct": nums[3],
                "amount": _dec(nums[6]),
            }
            continue
        if low1.startswith("печалба") and cur is not None:
            if nums[3] is not None:
                cur.charges["profit_pct"] = nums[3]
            continue
        if low1.startswith("общо") and cur is not None:
            v = _dec(nums[6])
            if v is not None:
                cur.total = v
            continue

        # resource row: [code] | name | unit | qty | koef | rate | amount
        if (
            cur is not None
            and texts[1]
            and re.search(r"[A-Za-zА-Яа-я]", texts[1])
            and nums[3] is not None
            and nums[5] is not None
        ):
            cur.resources.append(
                {
                    "cls": section,
                    "code": texts[0] or None,
                    "name": texts[1],
                    "unit": texts[2] or None,
                    "qty": nums[3],
                    "koef": nums[4] if nums[4] is not None else 1.0,
                    "rate": nums[5],
                    "amount": nums[6],
                }
            )
            continue

        # stray c0 text rows between blocks are (wrapped) analysis names
        if texts[0] and re.search(r"[A-Za-zА-Яа-я]", texts[0]) and not re.match(
            r"^(анализни цени|осн\.|\[\d+\])", low0
        ):
            name_parts.append(texts[0])

    return out


_LG_HDR = {
    "qty": {"р.н.", "рн", "р. н.", "количество", "кол.", "кол", "кол-во", "в.н", "в.н."},
    "rate": {"цена", "ед.цена", "ед. цена", "ед цена"},
    "koef": {"коеф", "коеф.", "коефициент", "к", "к."},
    "amount": {"ст-ст", "ст-ст.", "стойн", "стойн.", "стойност", "стойност лв", "сума"},
    "name": {"име", "наименование", "наимен.", "смр", "описание", "ресурс", "ресурси"},
    "unit": {"мярка", "ед.мярка", "ед. мярка", "ед мярка", "м-ка", "мерка"},
    "marker": {"ном.", "ном", "№", "no"},
    "ref": {"пр.ном.", "шифър", "основание", "код"},
}
_LG_TOTAL = re.compile(
    r"^(общо за работата|обща цена|обща стойност|всичко|крайна цена|общо\s*евро|общо\s*eur|общо разходи)\b"
)
_LG_UNIT_TOK = re.compile(
    r"^(м[²23]?|км|кв\.?м|куб\.?м|т|тон|кг|гр|бр\.?|ч\.?ч\.?|мсм|компл?\.?|лм|л\.?м\.?|м\.?п\.?|час|ден|%)$",
    re.I,
)


_L2C = str.maketrans(
    {"a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х", "y": "у",
     "A": "А", "E": "Е", "O": "О", "P": "Р", "C": "С", "X": "Х", "Y": "У"}
)
_OCROP_OPEN = re.compile(
    r"^\s*(\d{1,3})\s*[.,\)]\s*(\S.{4,}?)\s*[-–—=]\s*"
    r"([A-Za-zА-Яа-я0-9²³./]{1,10})\s*$"
)
_OCR_UNIT = {
    "м": "м", "m": "м", "м2": "м2", "m2": "м2", "м²": "м2",
    "м3": "м3", "m3": "м3", "м³": "м3", "кг": "кг", "kg": "кг",
    "т": "т", "t": "т", "бр": "бр", "бp": "бр", "mp": "бр",
    "ч.ч": "чч", "чч": "чч", "мсм": "мсм", "км": "км", "лм": "лм",
}
_OCR_NUMCHAR = re.compile(r"^[0-9.,\-oOіІiIlLsSоОзЗ]+$")
_OCR_SEC = ("труд", "материали", "механизация", "услуги", "транспорт", "комплекти")


def _ocr_numtok(tok: str):
    if not _OCR_NUMCHAR.match(tok) or not re.search(r"[0-9]", tok):
        return None
    t = tok.translate(str.maketrans("oOіІiIlLsSоОзЗ", "0011i111550033"))
    return _num(t)


def parse_pdf_lines_ocr(lines: Iterable[str]) -> list[PrecedentDraft]:
    """Grammar for OCR'd scans of the 'N.<name> -<unit>' printout grid
    ('АНАЛИЗ НА ЕДИНИЧНИТЕ ЦЕНИ'): resource rows 'name | qty | rate | amt',
    sections ТРУД/МАТЕРИАЛИ/МЕХАНИЗАЦИЯ, 'обща цена … евро' totals.
    Cyrillic OCR noise is tolerated via lookalike folding + stem matching."""
    import difflib

    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    pending: str | None = None  # wrapped opener: 'N. <name>' w/o unit tail

    for raw in lines:
        # salvage text after leaked tesseract TSV metadata columns
        line = re.sub(r"^(?:\d+(?:\.\d+)?\t)+", "", raw)
        line = re.sub(r"^[|}\]\\_\s]+", "", line).strip()
        if not line:
            continue
        if re.fullmatch(r"\d{1,3}\.?", line) and (cur is not None or pending is not None):
            pending = pending or ""
            continue
        low = line.lower().translate(_L2C)
        toks = [t for t in re.split(r"[|\[\]{}\s]+", line) if t]
        nums = [v for v in (_ocr_numtok(t) for t in toks) if v is not None]

        m = _OCROP_OPEN.match(line)
        if not m and pending is not None:
            # 'N. <name…' wrapped: the tail line ends '- <unit>'
            mm = re.match(
                r"^(.*?)[-–—=]\s*([A-Za-zА-Яа-я0-9²³./]{1,10})\s*$", line
            )
            if mm and mm.group(2).lower() in _OCR_UNIT:
                tail = re.sub(r"\s+", " ", (pending + " " + mm.group(1))).strip(" ,.-")
                cur = PrecedentDraft(
                    name=tail, unit=_OCR_UNIT[mm.group(2).lower()]
                )
                out.append(cur)
                section = "other"
                pending = None
                continue
            pending = None
        if m:
            name = re.sub(r"\s+", " ", m.group(2)).strip(" ,.-")
            unit = _OCR_UNIT.get(m.group(3).lower(), m.group(3).lower())
            if re.search(r"[А-Яа-яA-Za-z]", name):
                cur = PrecedentDraft(name=name, unit=unit)
                out.append(cur)
                section = "other"
                continue
        elif not nums:
            pm = re.match(r"^\s*(\d{1,3})\s*[.,\)]\s*(\S.{4,})$", line)
            if pm and re.search(r"[А-Яа-яA-Za-z]", pm.group(2)):
                pending = pm.group(2)
                continue

        if cur is None:
            continue

        if "мярка" in low or ("норми" in low and "цен" in low):
            continue

        if "евро" in low and nums:
            cur.total = nums[-1]
            continue
        if "общ" in low and ("цен" in low or "ена" in low) and nums:
            cur.total = nums[-1]
            continue

        # section labels — fuzzy: transliterated stems vs canonical words
        first = next((w for w in re.findall(r"[а-я]+", low) if len(w) >= 4), "")
        if first:
            best = max(
                _OCR_SEC, key=lambda s: difflib.SequenceMatcher(None, first, s).ratio()
            )
            if difflib.SequenceMatcher(None, first, best).ratio() >= 0.6:
                section = best
                continue

        if "всичко" in low:
            continue
        if "начисл" in low or "печалб" in low:
            if nums:
                cur.charges["profit"] = {"amount": nums[-1]}
            continue
        if "доставн" in low or "складов" in low:
            if nums:
                cur.charges["delivery"] = {"amount": nums[-1]}
            continue
        if "допълнителн" in low or low.startswith("доп.р"):
            continue
        if "сбор" in low or ("всичко" in low and "преки" in low):
            if nums:
                cur.direct_total = nums[-1]
            continue

        # resource row: name = alpha text before first numeric token
        if len(nums) >= 2:
            mt = re.search(r"[0-9]", line)
            nm = re.sub(r"[|\[\]{}_]+", " ", line[: mt.start()] if mt else line).strip(" ,.-")
            if nm and re.search(r"[А-Яа-яA-Za-z]", nm):
                qty = nums[-3] if len(nums) >= 3 else nums[0]
                rate = nums[-2] if len(nums) >= 3 else nums[-1]
                amt = nums[-1] if len(nums) >= 3 else None
                cur.resources.append(
                    {"name": nm, "unit": None, "qty": qty, "rate": rate,
                     "koef": None, "amount": amt, "cls": section}
                )
    return [
        d
        for d in out
        if d.name
        and ((d.total or 0) > 0 or any((r.get("amount") or 0) > 0 for r in d.resources))
    ]


_DOCX_AN = re.compile(r"^\s*анализ\s+(\d+)\s*$", re.IGNORECASE)
_DOCX_CLS = {
    "труд": "labor",
    "материал": "materials",
    "механиз": "machines",
    "услуг": "services",
    "транспорт": "transport",
}
_DOCX_UNIT = re.compile(
    r"^(м[²23]?|кв\.?м|куб\.?м|т|тон|кг|гр|бр\.?|ч\.?ч\.?|мсм|компл?\.?|лм|л\.?м\.?|"
    r"л|м\.?п\.?|час|ден|%|kg|m2|m3)$",
    re.IGNORECASE,
)
_DOCX_ZA_UNIT = re.compile(r"^за\s*\d+[\.,]?\d*\s+(\S+)", re.IGNORECASE)
_DOCX_SEK = re.compile(r"^сек\s*\S+", re.IGNORECASE)
_DOCX_NAME_BAN = re.compile(
    r"^(показатели|часова|допълн|доставно|складов|печалба|всичко|общо|сбор|"
    r"крайна|единична|за\s|сек\b|материал|труд|механиз|услуг|транспорт|доп\.?|"
    r"р\.?\s*н|наименование|основание|анализ|част|обект|сметка|участък|етап|"
    r"позиция|поз\.?|раздел|таблица|всичк|свързан|изискван|включително)",
    re.IGNORECASE,
)
# 'IV.ЧАСТ …' — a leading roman numeral is a section marker; the ban
# check must see the word after it
_DOCX_ROMAN = re.compile(r"^[ivxІХLCDM]+[\.\s]+", re.IGNORECASE)


def _docx_firm_table_opener(trows):
    """Firm-analysis signature at a table's head (of279539 family): one or
    more merged name rows, then a 'за 1 <unit>' unit line and an optional
    'СЕК <шиф>' norm anchor, then the р.н./цена/ст-ст column header or a
    section label. Returns (name, unit, jifwr, consumed_rows) or None — a
    table whose head is resource/section rows is a continuation of the
    previous analysis and returns None so its rows flow into ``cur``."""
    name_parts: list[str] = []
    unit = ""
    jifwr = ""
    consumed = 0
    for i, cells in enumerate(trows[:10]):
        uniq = {c for c in cells if c}
        joined = " ".join(c.lower() for c in cells if c)
        if not joined:
            continue
        mu = _DOCX_ZA_UNIT.match(joined)
        if mu and len(uniq) <= 2:
            unit = mu.group(1)
            consumed = i + 1
            continue
        if _DOCX_SEK.match(joined):
            jifwr = (next(iter(uniq)) if len(uniq) == 1 else cells[0]).split("\n")[
                0
            ].strip()
            consumed = i + 1
            continue
        if re.search(r"р\.?\s*н|наименование|ст-ст|коеф", joined):
            consumed = i + 1  # header row — consume, normal loop skips it anyway
            break
        if len(uniq) == 1:
            txt = next(iter(uniq))
            low = txt.lower().rstrip(":")
            # bare jifwr anchor row — '8101101100 survives the export
            # with the Excel text-marker apostrophe
            if re.match(r"^'?\d{6,}$", txt.strip()):
                jifwr = txt.strip().lstrip("'")
                consumed = i + 1
                continue
            stem = re.sub(r"^[ivxі]+\s*[.\s]\s*", "", low).split()
            if stem and any(stem[0].startswith(s) for s in _DOCX_CLS):
                consumed = i  # leave the section row for the normal loop
                break
            if len(txt) >= 8 and re.search(r"[а-я]", low) and not _DOCX_NAME_BAN.match(low):
                name_parts.append(txt.strip())
                consumed = i + 1
                continue
        # wrapped-name row carrying the unit in a separate cell
        # ('1  свързани с това разходи | м2 | …') — the name tail and
        # the unit land together; name fragments so far prepend it
        elif len(cells) >= 2:
            u_cell = next(
                (c.strip() for c in cells[1:] if _DOCX_UNIT.match(c.strip())),
                None,
            )
            lead_alpha = [
                c.strip()
                for c in cells
                if len(c.strip()) >= 5 and re.search(r"[а-я]", c.lower())
            ]
            if u_cell and lead_alpha and name_parts:
                name_parts.append(" ".join(lead_alpha))
                unit = unit or u_cell
                consumed = i + 1
                continue
        if name_parts:
            break
    if name_parts and (unit or jifwr):
        return " ".join(name_parts), unit, jifwr, consumed
    return None


def _docx_name_candidate(text: str) -> bool:
    """True when a body paragraph can be a firm-family analysis name:
    long alpha text that is not a section label, param row, closer, unit
    line, СЕК row, or a numbered 'N name' opener (that family is handled
    upstream)."""
    low = text.lower()
    return (
        len(text) >= 10
        and "\t" not in text
        and re.search(r"[а-я]", low) is not None
        and _DOCX_NAME_BAN.match(low) is None
        and _DOCX_NAME_BAN.match(_DOCX_ROMAN.sub("", low)) is None
        and not re.match(r"^\d", text)
    )


def _docx_para_unit_ahead(ch, doc) -> str:
    """Look at the next few paragraph siblings for a 'за 1 <unit>' line —
    the second half of the firm-family para opener."""
    from docx.text.paragraph import Paragraph

    seen = 0
    for sib in ch.itersiblings():
        if not sib.tag.endswith("}p"):
            return ""
        text = Paragraph(sib, doc).text.strip()
        if not text:
            continue
        seen += 1
        if seen > 3:
            return ""
        m = _DOCX_ZA_UNIT.match(text.lower())
        return m.group(1) if m else ""
    return ""


def load_analyses_docx(path: str) -> list[PrecedentDraft]:
    """Word-converted analysis documents (merged scans → docx). Mixed
    families in one stream:
      * 'Анализ N' caption paras + resource tables (name = index label)
      * para openers 'N <name>\\t<unit>' + 'ОСНОВАНИЕ СЕК <ref>' + table
      * table openers 'N | name | unit | …' with sections/totals inside
      * continuation tables that start mid-analysis
    Row classifier is position-based (first-alpha cell, numeric run), so
    column order differences between bidder templates don't matter."""
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = docx.Document(path)
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"

    def _close():
        nonlocal cur
        if cur is not None and (
            (cur.total or 0) > 0 or any((r.get("amount") or 0) > 0 for r in cur.resources)
        ):
            out.append(cur)
        cur = None

    def _open(name: str, unit: str = "", jifwr: str = ""):
        nonlocal cur, section
        _close()
        cur = PrecedentDraft(name=name.strip(" ,.-"), unit=unit, jifwr=jifwr)
        section = "other"

    want_name = False

    def _row(cells: list[str]) -> None:
        """One analysis row, shared by table rows and tab-joined body
        paragraphs (the of279539 export spills analysis fragments out of
        their tables into plain paragraphs)."""
        nonlocal cur, section, want_name
        if not any(cells):
            return
        # merged row: every non-empty cell identical → single label text
        uniq = {c for c in cells if c}
        if len(uniq) == 1:
            cells = [next(iter(uniq))]
        lows = [c.lower() for c in cells]
        joined = " ".join(lows)

        # 'АНАЛИЗ № N' merged title → opener; the next label row is
        # the position name for this family. Exports that keep the
        # name on the SAME row ('Анализ №68\t<name>\t<unit>' or even
        # 'Анализ №68 <name>' inside one cell) must not lose it.
        man = re.match(r"^анализ\s*№?\s*(\d+)", joined)
        if man:
            tail_cells = []
            for c in cells[1:]:
                c = c.strip()
                if not c:
                    continue
                if re.match(r"^№?\s*\d+$", c):
                    continue  # 'Анализ | №6 | 8 | …' - number split across cells
                if re.match(
                    r"^(р\.?\s*н|цена|ст-ст|кол\.?|количество|ед\.?\s*м)$",
                    c.lower(),
                ):
                    continue  # column headers riding the same row
                if c.lower().rstrip(": ") in _DOCX_CLS:
                    continue  # 'ТРУД :' section label in the same row
                tail_cells.append(c)
            lead = re.match(
                r"^\s*анализ\s*№?\s*\d+\s*[:\-–—]?\s*(.+)$",
                cells[0],
                re.IGNORECASE | re.S,
            )
            if lead:
                tail_cells.insert(0, lead.group(1).strip())
            unit = ""
            unit_i = next(
                (k for k, c in enumerate(tail_cells) if _DOCX_UNIT.match(c)),
                None,
            )
            if unit_i is not None:
                unit = tail_cells.pop(unit_i)
            if tail_cells:
                _open(" ".join(tail_cells), unit)
            else:
                _open(f"Анализ {int(man.group(1))}")
                want_name = True
            return
        # bare unit line right after an opener ('Анализ №69 <name>' then
        # 'м' on the next line) — attach while the analysis head is fresh
        if (
            len(cells) == 1
            and cur is not None
            and not cur.unit
            and not cur.resources
            and not cur.charges
            and cur.total is None
            and _DOCX_UNIT.match(cells[0].strip())
        ):
            cur.unit = cells[0].strip()
            return
        # bare jifwr row in an analysis head ('8101101100 — the Excel
        # text-marker apostrophe survives the export) anchors the norm
        if (
            cur is not None
            and not cur.jifwr
            and not cur.resources
            and len(cells) == 1
            and re.match(r"^'?\d{6,}$", cells[0].strip())
        ):
            cur.jifwr = cells[0].strip().lstrip("'")
            return
        if want_name and cur is not None and len(cells) == 1:
            nm = cells[0].strip()
            # the row may carry its own position number ('9 Изкоп …')
            nm = re.sub(r"^\d{1,4}\s*[.,\)]?\s*", "", nm)
            if (
                len(nm) >= 5
                and re.search(r"[а-яa-z]", nm.lower())
                and not re.match(r"^анализ", nm.lower())
                and not _DOCX_NAME_BAN.match(nm.lower())
                and not _DOCX_NAME_BAN.match(_DOCX_ROMAN.sub("", nm.lower()))
                and not any(st in nm.lower() for st in _DOCX_CLS)
            ):
                cur.name = re.sub(r"\s+", " ", nm)
            want_name = False
            return

        first_alpha = next(
            (i for i, c in enumerate(lows) if re.search(r"[а-яa-z]", c)), None
        )
        nums_idx = [
            i
            for i, c in enumerate(cells)
            if _num(c.replace("€", "").replace("%", "").strip()) is not None
        ]
        c0i = _num(cells[0])

        # firm family: 'за 1 <unit>' unit line + 'СЕК <шиф>' anchor rows
        # inside an already-open analysis (continuation tables repeat the
        # head on split tables)
        mu = _DOCX_ZA_UNIT.match(joined)
        if mu and len(nums_idx) <= 2 and cur is not None and len(cells) <= 3:
            if not cur.unit:
                cur.unit = mu.group(1)
            return
        if _DOCX_SEK.match(joined) and cur is not None and not cur.jifwr:
            cur.jifwr = cells[0].split("\n")[0].strip()

        # column headers — skip
        if joined and all(
            t in joined or not t for t in ()
        ) and re.search(
            r"наименование|мярка|количество|работна ръка|основание|ед\.\s*мярка",
            joined,
        ) and (
            "ст-ст" in joined or "цена" in joined or "норма" in joined
            or "кол" in joined
        ):
            if not re.search(r"\d{2,}", joined):
                return
        if re.search(r"р\.?\s*н", joined) and "ст-ст" in joined:
            return  # 'р.н. | цена | коеф. | ст-ст' firm header

        # position opener: marker cell (int / 'фирмен анализ' / шифър /
        # dotted code) + exactly one long-alpha name cell + a unit-token
        # cell (c2 or last col) + no money
        markerish = c0i is not None or re.match(
            r"^(фирмен|шифър|сек\b|\d+(\.\d+)+|№)", lows[0]
        )
        if markerish and len(nums_idx) <= 1 and (not nums_idx or nums_idx == [0]):
            name_i = unit_i = None
            for i in range(1, len(cells)):
                if _DOCX_UNIT.match(cells[i]):
                    unit_i = unit_i if unit_i is not None else i
                elif len(cells[i]) >= 5 and re.search(r"[а-яa-z]", lows[i]):
                    if name_i is None:
                        name_i = i
            if name_i and unit_i:
                _open(cells[name_i], cells[unit_i])
                return

        # section labels
        fa_txt = lows[first_alpha].rstrip(":") if first_alpha is not None else ""
        fa_words = re.sub(r"^[ivxі]+\s*[.\s]\s*", "", fa_txt).split() if fa_txt else []
        fa_stem = fa_words[0] if fa_words else ""
        matched_cls = next(
            (cls for stem, cls in _DOCX_CLS.items() if fa_stem.startswith(stem)),
            None,
        )
        if matched_cls and len(nums_idx) <= 1:
            section = matched_cls
            return

        # totals / ladder — 'всичко' only counts when a number follows
        # directly (bare 'ВСИЧКО: 957,63' closers), not 'всичко <cls>' sums
        if re.search(
            r"крайна цена|обща цена|доставна цена|единична цена|за работата|"
            r"\bсбор\b|цена за\s|всичко[:\s]*[\d€]|всичко\s*без\s*ддс|^общо\s*$",
            joined,
        ):
            if nums_idx and cur is not None:
                cur.total = _num(
                    cells[nums_idx[-1]].replace("€", "").replace("%", "")
                )
            return
        if "всичко" in joined and "преки" in joined:
            if nums_idx and cur is not None:
                cur.direct_total = _num(
                    cells[nums_idx[-1]].replace("€", "").replace("%", "")
                )
            return
        if "печалба" in joined:
            if nums_idx and cur is not None:
                vs = [
                    _num(cells[i].replace("€", "").replace("%", ""))
                    for i in nums_idx
                ]
                cur.charges["profit"] = {
                    "pct": vs[0] if len(vs) > 1 else None,
                    "amount": vs[-1],
                }
            return
        if "допълнителн" in joined or re.match(r"^доп", fa_txt):
            if nums_idx and cur is not None:
                vs = [
                    _num(cells[i].replace("€", "").replace("%", ""))
                    for i in nums_idx
                ]
                cur.charges.setdefault("overheads", []).append(
                    {"label": cells[first_alpha], "amount": vs[-1]}
                )
            return
        if "доставно" in joined or "складов" in joined:
            if nums_idx and cur is not None:
                cur.charges["delivery"] = {
                    "amount": _num(cells[nums_idx[-1]].replace("€", ""))
                }
            return
        if fa_txt == "общо":
            if nums_idx and cur is not None:
                cur.direct_total = _num(
                    cells[nums_idx[-1]].replace("€", "").replace("%", "")
                )
            return
        if joined.startswith("общо") or "всичко" in joined or "сбор" in joined:
            return  # section sums — evidence, not needed
        if re.search(r"ед\.?\s*цена|единична цена|за 1\s*ед", joined):
            if cur is not None and not cur.unit and first_alpha is not None:
                m2 = re.search(
                    r"(м[²23]?|кв\.?м|куб\.?м|бр\.?|ч\.?ч\.?|мсм|компл?\.?|лм|кг|т|л)",
                    joined,
                )
                if m2:
                    cur.unit = m2.group(1)
            return

        # %-labeled surcharge rows ('материали 8% 23 1,84' under
        # 'ДОП.РАЗХОДИ:') — overhead charges, not resources.
        if (
            first_alpha is not None
            and cur is not None
            and len(nums_idx) >= 2
            and any(
                re.match(r"^\d+[\.,]?\d*\s*%$", c.strip()) for c in cells if c
            )
            and re.match(
                r"^(материал|труд|механиз|услуг|доп|транспорт|м-?ция|мех)", fa_txt
            )
        ):
            cur.charges.setdefault("overheads", []).append(
                {
                    "label": cells[first_alpha],
                    "amount": _num(
                        cells[nums_idx[-1]].replace("€", "").replace("%", "")
                    ),
                }
            )
            return

        # resource row: alpha name + >=2 numerics
        if first_alpha is not None and len(nums_idx) >= 2 and cur is not None:
            vals = [
                _num(cells[i].replace("€", "").replace("%", "").strip())
                for i in nums_idx
            ]
            unit = ""
            for c in cells[first_alpha + 1 :]:
                if _DOCX_UNIT.match(c):
                    unit = c
                    break
            if c0i is not None and first_alpha > 0 and float(c0i).is_integer():
                vals = vals[1:]  # drop a leading р.н. index column
            amt = vals[-1]
            qty = vals[0]
            rate = vals[1] if len(vals) >= 3 else None
            koef = vals[2] if len(vals) >= 4 else None
            if amt and amt > 0:
                cur.resources.append(
                    {
                        "name": cells[first_alpha],
                        "unit": unit or None,
                        "qty": qty,
                        "rate": rate,
                        "koef": koef,
                        "amount": amt,
                        "cls": section,
                    }
                )
    pending_names: list[str] = []
    for ch in doc.element.body.iterchildren():
        if ch.tag.endswith("}p"):
            text = Paragraph(ch, doc).text.strip()
            if not text:
                continue
            m = _DOCX_AN.match(text)
            if m:
                pending_names.clear()
                _open(f"Анализ {int(m.group(1))}")
                continue
            mo = re.match(r"^ОСНОВАНИЕ\s+(.+)$", text, re.IGNORECASE)
            if mo and cur is not None:
                pending_names.clear()
                cur.jifwr = cur.jifwr or mo.group(1).strip()
                continue
            # 'N <name>	<unit>' / 'N <name> - <unit>' para openers
            parts = [p.strip() for p in re.split(r"	|(?<=\S)\s+-\s+", text) if p.strip()]
            if len(parts) >= 2 and _DOCX_UNIT.match(parts[-1]):
                hd = re.match(r"^(\d{1,4})\s*[.,\)]?\s*(\S.*)$", parts[0])
                if hd and re.search(r"[А-Яа-яA-Za-z]", hd.group(2)):
                    pending_names.clear()
                    _open(hd.group(2), parts[-1])
                    continue
            # firm family in paragraph form (spilled out of its tables):
            # tab-joined rows feed the shared row classifier, 'за 1 <u>' /
            # 'СЕК <шиф>' single paras set unit/anchor, a name candidate
            # followed by a 'за' line opens a new analysis
            if "	" in text:
                cells = [p.strip() for p in text.split("	") if p.strip()]
                # wrapped name: pending fragments + this row's head cells
                # + a unit token at the tail open the analysis whole
                # ('Направа фундамент за комуникационен' then
                # 'шкаф 450/350\tбр')
                if pending_names and cells and _DOCX_UNIT.match(cells[-1]):
                    head = [c for c in cells[:-1] if not _num(c)]
                    _open(" ".join(pending_names + head), cells[-1])
                    pending_names.clear()
                    continue
                pending_names.clear()
                _row(cells)
                continue
            if _DOCX_ZA_UNIT.match(text) or _DOCX_SEK.match(text):
                pending_names.clear()
                _row([text])
                continue
            if _docx_name_candidate(text):
                u = _docx_para_unit_ahead(ch, doc)
                if u:
                    _open(" ".join(pending_names + [text]), u)
                    pending_names.clear()
                    continue
                if len(pending_names) < 2:
                    pending_names.append(text)
            else:
                pending_names.clear()
            _row([text])
            continue
        if not ch.tag.endswith("}tbl"):
            continue
        pending_names.clear()

        trows = [[c.text.strip() for c in r.cells] for r in Table(ch, doc).rows]
        opener = _docx_firm_table_opener(trows)
        if opener:
            _open(opener[0], opener[1], opener[2])
            trows = trows[opener[3] :]
        i = 0
        while i < len(trows):
            cells = trows[i]
            # mid-table firm opener: a lone name row followed by a
            # 'за 1 <unit>' unit line starts the next analysis inside
            # the same table
            uniq = {c for c in cells if c}
            if len(uniq) == 1:
                # gather up to 3 consecutive lone-name rows — a wrapped
                # analysis name lands one line per row before the
                # 'за 1 <unit>' unit line
                name_parts: list[str] = []
                j = i
                while j < len(trows) and len(name_parts) < 3:
                    u2 = {c for c in trows[j] if c}
                    if len(u2) != 1:
                        break
                    t2 = next(iter(u2))
                    if not _docx_name_candidate(t2):
                        break
                    name_parts.append(t2)
                    j += 1
                if name_parts and j < len(trows):
                    nxt_uniq = {c for c in trows[j] if c}
                    nxt = " ".join(c.lower() for c in trows[j] if c)
                    mu2 = _DOCX_ZA_UNIT.match(nxt)
                    if mu2 and len(nxt_uniq) <= 2:
                        _open(" ".join(name_parts), mu2.group(1))
                        i = j + 1
                        continue
            _row(cells)
            i += 1
    _close()
    # Multi-table PDF->DOCX exports (e.g. pdf1extract.docx, pdf2extract.docx)
    # split continuous 6/7-column analysis books into one Word table per PDF page.
    if len(doc.tables) >= 20 and len(out) < len(doc.tables) // 5:
        def _clean_docx_cell(s: str) -> str:
            s = s.strip().replace("\n", " ")
            if re.fullmatch(r"-?\d[\d\s]*[.,]\d+", s):
                s = re.sub(r"\s+", "", s).replace(",", ".")
            return s

        rows_7_nonum: list[list[str]] = []
        rows_7_kcc: list[list[str]] = []
        rows_6_poz: list[list[str]] = []
        for tbl in doc.tables:
            t_rows = [[_clean_docx_cell(c.text) for c in r.cells] for r in tbl.rows]
            if not t_rows:
                continue
            flat_txt = " ".join(" ".join(r) for r in t_rows[:5]).lower()
            ncols = len(t_rows[0])
            if ncols == 7:
                if (
                    any(re.match(r"^n\.\d+", r[0].lower()) for r in t_rows if r)
                    or ("шифър" in flat_txt and "к-во" in flat_txt)
                ):
                    rows_7_kcc.extend(t_rows)
                elif (
                    "р.н." in flat_txt
                    or "материали:" in flat_txt
                    or "механизация :" in flat_txt
                    or "доп.разходи" in flat_txt
                    or "обща цена" in flat_txt
                    or rows_7_nonum
                ):
                    rows_7_nonum.extend(t_rows)
            elif ncols in (5, 6):
                if (
                    "анализ позиция" in flat_txt
                    or "всичко труд" in flat_txt
                    or "всичко материали" in flat_txt
                    or (
                        "рекапитулация" in flat_txt
                        and (
                            "печалба" in flat_txt
                            or "обща стойност" in flat_txt
                            or "дср" in flat_txt
                        )
                    )
                ):
                    for r in t_rows:
                        if len(r) == 5:
                            r = [r[0], r[1], "", r[2], r[3], r[4]]
                        if r[0] and all(x == r[0] for x in r):
                            r = ["", r[0], "", "", "", ""]
                        elif r[0] and r[0] == r[1] == r[2] and r[-1] != r[0]:
                            r = ["", r[0], "", "", "", r[-1]]
                        rows_6_poz.append(r)
        stream_out: list[PrecedentDraft] = []
        if rows_7_nonum:
            stream_out.extend(parse_analysis_rows_nonum(rows_7_nonum))
        if rows_7_kcc:
            stream_out.extend(parse_analysis_rows_kcc(rows_7_kcc))
        if rows_6_poz:
            norm6 = _norm_labeled_grid(rows_6_poz)
            if norm6 is not None:
                stream_out.extend(parse_analysis_rows_kcc2(norm6))
        stream_real = [
            d
            for d in stream_out
            if d.name and ((d.total is not None and d.total > 0) or d.resources)
        ]
        if len(stream_real) > len(out):
            return stream_real
    return out



def _norm_labeled_grid(rows):
    """Column-inference normalizer for 'labeled section' analysis grids that
    ship the same semantic shape under different column orders (пр.ном.,
    %ДСР, основание extras; bare sub-headers; roman-numeral sections).
    Returns rows rewritten to the kcc2 column shape, or None when no
    qty/rate/amount header signature exists."""
    rows = [tuple(r) for r in rows]
    colmap = None
    header_row = None
    for i, r in enumerate(rows[:400]):
        cols = [str(c).strip().lower().rstrip(":") if c is not None else "" for c in r]
        found = {}
        for idx, cell in enumerate(cols):
            for k, toks in _LG_HDR.items():
                if cell in toks and k not in found:
                    found[k] = idx
        strong = sum(1 for k in ("qty", "rate", "amount") if k in found)
        if strong >= 2 and ("name" in found or "unit" in found):
            colmap = dict(found)
            if "name" not in colmap and colmap.get("unit", 0) >= 1:
                colmap["name"] = colmap["unit"] - 1
            header_row = i
            break
        if strong >= 3 and colmap is None:
            # bare 'р.н.|цена|коеф|ст-ст.' sub-header: name/unit live two
            # columns left of р.н.
            q = found.get("qty")
            if q is not None and q >= 2:
                colmap = dict(found)
                colmap["unit"] = q - 1
                colmap["name"] = q - 2
                header_row = i
                break
    if colmap is None:
        return None

    mi = colmap.get("marker")
    ni, ui = colmap.get("name"), colmap.get("unit")
    qi, ri = colmap.get("qty"), colmap.get("rate")
    ki, ai, fi = colmap.get("koef"), colmap.get("amount"), colmap.get("ref")

    def _cell(r, i):
        return r[i] if i is not None and i < len(r) else None

    out = []
    for r in rows:
        n = max(len(r), 9)
        cells = list(r) + [None] * (n - len(r))
        texts = [str(c).strip() if c is not None else "" for c in cells]
        lows = [t.lower() for t in texts]
        joined = " ".join(t for t in lows if t)

        # banners keep c0 so the kcc2 'анализ' opener sees them
        if re.match(r"^анализи?\b|^анализ\s*№", joined) and (
            not any(_num(c) is not None for c in cells)
            or texts[0].lower().startswith("анализ")
        ):
            out.append((texts[0] or next((t for t in texts if t), ""),) + (None,) * 8)
            za_hdr = re.search(r"\bза\s+(?:1(?:\.0)?\s+)?(\S+)\b", joined)
            if za_hdr and _LG_UNIT_TOK.match(za_hdr.group(1)):
                out.append((f"за 1 {za_hdr.group(1)}",) + (None,) * 8)
            continue

        qty_v, rate_v = _num(_cell(r, qi)), _num(_cell(r, ri))
        amt_v = _num(_cell(r, ai))
        koef_v = _num(_cell(r, ki))
        name_v = texts[ni] if ni is not None else ""
        unit_v = texts[ui] if ui is not None else ""
        mark_v = texts[mi] if mi is not None else texts[0]
        ref_v = texts[fi] if fi is not None else ""

        # the colmap header row itself / repeated sub-headers
        if sum(
            1
            for grp in ("qty", "rate", "amount", "koef")
            if colmap.get(grp) is not None
            and colmap[grp] < len(lows)
            and lows[colmap[grp]] in _LG_HDR[grp]
        ) >= 2:
            if name_v and name_v.lower().strip() in _KCC_CLASS:
                out.append((None, name_v.strip()) + (None,) * 7)
            else:
                out.append(("ном.", "име", "мярка") + (None,) * 6)
            continue

        # 'за 1 <unit>' rows (incl. split 'за','м2' or 'за 1','бр' cells)
        za = re.search(r"\bза\s+(?:1(?:\.0)?\s+)?(\S+)\b", joined)
        if za and _LG_UNIT_TOK.match(za.group(1)) and qty_v is None and rate_v is None:
            out.append((f"за 1 {za.group(1)}",) + (None,) * 8)
            continue

        # resource rows: name + unit + qty + rate
        if (
            name_v
            and re.search(r"[A-Za-zА-Яа-я]", name_v)
            and qty_v is not None
            and rate_v is not None
        ):
            out.append(
                (mark_v, name_v, unit_v, _cell(r, qi), _cell(r, ri),
                 _cell(r, ki), _cell(r, ai), ref_v)
            )
            continue

        # standalone шифър/ref row (digits >= 4, nothing else of substance)
        lone = re.sub(r"['\s]", "", ref_v or name_v)
        if lone.isdigit() and len(lone) >= 4 and qty_v is None and amt_v is None:
            out.append((f"шифър: {lone}",) + (None,) * 8)
            continue

        # position header: marker + name + unit, no money
        if name_v and unit_v and qty_v is None and rate_v is None and amt_v is None:
            m = mark_v.strip()
            if re.fullmatch(r"\d+(\.\d+)*", m):
                m = "N." + m
            if re.match(r"(?i)^n\.\d+(\.\d+)*$", m):
                out.append((m, name_v, unit_v) + (None,) * 6)
                continue

        # everything else: first alpha cell is a label — section/ladder
        # labels go to c1 (kcc2 reads them there), names/captions to c0
        # (the 'анализ'-banner want_name path reads c0)
        label = name_v or next((t for t in texts if re.search(r"[A-Za-zА-Яа-я]", t)), "")
        if not label:
            continue
        lab = re.sub(r"^\s*[iіIvVxX]+\s*[.\s]\s*", "", label).strip().rstrip(":").strip()
        labl = lab.lower()
        nums = [x for x in (_num(c) for c in cells) if x is not None]
        pct = koef_v if koef_v is not None else (nums[0] if nums else None)
        if labl.startswith("допълнителни разходи"):
            mm = re.search(r"(механизац\w*|материал\w*|услуг\w*|труд\w*|транспорт\w*)", labl)
            out.append((None, "доп.р." + (mm.group(1) if mm else ""), None,
                        pct, None, None, _cell(r, ai), None))
            continue
        if labl.startswith(("доставно", "начисления")):
            lab2 = "печалба" if labl.startswith("начисления") else "доставно-складови"
            out.append((None, lab2, None, pct, None, None, _cell(r, ai), None))
            continue
        if _LG_TOTAL.match(labl):
            lab2 = "общо разходи" if labl.startswith("общо разходи") else "общо евро"
            out.append((None, lab2, None, None, None, None, _cell(r, ai), None))
            continue
        if labl and (
            labl.split()[0] in _KCC_CLASS
            or labl.startswith(("общо", "сума", "сбор", "преки", "всичко", "доп.р"))
        ):
            out.append((None, lab, None, _cell(r, qi), _cell(r, ri),
                        None, _cell(r, ai), None))
            continue
        out.append((label,) + (None,) * 8)
    return out


def load_analyses_any(path: str) -> list[PrecedentDraft]:
    """Any spreadsheet analysis file: detect the layout per sheet and
    dispatch (paired-xlsx / workbook / workbook_b / gaudi-xls). Combined
    'КСС и Анализи' workbooks keep analyses on later sheets — a sheet that
    produces no drafts is skipped, never fatal."""
    _names, sheets = _read_sheet_rows(path)
    out: list[PrecedentDraft] = []
    parsers = {
        "formuli": parse_analysis_rows_formuli,
        "workbook": parse_analysis_rows_workbook,
        "workbook_b": parse_analysis_rows_workbook_b,
        "nonum": parse_analysis_rows_nonum,
        "gaudi_xls": parse_analysis_rows_gaudi_xls,
        "obrazec": parse_analysis_rows_obrazec,
        "roman": parse_analysis_rows_roman,
        "suvorovo": parse_analysis_rows_suvorovo,
        "poz": parse_analysis_rows_poz,
        "kcc": parse_analysis_rows_kcc,
        "kcc2": parse_analysis_rows_kcc2,
        "volf": parse_analysis_rows_volf,
        "acena": parse_analysis_rows_acena,
        "belimel": parse_analysis_rows_belimel,
        "anacomp": parse_analysis_rows_anacomp,
        "analc": parse_analysis_rows_analc,
        "an7": parse_analysis_rows_an7,
        "nnom": parse_analysis_rows_nnom,
        "opr": parse_analysis_rows_opr,
        "vfn": parse_analysis_rows_vfn,
        "etap": parse_analysis_rows_etap,
        "paired_xlsx": parse_analysis_rows_xlsx,
        "analizn": parse_analysis_rows_analizn,
    }
    for _sheet, rows in sheets:
        rows = _prnom_to_kcc_cols(rows)
        layout = detect_analysis_layout(rows)
        if layout == "bill":
            continue
        drafts = parsers[layout](rows)
        real = [
            d
            for d in drafts
            if d.name
            and (
                (d.total is not None and d.total > 0)
                or any(
                    (r.get("amount") or r.get("rate") or 0) > 0
                    for r in d.resources
                )
            )
        ]
        if not any(d.total is not None for d in real) and not any(
            r.get("rate") for d in real for r in d.resources
        ):
            # labeled-section grids under non-kcc column orders land as
            # total-less/skeleton drafts — retry through column inference.
            # A draft that already carries rated resources is complete
            # evidence, not a skeleton: this print format stores the
            # ед.цена on the bill sheet, not in the analysis block, so a
            # missing total must not trigger a remap that discards it.
            norm = _norm_labeled_grid(rows)
            if norm is not None:
                alt = [
                    d
                    for d in parse_analysis_rows_kcc2(norm)
                    if d.name
                    and (
                        (d.total is not None and d.total > 0)
                        or any(
                            (r.get("amount") or r.get("rate") or 0) > 0
                            for r in d.resources
                        )
                    )
                ]
                if sum(1 for d in alt if d.total is not None) or len(alt) > len(real):
                    real = alt
        out.extend(real)
    return out


def load_bill_xlsx(path: str) -> list[BillLine]:
    out: list[BillLine] = []
    _names, sheets = _read_sheet_rows(path)
    for name, rows in sheets:
        out.extend(parse_bill_rows(rows, sheet=name))
    return out


_OCR_BIN = (
    os.environ.get("TESSERACT_BIN")
    or shutil.which("tesseract")
    or r"C:\Users\ochak\AppData\Local\Programs\Tesseract-OCR\tesseract.exe"
)


def _ocr_page_lines(pg: Any, resolution: int = 200) -> list[tuple[float, str]]:
    """Scanned page → tesseract TSV → (top, text) lines. The TSV carries
    block/par/line grouping, so words reconstruct without geometry
    guessing; tops convert back to pdfplumber's top-origin points."""
    import csv
    import subprocess

    if not os.path.exists(_OCR_BIN) and shutil.which("tesseract") is None:
        return []
    im = pg.to_image(resolution=resolution).original
    buf = io.BytesIO()
    im.save(buf, "PNG")
    out = subprocess.run(
        [_OCR_BIN, "stdin", "stdout", "-l", "bul+eng", "--psm", "6", "tsv"],
        input=buf.getvalue(),
        capture_output=True,
        timeout=300,
    )
    scale = resolution / 72.0
    grouped: dict[tuple[int, int, int], list[tuple[int, int, str]]] = {}
    reader = csv.DictReader(
        io.StringIO(out.stdout.decode("utf-8", "replace")), delimiter="\t"
    )
    for row in reader:
        if row.get("level") != "5" or not (row.get("text") or "").strip():
            continue
        key = (
            int(row["block_num"]),
            int(row["par_num"]),
            int(row["line_num"]),
        )
        grouped.setdefault(key, []).append(
            (int(row["top"]), int(row["left"]), row["text"].strip())
        )
    lines: list[tuple[float, str]] = []
    for key in sorted(grouped):
        ws = sorted(grouped[key], key=lambda t: t[1])
        lines.append((min(t[0] for t in ws) / scale, " ".join(w for _, _, w in ws)))
    return lines


def _glue_count(lines: list[tuple[float, str]]) -> int:
    return sum(1 for _, t in lines if _GLUE_RUN.search(t))


# A ~22-char token without a space is not a real word — it is several words
# fused because the source font packs inter-word gaps under pdfminer's word
# split threshold ('Доставкаиполаганенаосновнипластовеоттрошенкамъкс',
# 'Неукрепенизкопш.1.0м,дълб.1.5мнатранспорт(0,50мпо').
_GLUE_RUN = re.compile(r"\S{22,}")
_GLUE_X_TOL = 1.0


def load_analyses_pdf(path: str) -> list[PrecedentDraft]:
    import pdfplumber

    pages: list[dict[str, Any]] = []
    all_lines: list[str] = []
    with pdfplumber.open(path) as pdf:
        for pg in pdf.pages:
            line_list: list[tuple[float, str]] = []
            if len(pg.chars) < 20:
                # Scanned printout — no text layer; OCR via tesseract.
                line_list = _ocr_page_lines(pg)
            if not line_list:
                try:
                    for tl in pg.extract_text_lines(strip=True, return_chars=False):
                        line_list.append((float(tl["top"]), str(tl["text"])))
                except (AttributeError, TypeError):
                    words = pg.extract_words(use_text_flow=False)
                    grouped: dict[float, list[str]] = {}
                    for w in words:
                        grouped.setdefault(round(float(w["top"])), []).append(str(w["text"]))
                    line_list = [(t, " ".join(txts)) for t, txts in sorted(grouped.items())]
            glued = _glue_count(line_list)
            if glued:
                # Re-extract at a tighter x_tolerance; keep it only if it
                # actually splits more cleanly, and apply the same tolerance
                # to the page's table cells (same font, same defect).
                try:
                    tighter = [
                        (float(tl["top"]), str(tl["text"]))
                        for tl in pg.extract_text_lines(
                            strip=True, return_chars=False, x_tolerance=_GLUE_X_TOL
                        )
                    ]
                except (AttributeError, TypeError):
                    tighter = []
                if tighter and _glue_count(tighter) < glued:
                    line_list = tighter
            all_lines.extend(t for _, t in line_list)
            tables = [
                {"top": float(tb.bbox[1]), "rows": tb.extract()}
                for tb in pg.find_tables(
                    table_settings=(
                        {"text_settings": {"x_tolerance": _GLUE_X_TOL}}
                        if glued
                        else {}
                    )
                )
            ]
            pages.append({"lines": line_list, "tables": tables})
    drafts = parse_pdf_pages(pages)
    if drafts:
        return drafts
    # 'No.N' text printouts (Анализи Етап / Пътна база) — no ruling lines,
    # the таблица never materializes, so parse the raw text stream.
    drafts = parse_pdf_lines_nonum(all_lines)
    alt = parse_pdf_lines_mix(all_lines)
    if not drafts and not alt:
        # scanned-printout grids ('N.<name> -<unit>' + '| name | qty | rate | amt')
        return parse_pdf_lines_ocr(all_lines)
    if not drafts:
        return alt
    if not alt:
        return drafts
    # both text-line grammars fired (they share 'Анализ №' banners) —
    # keep the parse with more fully-evidenced analyses; nonum wins ties
    def _rank(ds: list[PrecedentDraft]) -> tuple[int, int, int]:
        return (
            sum(1 for d in ds if (d.total or 0) > 0),
            sum(1 for d in ds if d.resources),
            len(ds),
        )

    return alt if _rank(alt) > _rank(drafts) else drafts


# ---------------------------------------------------------------------------
# layout — PDF text families that share the 'АНАЛИЗ № N' skeleton:
#   * volf-pdf (ВОЛФБАУ): 'СЕК <ref> за 1 <unit>', 'name unit qty х rate amt'
#   * belimel-pdf: 'Шифър <name?> за 1 <unit>', 'N name unit qty rate koef amt'
#   * obr22-pdf: 'АНАЛИЗ позиция № N за 1 <unit>', 'І ТРУД мярка в.н цена
#     стойност' section+labels one line, 'N name … unit qty rate amt'
#   * kpp-pdf: 'Относно: <name>', 'за 1<unit>', 'ч.ч ч.ст. к1 к2 к3 сума'
#     labels, bare-nums rows 'qty rate k1 k2 k3 amount'.
# Ladder shared: '% допълнит.р-ди' / 'доп.р-ди <cls> (%)' / 'Сбор' /
# 'ВСИЧКО ПРЕКИ' / 'ОБЩО ПРЕКИ и ДОПЪЛНИТЕЛНИ' / 'печалба (%)' /
# 'Обща цена' / 'Всичко <cls>'.
# ---------------------------------------------------------------------------

_PDFMIX_SEC = re.compile(
    r"^\s*[ivxі]*\s*[.\s]*\s*(труд|механизац\w*|материал\w*|услуги|транспорт|комплекти)\b",
    re.IGNORECASE,
)
_PDFMIX_LBL = re.compile(
    r"разходна|доставно|коефици|норма\s+ент|втн|ч\.ч\s+ч\.ст|мярка\s+в\.н|стойност|наименование\s+мярка",
    re.IGNORECASE,
)


def parse_pdf_lines_mix(lines: Iterable[str]) -> list[PrecedentDraft]:
    out: list[PrecedentDraft] = []
    cur: PrecedentDraft | None = None
    section = "other"
    want_name = False
    kkoef = False  # k1/k2/k3 column mode for the open section
    volf2 = False  # bannerless 'АНАЛИЗ НА ЦЕНИ' mode — positions end at total
    expect_name = False

    def _nums(t: str) -> list[float]:
        return [
            n
            for n in (_num(x) for x in t.split())
            if n is not None
        ]

    for raw in lines:
        line = " ".join(str(raw).split())
        if not line:
            continue
        low = line.lower()

        m = re.match(r"^анализи?\s+(?:позиция\s+)?(?:№|no)\s*\d+", low)
        if not m and re.match(r"^анализ\w*\s+на\s+цени", low):
            # 'АНАЛИЗ НА ЦЕНИ НА СМР' doc banner — positions separated by
            # 'Обща цена' totals, names are bare alpha lines
            m = True
            volf2 = True
        if m:
            cur = PrecedentDraft(name="")
            out.append(cur)
            section = "other"
            want_name = True
            kkoef = False
            mu = re.search(r"за\s+\d+(?:[.,]\d+)?\s*(\S+)\s*$", low)
            if mu:
                cur.unit = mu.group(1)
            continue
        if cur is None:
            continue

        ms = _PDFMIX_SEC.match(low)
        if ms and not _PDFMIX_LBL.search(low.replace(ms.group(0), "")):
            section = _KCC_CLASS.get(ms.group(1).rstrip("и"), "other") or "other"
            want_name = False
            kkoef = False
            continue
        if _PDFMIX_LBL.search(low) and not _nums(line):
            if "к1" in low or "к2" in low or "к3" in low:
                kkoef = True
            continue  # colmap label rows
        if re.match(r"^сек\b", low) or re.match(r"^нв\s*=", low) or re.match(r"^фирмен", low):
            mz = re.search(r"за\s+\d+(?:[.,]\d+)?\s+(\S+)", low)
            if mz:
                cur.unit = cur.unit or mz.group(1)
            cur.charges.setdefault("norm_ref", line)
            want_name = False
            continue
        if re.match(r"^шифър\b", low):
            mz = re.search(r"за\s+\d+(?:[.,]\d+)?\s+(\S+)", low)
            if mz:
                cur.unit = cur.unit or mz.group(1)
            mnm = re.match(r"^шифър\s+(.+?)\s+за\s+\d", low)
            if mnm and not cur.name:
                cur.name = mnm.group(1)
            want_name = False
            continue
        mz = re.match(r"^за\s+\d+(?:[.,]\d+)?\s*(\S+)$", low)
        if mz:
            cur.unit = cur.unit or mz.group(1)
            want_name = False
            continue
        if low.startswith("относно:"):
            cur.name = (cur.name + " " + line.split(":", 1)[1]).strip()
            want_name = True
            continue
        if low.startswith(("изпълнител", "инвеститор", "съставил")):
            continue
        if "рекапитулация" in low:
            want_name = False
            continue  # recap rows 'N <cls> <amt>' fall through as data
        # volf2: bare unit token inside a wrapped name ('…основа на\nм3\nнастилка')
        if (
            want_name
            and len(line.split()) == 1
            and line.lower().rstrip(".:") in _PDFNU_UNITS
        ):
            cur.unit = cur.unit or line.lower().rstrip(".:")
            continue
        # volf2: after a total lands, the next alpha line opens a new position
        if expect_name and re.search(r"[A-Za-zА-Яа-я]", line) and not re.match(r"^\d", line):
            if _nums(line) and not re.search(r"[A-Za-zА-Яа-я]", line.split()[0]):
                pass  # falls to resource/charge checks
            else:
                cur = PrecedentDraft(name=line)
                out.append(cur)
                section = "other"
                want_name = True
                kkoef = False
                expect_name = False
                continue
        # name wrap: alpha line not leading with a digit (names carry
        # inline measures like '0.6м'; resource/ladder rows lead with digits)
        if want_name and re.search(r"[A-Za-zА-Яа-я]", line) and not re.match(r"^\d", line):
            if not cur.name.lower().startswith(low):  # repeated name header
                cur.name = (cur.name + " " + line).strip()
            # volf2 names end with the unit token ('…настилка м')
            ntoks = cur.name.split()
            if len(ntoks) > 1 and ntoks[-1].lower().rstrip(".:") in _PDFNU_UNITS:
                if not cur.unit:
                    cur.unit = ntoks[-1].lower().rstrip(".:")
                cur.name = " ".join(ntoks[:-1])
            continue
        if want_name:
            want_name = False

        # charges + ladder
        mc = re.match(r"^(\d+(?:[.,]\d+)?)\s*%\s*доп", low)
        if mc:
            c = cur.charges.setdefault(section, {})
            c["overhead_pct"] = float(mc.group(1).replace(",", "."))
            ns = _nums(line)
            if len(ns) > 1:
                c["amount"] = ns[-1]
            continue
        if low.startswith(("доп.р", "доп. разходи", "допълнителни разходи")):
            mm = re.search(r"(труд|механизац\w*|материал\w*|услуги)", low)
            cls = _KCC_CLASS.get(mm.group(1), section) if mm else section
            c = cur.charges.setdefault(cls, {})
            ns = _nums(line)
            mpct = re.search(r"(\d+(?:[.,]\d+)?)\s*%", line)
            if mpct:
                c["overhead_pct"] = float(mpct.group(1).replace(",", "."))
            elif len(ns) >= 3:
                c["overhead_pct"] = ns[0]  # 'доп.р.<cls> (%) 30.00 2.25 1.00 0.68'
            if ns:
                c["amount"] = ns[-1]
            continue
        if re.match(r"^(дср|дсп|доставно)", low):
            ns = _nums(line)
            c = cur.charges.setdefault("materials", {})
            mpct = re.search(r"(\d+(?:[.,]\d+)?)\s*%", line)
            if mpct:
                c["overhead_pct"] = float(mpct.group(1).replace(",", "."))
            if ns:
                c["amount"] = ns[-1]
            continue
        if low.startswith(("всичко преки", "всички преки")):
            ns = _nums(line)
            if ns:
                cur.charges["stated_direct"] = ns[-1]
            continue
        if "общо преки" in low or ("преки" in low and "допълнителни" in low):
            ns = _nums(line)
            if ns:
                cur.charges["stated_subtotal"] = ns[-1]
            continue
        if low.startswith(("сбор", "разходи общо")):
            ns = _nums(line)
            if ns:
                cur.charges["stated_subtotal"] = ns[-1]
            continue
        mp = re.match(r"^(?:печалба|(\d+(?:[.,]\d+)?)\s*%\s*печалба)", low)
        if mp:
            ns = _nums(line)
            mpct = re.search(r"(\d+(?:[.,]\d+)?)\s*%", line)
            if mpct:
                cur.charges["profit_pct"] = float(mpct.group(1).replace(",", "."))
            elif ns:
                cur.charges["profit_pct"] = ns[0] * (100 if ns[0] <= 1 else 1)
            if ns:
                cur.charges["profit_amount"] = ns[-1]
            continue
        if re.match(r"^всичко\s+(труд|механизац\w*|материал\w*|услуги|транспорт)", low):
            continue  # class totals
        if re.match(r"^общо\s+(труд|механизац\w*|материал\w*|услуги|транспорт)", low):
            ns = _nums(line)
            if ns:
                cur.charges.setdefault(section, {})["class_total"] = ns[-1]
            continue
        mt = re.match(
            r"^(обща цена|обща стойност|всичко|крайна цена|общо за работата|ед\.?\s*цена)", low
        )
        if mt:
            ns = _nums(line)
            if ns:
                cur.total = _dec(ns[-1])
                expect_name = volf2  # bannerless files: next alpha line = position
            else:
                cur.charges["_want_total"] = True  # 'Обща цена :' then amount next line
            continue
        if re.match(r"^общо\b", low):
            ns = _nums(line)
            if ns:
                cur.charges["stated_subtotal"] = ns[-1]
            continue
        if cur.charges.get("_want_total"):
            toks_n = [(_num(t)) for t in line.split()]
            ns = [n for n in toks_n if n is not None]
            if ns and len(ns) == len(toks_n):  # bare-amount line only
                cur.total = _dec(ns[-1])
                cur.charges.pop("_want_total", None)
                continue

        # resources
        toks = line.split()
        # 'х'-separated: name unit qty х rate amount
        if any(t.lower() in ("х", "x", "×") for t in toks):
            cells = [t if t.lower() not in ("х", "x", "×") else "х" for t in toks]
            xi = cells.index("х")
            before = [n for n in (_num(t) for t in cells[:xi]) if n is not None]
            after = [n for n in (_num(t) for t in cells[xi:]) if n is not None]
            if before and len(after) >= 2:
                name = " ".join(
                    t for t in cells[:xi] if _num(t) is None and not re.match(r"^\d+$", t)
                ).strip()
                unit = next(
                    (t for t in cells[:xi] if t.lower() in _PDFNU_UNITS or t.lower() == "чч"),
                    None,
                )
                name = name.replace(unit or "", "").strip() or name
                cur.resources.append(
                    {
                        "cls": section,
                        "name": name,
                        "unit": unit,
                        "qty": float(before[-1]),
                        "koef": 1.0,
                        "rate": float(after[0]),
                        "amount": float(after[-1]),
                    }
                )
                continue
        ns_idx = [(i, _num(t)) for i, t in enumerate(toks)]
        nums_only = [(i, n) for i, n in ns_idx if n is not None]
        # 'N name… unit qty rate koef amount' (belimel/obr22 indexed rows)
        if (
            len(nums_only) >= 3
            and nums_only[0][0] == 0
            and any(re.search(r"[A-Za-zА-Яа-я]", t) for t in toks[1:])
        ):
            unit_i = next(
                (i for i, t in enumerate(toks) if t.lower() in _PDFNU_UNITS or t.lower() == "чч"),
                None,
            )
            name = " ".join(
                toks[1 : unit_i if unit_i else len(toks)]
            ).strip()
            name = re.sub(r"\s+\d+(?:[.,]\d+)?\s*$", "", name).strip()
            # numeric tail comes strictly after the unit token — names carry
            # digits too ('1 работник 1 ч.ч. 0,123 18,00 2,21')
            vals = [n for i, n in nums_only if unit_i is None or i > unit_i]
            if name and re.search(r"[A-Za-zА-Яа-я]", name) and len(vals) >= 3:
                if len(vals) >= 4:
                    qty, rate, koef, amt = vals[-4], vals[-3], vals[-2], vals[-1]
                else:
                    qty, rate, koef, amt = vals[-3], vals[-2], 1.0, vals[-1]
                cur.resources.append(
                    {
                        "cls": section,
                        "name": name,
                        "unit": toks[unit_i] if unit_i else None,
                        "qty": float(qty),
                        "koef": float(koef),
                        "rate": float(rate),
                        "amount": float(amt) if amt is not None else None,
                    }
                )
                continue
        # unindexed 'name … unit qty rate koef amount' (volf2 resource rows)
        if nums_only and nums_only[0][0] > 0:
            unit_i = next(
                (i for i, t in enumerate(toks) if t.lower() in _PDFNU_UNITS or t.lower() == "чч"),
                None,
            )
            vals = [n for i, n in nums_only if unit_i is not None and i > unit_i]
            name = " ".join(toks[: unit_i if unit_i else 0]).strip()
            if unit_i and name and re.search(r"[A-Za-zА-Яа-я]", name) and len(vals) >= 3:
                if len(vals) >= 4:
                    qty, rate, koef, amt = vals[-4], vals[-3], vals[-2], vals[-1]
                else:
                    qty, rate, koef, amt = vals[-3], vals[-2], 1.0, vals[-1]
                cur.resources.append(
                    {
                        "cls": section,
                        "name": name,
                        "unit": toks[unit_i],
                        "qty": float(qty),
                        "koef": float(koef),
                        "rate": float(rate),
                        "amount": float(amt),
                    }
                )
                continue
        # bare-nums rows: running sums (<=2 nums) skipped; kpp 'qty rate
        # k1 k2 k3 amount' rows become an unnamed labor line
        if nums_only and len(nums_only) == len(ns_idx):
            if kkoef and len(nums_only) >= 5 and section == "labor":
                vals = [n for _, n in nums_only]
                cur.resources.append(
                    {
                        "cls": "labor",
                        "name": "работник",
                        "unit": "ч.ч.",
                        "qty": float(vals[0]),
                        "koef": float(vals[2] * vals[3] * vals[4]) if len(vals) > 5 else float(vals[2]),
                        "rate": float(vals[1]),
                        "amount": float(vals[-1]),
                    }
                )
            continue
    return [d for d in out if d.name or d.resources]
