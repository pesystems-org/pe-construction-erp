# offer_eval.py — deterministic multi-offer KSS evaluation substrate.
#
# Reproduces the manual "Оценка на офертите" workbook pipeline as data:
#   parse each bidder's КСС -> align rows onto the reference bill ->
#   per-position median/min/max/spread -> per-offer totals, ranking,
#   arithmetic/quantity/missing-row flags, identical-rate correlation,
#   doc-type coverage -> JSON substrate (+ optional xlsx render).
#
# Since 2026-11-27 the substrate reaches the operator's reference workbook
# (Оценка_Оферти_00038-2026-0048.xlsx, nine sheets): document compliance,
# analysis coverage, findings with evidence / legal basis / status, per-offer
# scoring and the requirements checklist are computed here too, and the
# reference bill is built from the offers themselves when the dossier carries
# no separate copy of the buyer's bill (it did not for that very tender, and
# the tool answered "no reference bill").
#
# Deliberately NO tender-specific rules: award criterion, mandatory-doc
# list, declared-price formula and budget cap arrive via `meta` /
# `required_docs` / `declared` — never baked in. The declared-price rule is
# READ from the offers (declared / КСС sum), not assumed. Unparseable inputs
# stay honestly unresolved (missing cells are null, never zero), and what the
# files cannot show is marked "?" / НЕПРОВЕРЕНО, never guessed.
from __future__ import annotations

import dataclasses
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from app.modules.norm_expansion.precedents import BillLine, _fold, load_bill_xlsx
from app.modules.boq.eop_dossier import _offer_doc_types, _localize_manifest, DOSSIER_ROOT

_XLSX_EXTS = {".xlsx", ".xlsm", ".xls"}

# Legal bases, as the operator's reference workbook words them (sheet
# НАХОДКИ). Nothing here is applied automatically: a finding names the rule a
# commission would look at, and its status says whether it is a flag to check
# or something the files confirm.
LEGAL = {
    "low_total": "чл.72, ал.1 ЗОП — предложение с повече от 20% по-благоприятно от средната стойност "
                 "на останалите участници: искане на подробна писмена обосновка",
    "low_unit": "разяснение/обосновка от участника по преценка на комисията "
                "(чл.72 ЗОП се прилага към оценявания показател, не към отделна единична цена)",
    "high_unit": "риск за възложителя при изпълнение (небалансирани единични цени); "
                 "разяснение по преценка на комисията",
    "correlation": "чл.101, ал.11 и чл.107, т.4 ЗОП — само при доказана свързаност; "
                   "близки цени сами по себе си не са доказателство",
    "conditions": "чл.107, т.2, б.„а“ ЗОП — оферта, която не отговаря на предварително обявените условия",
    "conformity": "съответствие",
}

STATUS_FLAG = "ФЛАГ"
STATUS_OK = "ПОТВЪРДЕНО"
STATUS_UNVERIFIED = "НЕПРОВЕРЕНО"

_DOC_LABELS = {
    "price_offer": "Ценово предложение",
    "kss": "Количествено-стойностна сметка (КСС)",
    "analizi": "Анализи на единичните цени",
    "lineen": "Линеен календарен график (ПЛГ)",
    "rabotna_raka": "Диаграма на работната ръка",
    "mehanizacia": "Диаграма на механизацията",
    "tehnichesko": "Техническо предложение",
    "declaration": "Декларации",
}


# ---------------------------------------------------------------------------
# offer collection — two shapes: plain dir of OF* subdirs, or a pulled
# dossier offers.json manifest (bidder names + declared prices live there)
# ---------------------------------------------------------------------------

def collect_offers_dir(root: Path | str) -> list[dict[str, Any]]:
    """Every OF*/offer_* subdirectory = one offer; files = its workbooks.

    ``all_files`` names every file in the offer, whatever its type: a
    schedule or a diagram is usually a PDF, and the document inventory must
    see it.
    """
    root = Path(root)
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_")):
        every = [f for f in sorted(d.rglob("*")) if f.is_file() and not f.name.startswith("~$")]
        files = [f for f in every if f.suffix.lower() in _XLSX_EXTS]
        if files:
            out.append({"offer_id": d.name, "bidder": d.name,
                        "declared": None, "files": files,
                        "all_files": [f.name for f in every]})
    return out


def collect_offers_manifest(root: Path | str) -> list[dict[str, Any]]:
    """Dossier-lane offers: offers.json + localized member paths."""
    root = Path(root)
    mp = root / "offers.json"
    if not mp.exists():
        return []
    manifest = _localize_manifest(json.loads(mp.read_text(encoding="utf-8")), root)
    out = []
    for i, rec in enumerate(manifest.get("offers") or []):
        if rec.get("status") != "downloaded":
            continue
        members = [f for f in rec.get("files") or [] if f.get("path")]
        files = [Path(f["path"]) for f in members
                 if Path(f["path"]).suffix.lower() in _XLSX_EXTS]
        files = [f for f in files if f.exists()]
        if not files:
            continue
        out.append({
            # Text, always: the pulled manifests carry the id as a number.
            "offer_id": str(rec.get("id") or rec.get("offer_id") or f"offer_{i}"),
            "bidder": str(rec.get("bidder") or rec.get("id") or rec.get("offer_id") or f"offer_{i}"),
            "declared": rec.get("price"),
            "files": files,
            "all_files": [Path(f["path"]).name for f in members],
            "texts": rec.get("texts") or [],
        })
    return out


# ---------------------------------------------------------------------------
# priced-bill selection: the priced КСС is the workbook whose parsed rows
# carry rates — mechanism, not filename (blank templates ride alongside).
# ---------------------------------------------------------------------------

def _pick_priced_kss(candidates: Iterable[Path]) -> tuple[Path, list[BillLine], int] | None:
    best = None
    for p in candidates:
        try:
            lines = load_bill_xlsx(str(p))
        except Exception:
            continue
        priced = sum(1 for l in lines if l.rate is not None and l.rate > 0)
        if lines and (best is None or priced > best[2]):
            best = (p, lines, priced)
    return best


# ---------------------------------------------------------------------------
# section headings — many bills write "I. Комбинирано игрище" in the NUMBER
# column, on a row of its own. The shared loader looks for a heading in the
# name column and returns no section for such a bill (measured on T610421:
# every one of 115 positions had an empty section). The loader also feeds the
# corpus lanes, so it is left alone; the headings are read here, and trusted
# only when the position rows found match the parsed lines one for one.
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^\s*(?:[IVXLC]+\.|раздел\b|част\b)\s*\S", re.IGNORECASE)
_POS_NO_RE = re.compile(r"^[0-9A-Za-zА-Яа-я]+(\.[0-9A-Za-zА-Яа-я]+)*\.?$")


def _with_sections(path: Path, lines: list[BillLine]) -> list[BillLine]:
    if not lines or any(l.section for l in lines):
        return lines
    import openpyxl
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return lines
    by_sheet: dict[str, list[str]] = {}
    for ws in wb.worksheets:
        heading = ""
        found: list[str] = []
        for row in ws.iter_rows(values_only=True):
            cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
            if not cells:
                continue
            first = cells[0]
            if len(cells) == 1 and _HEADING_RE.match(first) and not first.lower().startswith(("общо", "всичко")):
                heading = first
            elif len(cells) >= 3 and _POS_NO_RE.match(first):
                found.append(heading)
        by_sheet[ws.title] = found
    wb.close()
    per_sheet = Counter(l.sheet for l in lines)
    taken: Counter = Counter()
    out = []
    for l in lines:
        found = by_sheet.get(l.sheet) or []
        if len(found) == per_sheet[l.sheet]:
            out.append(dataclasses.replace(l, section=found[taken[l.sheet]]))
            taken[l.sheet] += 1
        else:
            out.append(l)
    return out


# ---------------------------------------------------------------------------
# row alignment — bidder row -> reference position.
# score = section agreement + folded-name similarity + unit + row-number.
# One bidder row feeds at most one reference position.
# ---------------------------------------------------------------------------

def _tokens(text: str) -> frozenset[str]:
    return frozenset(t for t in _fold(text).split() if len(t) > 1)


def _name_sim(a: str, b: str) -> float:
    fa, fb = _fold(a), _fold(b)
    if fa == fb:
        return 1.0
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _unit_eq(a: str, b: str) -> bool:
    return _fold(a or "") == _fold(b or "")


def align_bid(
    ref_lines: list[BillLine], bid_lines: list[BillLine],
) -> tuple[list[tuple[int, BillLine]], list[BillLine]]:
    """Greedily align bid rows to ref positions; returns (aligned pairs, leftover bid rows)."""
    used: set[int] = set()
    aligned: list[tuple[int, BillLine]] = []
    for i, rl in enumerate(ref_lines):
        best_j, best_score = -1, 0.0
        for j, bl in enumerate(bid_lines):
            if j in used:
                continue
            sim = _name_sim(rl.name, bl.name)
            if sim < 0.5 and _fold(rl.name) != _fold(bl.name):
                continue
            score = sim
            if rl.section and bl.section and _fold(rl.section) == _fold(bl.section):
                score += 2.0
            if _unit_eq(rl.unit, bl.unit):
                score += 0.5
            if (rl.no or "") == (bl.no or "") and rl.no:
                score += 0.5
            if score > best_score:
                best_j, best_score = j, score
        if best_j >= 0:
            used.add(best_j)
            aligned.append((i, bid_lines[best_j]))
    leftover = [l for j, l in enumerate(bid_lines) if j not in used]
    return aligned, leftover


# ---------------------------------------------------------------------------
# reference from the offers — when the dossier has no copy of the buyer's
# bill, every bidder has still filled in the same form. The reference is the
# bill of the most common length, with each quantity taken from the majority
# of the offers, so one bidder's changed quantity is flagged, not adopted.
# ---------------------------------------------------------------------------

def _consensus_reference(bills: list[list[BillLine]]) -> list[BillLine]:
    bills = [b for b in bills if b]
    if not bills:
        return []
    mode_n = Counter(len(b) for b in bills).most_common(1)[0][0]
    skeleton = next(b for b in bills if len(b) == mode_n)
    votes: list[Counter] = [Counter() for _ in skeleton]
    for bill in bills:
        aligned, _extra = align_bid(skeleton, bill)
        for i, bl in aligned:
            if bl.qty is not None:
                votes[i][bl.qty] += 1
    ref = []
    for i, sl in enumerate(skeleton):
        qty = votes[i].most_common(1)[0][0] if votes[i] else sl.qty
        ref.append(dataclasses.replace(sl, qty=qty, rate=None, total=None))
    return ref


# ---------------------------------------------------------------------------
# analysis-doc coverage — fraction of reference positions whose folded
# name-prefix appears inside the bidder's analysis workbook cells.
# ---------------------------------------------------------------------------

def _cell_texts(path: Path, max_cells: int = 200_000) -> str:
    import openpyxl
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return ""
    parts: list[str] = []
    n = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for v in row:
                if isinstance(v, str) and v.strip():
                    parts.append(v)
                    n += 1
                    if n >= max_cells:
                        break
    wb.close()
    return _fold("\n".join(parts))


def _sheet_count(path: Path) -> int:
    import openpyxl
    try:
        wb = openpyxl.load_workbook(path, read_only=True)
    except Exception:
        return 0
    n = len(wb.sheetnames)
    wb.close()
    return n


def _analysis_coverage(ref_lines: list[BillLine], analizi: list[Path]) -> dict[str, Any]:
    if not analizi:
        return {"files": [], "covered": 0, "total": len(ref_lines), "pct": None,
                "covered_ords": [], "sheets": 0}
    body = " ".join(_cell_texts(p) for p in analizi)
    covered_ords = []
    for i, l in enumerate(ref_lines):
        probe = _fold(l.name)[:60]
        if probe and probe in body:
            covered_ords.append(i + 1)
    covered = len(covered_ords)
    return {"files": [p.name for p in analizi], "covered": covered,
            "total": len(ref_lines),
            "pct": round(100.0 * covered / len(ref_lines), 1) if ref_lines else None,
            "covered_ords": covered_ords,
            "sheets": sum(_sheet_count(p) for p in analizi)}


# ---------------------------------------------------------------------------
# the evaluation
# ---------------------------------------------------------------------------

def _f(x: Any) -> float | None:
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def _is_signed(name: str) -> bool:
    low = name.lower()
    return low.endswith((".p7s", ".p7m")) or "signed" in low or "подписан" in low


def _find_ref_bill(root: Path) -> Path | None:
    """The tender's reference КСС among its own docs — '_tender_docs' first."""
    best: tuple[int, Path] | None = None
    for base in (root / "_tender_docs", root):
        if not base.is_dir():
            continue
        for f in sorted(base.glob("*.xls*")):
            if f.name.startswith("~$") or "kss" not in _offer_doc_types(f.name):
                continue
            try:
                n = len(load_bill_xlsx(str(f)))
            except Exception:
                continue
            if n and (best is None or n > best[0]):
                best = (n, f)
        if best:
            break
    return best[1] if best else None


def _low_price_test(ranking: list[dict[str, Any]], margin: float) -> list[dict[str, Any]]:
    """art. 72 PPA shape: each offer against the mean of the OTHER offers.

    The price compared is the declared one when every offer declares one (that
    is what the commission evaluates), otherwise the computed КСС sum.
    """
    use_declared = bool(ranking) and all(r.get("declared") for r in ranking)
    basis = "declared" if use_declared else "kss_sum"
    out = []
    for r in ranking:
        own = r[basis]
        others = [o[basis] for o in ranking if o["offer"] != r["offer"] and o.get(basis)]
        if not others or not own:
            out.append({"offer": r["offer"], "bidder": r["bidder"], "basis": basis, "price": own,
                        "mean_of_others": None, "threshold": None,
                        "pct_below_mean_of_others": None, "triggered": None})
            continue
        mean_others = sum(others) / len(others)
        pct = (mean_others - own) / mean_others * 100
        out.append({
            "offer": r["offer"], "bidder": r["bidder"], "basis": basis, "price": round(own, 2),
            "mean_of_others": round(mean_others, 2),
            "threshold": round(mean_others * (1 - margin), 2),
            "pct_below_mean_of_others": round(pct, 2),
            "triggered": pct > margin * 100,
        })
    return out


def _declared_rule(ranking: list[dict[str, Any]], tolerance: float = 0.002) -> dict[str, Any] | None:
    """How the declared price relates to the КСС sum - read from the offers.

    The most common ratio (declared / КСС sum) is the rule; an offer whose
    ratio differs by more than ``tolerance`` does not follow it.
    """
    ratios = {r["offer"]: r["declared"] / r["kss_sum"]
              for r in ranking if r.get("declared") and r.get("kss_sum")}
    if not ratios:
        return None
    factor = Counter(round(v, 3) for v in ratios.values()).most_common(1)[0][0]
    per = {oid: {"ratio": round(v, 4), "matches": abs(v - factor) <= tolerance * factor}
           for oid, v in ratios.items()}
    return {"factor": factor, "consistent": all(p["matches"] for p in per.values()),
            "n_offers": len(per), "per_offer": per}


def _pos_label(e: dict[str, Any]) -> str:
    """'I.10' when the section starts with a roman numeral, else the row number."""
    m = re.match(r"\s*([IVXLC]+)\b", e.get("section") or "")
    no = str(e.get("no") or "").strip()
    if m and no:
        return f"{m.group(1)}.{no}"
    # Numbers restart in every section; without one the matrix row says which.
    return f"{no} (ред {e['ord']})" if no else str(e["ord"])


def _fmt(x: float | None) -> str:
    if x is None:
        return "—"
    return f"{x:,.2f}".replace(",", " ")


def evaluate_offers(
    offers: list[dict[str, Any]] | Path | str,
    ref_bill: Path | str | None = None,
    ref_lines: list[BillLine] | None = None,
    meta: dict[str, Any] | None = None,
    spread_crit: float = 100.0,
    spread_warn: float = 50.0,
    low_price_margin: float = 0.20,
    collusion_min_hits: int = 3,
    near_identical_pct: float = 0.02,
    required_docs: Iterable[str] | None = None,
    pair_apart_ratio: float = 2.5,
    low_unit_ratio: float = 0.25,
    high_unit_ratio: float = 3.0,
) -> dict[str, Any]:
    if isinstance(offers, (str, Path)):
        root = Path(offers)
        offers = collect_offers_dir(root)
        if ref_bill is None and ref_lines is None:
            ref_bill = _find_ref_bill(root)
    else:
        offers = list(offers)
    if not offers:
        return {"error": "no offers found"}
    meta = meta or {}
    required_docs = list(required_docs or ("price_offer", "kss", "analizi"))

    # --- parse each offer's priced bill + doc inventory ---
    parsed: dict[str, dict[str, Any]] = {}
    for off in offers:
        oid = off["offer_id"] = str(off["offer_id"])
        files: list[Path] = off.get("files") or []
        names: list[str] = list(off.get("all_files") or [f.name for f in files])
        types: set[str] = set()
        for n in names:
            types |= _offer_doc_types(n)
        kss_cands = [f for f in files if "kss" in _offer_doc_types(f.name)]
        if not kss_cands:  # no name-match -> try every workbook, pricedness decides
            kss_cands = files
        pick = _pick_priced_kss(kss_cands)
        if pick:
            pick = (pick[0], _with_sections(pick[0], pick[1]), pick[2])
        analizi = [f for f in files if "analizi" in _offer_doc_types(f.name)]
        parsed[oid] = {
            "offer": off, "types": types, "kss_pick": pick,
            "analizi": analizi, "names": names,
            "signed": sum(1 for n in names if _is_signed(n)),
            "doc_flags": [t for t in required_docs if t not in types],
        }

    # --- the reference bill: given, found, or built from the offers ---
    if ref_lines is not None:
        reference: dict[str, Any] = {"source": "given"}
    elif ref_bill:
        ref_lines = load_bill_xlsx(str(ref_bill))
        reference = {"source": "file", "file": Path(ref_bill).name}
    else:
        bills = [pk["kss_pick"][1] for pk in parsed.values()
                 if pk["kss_pick"] and pk["kss_pick"][2] > 0]
        if not bills:
            return {"error": "no reference bill and no priced offer bill to build one from"}
        ref_lines = _consensus_reference(bills)
        reference = {"source": "consensus", "n_offers_used": len(bills)}
    if not ref_lines:
        return {"error": "reference bill parsed to zero positions"}

    # --- align every offer onto the reference positions ---
    matrix: list[dict[str, Any]] = []
    per_offer: dict[str, dict[str, Any]] = {
        oid: {"kss_sum": 0.0, "n_missing": 0, "n_qty_changed": 0, "n_arith": 0,
              "n_zero_rate": 0, "extra_rows": 0, "n_priced": 0, "flags": []}
        for oid in parsed
    }
    for i, rl in enumerate(ref_lines):
        entry: dict[str, Any] = {
            "ord": i + 1, "no": rl.no, "section": rl.section or "",
            "desc": rl.name, "unit": rl.unit, "qty": _f(rl.qty),
            "ref_rate": _f(rl.rate), "bids": {},
        }
        matrix.append(entry)

    for oid, pk in parsed.items():
        pick = pk["kss_pick"]
        o_sum = per_offer[oid]
        if not pick or pick[2] == 0:
            o_sum["n_missing"] = len(ref_lines)
            o_sum["flags"].append("no_priced_kss")
            continue
        aligned, extra = align_bid(ref_lines, pick[1])
        o_sum["extra_rows"] = len(extra)
        o_sum["n_priced"] = pick[2]
        hit = {i: bl for i, bl in aligned}
        for i, entry in enumerate(matrix):
            rl = ref_lines[i]
            bl = hit.get(i)
            if bl is None:
                o_sum["n_missing"] += 1
                continue
            rate, qty, stated = _f(bl.rate), _f(bl.qty), _f(bl.total)
            flags: list[str] = []
            rq = _f(rl.qty)
            if qty is not None and rq not in (None, 0) and abs(qty - rq) > max(0.005 * abs(rq), 0.01):
                flags.append(f"QTY CHANGED {rq}->{qty}")
                o_sum["n_qty_changed"] += 1
            if not rate or rate <= 0:
                flags.append("ZERO RATE")
                o_sum["n_zero_rate"] += 1
            elif qty is not None:
                # A bill adds up its ROW TOTALS, each in cents - that is the sum
                # the bidder states and the declared price is built on. Adding
                # unrounded qty x rate drifted 1-3 cents from the bidders' own
                # sums on a 115-row bill (measured on T610421). The stated row
                # total is used when it agrees with qty x rate; when it does
                # not, the row is flagged and the computed value counts.
                computed = round(qty * rate, 2)
                if stated is not None and abs(qty * rate - stated) > max(0.02 * abs(stated), 0.05):
                    flags.append(f"ARITH {qty}x{rate}={computed} but stated={stated}")
                    o_sum["n_arith"] += 1
                    o_sum["kss_sum"] += computed
                else:
                    o_sum["kss_sum"] += stated if stated is not None else computed
            entry["bids"][oid] = {
                "rate": rate, "total": stated if stated is not None else (
                    round(qty * rate, 2) if rate and qty is not None else None),
                "qty": qty, "desc": bl.name, "flags": flags,
            }

    # --- per-position stats + anomaly flags ---
    n_flagged = 0
    for entry in matrix:
        rates = {oid: b["rate"] for oid, b in entry["bids"].items()
                 if b.get("rate") and b["rate"] > 0}
        entry["n_bids"] = len(rates)
        if not rates:
            continue
        srt = sorted(rates.values())
        median = srt[(len(srt) - 1) // 2]  # observed lower-middle — never an invented mean
        lo_oid = min(rates, key=rates.get)
        hi_oid = max(rates, key=rates.get)
        spread = (srt[-1] - srt[0]) / median * 100 if median else None
        entry.update({
            "median": round(median, 4), "min": round(srt[0], 4), "max": round(srt[-1], 4),
            "min_offer": lo_oid, "max_offer": hi_oid,
            "spread_pct": round(spread, 1) if spread is not None else None,
        })
        if spread is not None and spread >= spread_crit:
            entry["flag"] = "КРИТИЧНО"
            n_flagged += 1
        elif spread is not None and spread >= spread_warn:
            entry["flag"] = "провери"
            n_flagged += 1

    # --- ranking / thresholds ---
    sums = [(oid, s["kss_sum"]) for oid, s in per_offer.items() if s["n_priced"]]
    cap = _f(meta.get("estValue"))
    mean_sum = sum(v for _, v in sums) / len(sums) if sums else None
    low_thresh = mean_sum * (1 - low_price_margin) if mean_sum else None
    min_sum = min((v for _, v in sums), default=None)
    ranking = []
    for rank, (oid, total) in enumerate(sorted(sums, key=lambda t: t[1]), 1):
        s = per_offer[oid]
        entry = {
            "rank": rank, "offer": oid,
            "bidder": parsed[oid]["offer"].get("bidder") or oid,
            "kss_sum": round(total, 2),
            "declared": _f(parsed[oid]["offer"].get("declared")),
            "n_priced": s["n_priced"], "n_missing": s["n_missing"],
            "n_qty_changed": s["n_qty_changed"], "n_arith": s["n_arith"],
            "n_zero_rate": s["n_zero_rate"], "extra_rows": s["extra_rows"],
            "pct_over_min": round(100 * (total - min_sum) / min_sum, 2) if min_sum else None,
            "diff_to_min": round(total - min_sum, 2) if min_sum is not None else None,
            "over_cap": (total > cap) if cap else None,
            "below_low_price_threshold": None,
            "flags": s["flags"],
        }
        ranking.append(entry)

    low_price_test = _low_price_test(ranking, low_price_margin)
    triggered = {t["offer"]: t["triggered"] for t in low_price_test}
    for r in ranking:
        r["below_low_price_threshold"] = triggered.get(r["offer"])
    declared_rule = _declared_rule(ranking)

    # --- near-identical-rate correlation between offer pairs ---
    # Two bidders landing within `near_identical_pct` of each other on a
    # position where the FIELD is dispersed is the correlation signal —
    # exact equality is the strongest form but not the only one.
    pair_hits: dict[tuple[str, str], list[dict[str, Any]]] = {}
    lone_pairs: list[dict[str, Any]] = []
    for entry in matrix:
        if not entry.get("spread_pct") or entry["spread_pct"] < spread_warn:
            continue
        rates = {oid: b["rate"] for oid, b in entry["bids"].items() if b.get("rate")}
        oids = sorted(rates)
        for i, a in enumerate(oids):
            for b in oids[i + 1:]:
                ra, rb = rates[a], rates[b]
                if abs(ra - rb) / min(ra, rb) <= near_identical_pct:
                    key = (a, b)
                    pair_hits.setdefault(key, []).append(
                        {"ord": entry["ord"], "desc": entry["desc"][:80],
                         "rates": [round(ra, 2), round(rb, 2)]})
                    # One position is a signal on its own only when exactly
                    # two bidders agree AND stand apart from everyone else. A
                    # third bidder at the same price makes it a market price;
                    # two agreeing with the field is the field.
                    others = sorted(v for o, v in rates.items() if o not in (a, b))
                    if any(abs(v - r) / min(v, r) <= near_identical_pct for v in others for r in (ra, rb)):
                        apart = False
                    elif len(others) >= 3:
                        med = others[(len(others) - 1) // 2]
                        apart = min(ra, rb) >= pair_apart_ratio * med or max(ra, rb) <= med / pair_apart_ratio
                    elif len(others) == 2:
                        apart = min(ra, rb) > max(others) * 1.5 or max(ra, rb) < min(others) / 1.5
                    else:
                        apart = False
                    if apart:
                        lone_pairs.append({
                            "offers": [a, b], "ord": entry["ord"], "label": _pos_label(entry),
                            "desc": entry["desc"][:80],
                            "rates": [round(ra, 2), round(rb, 2)],
                            "field": [round(min(others), 2), round(max(others), 2)],
                            "diff_pct": round(abs(ra - rb) / min(ra, rb) * 100, 2),
                        })
    correlation_flags = [
        {"offers": list(k), "n_identical": len(v), "positions": v[:10]}
        for k, v in sorted(pair_hits.items(), key=lambda kv: -len(kv[1]))
        if len(v) >= collusion_min_hits
    ]
    # Which of those pairs is worth a commission's attention. On a bill where
    # most positions are widely spread, bidders land near each other by chance
    # and through shared supplier quotes: on T610421 nine of the 21 pairs had
    # three or more such positions. A pair is a finding only when its count
    # stands out from all the pairs (mean + 2 sd); with too few pairs to say
    # what is usual, the plain threshold applies.
    n_pairs = len(parsed) * (len(parsed) - 1) // 2
    if n_pairs >= 6:
        counts = [len(v) for v in pair_hits.values()]
        counts += [0] * max(n_pairs - len(counts), 0)
        mean_c = sum(counts) / n_pairs
        sd_c = (sum((c - mean_c) ** 2 for c in counts) / n_pairs) ** 0.5
        unusual_min = max(float(collusion_min_hits), mean_c + 2 * sd_c)
    else:
        unusual_min = float(collusion_min_hits)

    # --- doc coverage ---
    doc_coverage = {}
    for oid, pk in parsed.items():
        cov = _analysis_coverage(ref_lines, pk["analizi"])
        doc_coverage[oid] = {
            "bidder": pk["offer"].get("bidder") or oid,
            "types": sorted(pk["types"]),
            "missing_required": pk["doc_flags"],
            "kss": pk["kss_pick"][0].name if pk["kss_pick"] else None,
            "kss_priced_rows": pk["kss_pick"][2] if pk["kss_pick"] else 0,
            "analizi_coverage": cov,
        }

    n_pos = len(ref_lines)
    bidder = {oid: pk["offer"].get("bidder") or oid for oid, pk in parsed.items()}
    rank_of = {r["offer"]: r["rank"] for r in ranking}

    # --- document compliance (sheet СЪОТВЕТСТВИЕ) ---
    compliance: dict[str, dict[str, Any]] = {}
    for oid, pk in parsed.items():
        s = per_offer[oid]
        types = pk["types"]
        dr = (declared_rule or {}).get("per_offer", {}).get(oid)
        compliance[oid] = {
            "bidder": bidder[oid],
            "price_offer": "price_offer" in types,
            "kss_priced": max(n_pos - s["n_missing"] - s["n_zero_rate"], 0) if s["n_priced"] else 0,
            "kss_total": n_pos,
            "n_arith": s["n_arith"], "n_qty_changed": s["n_qty_changed"], "n_missing": s["n_missing"],
            "arithmetic_ok": bool(s["n_priced"]) and s["n_arith"] == 0,
            "analyses_covered": doc_coverage[oid]["analizi_coverage"]["covered"],
            "schedule": "lineen" in types,
            "labour_diagram": "rabotna_raka" in types,
            "machinery_diagram": "mehanizacia" in types,
            "technical_proposal": "tehnichesko" in types,
            "signed_files": pk["signed"],
            "declared_matches": dr["matches"] if dr else None,
            "missing_required": pk["doc_flags"],
            "n_files": len(pk["names"]),
        }

    # --- analysis coverage (sheet АНАЛИЗИ) ---
    analyses: dict[str, dict[str, Any]] = {}
    for oid in parsed:
        cov = doc_coverage[oid]["analizi_coverage"]
        if not cov["files"]:
            fmt, note = "—", "няма файл с анализи сред файловете на офертата"
        else:
            fmt = ("по лист на позиция" if cov["sheets"] >= 0.8 * n_pos
                   else f"{cov['sheets']} лист(а), заглавие = текст на позицията")
            miss = cov["total"] - cov["covered"]
            if miss == 0 or (cov["pct"] or 0) >= 95:
                note = "пълно покритие"
            else:
                note = (f"{miss} позиции без текстово съвпадение — възможно е различен формат; "
                        "отсъствие не е доказано")
        analyses[oid] = {"bidder": bidder[oid], "files": cov["files"], "covered": cov["covered"],
                         "total": cov["total"], "pct": cov["pct"], "sheets": cov["sheets"],
                         "format": fmt, "note": note}

    # --- findings (sheet НАХОДКИ): statement -> evidence -> legal basis -> status ---
    findings: list[dict[str, Any]] = []

    def add(kind: str, offer: str, statement: str, evidence: str, legal: str, status: str,
            offers: list[str] | None = None) -> None:
        who = offers or ([offer] if offer in parsed else [])
        findings.append({"kind": kind, "offer": offer, "offers": who,
                         "bidder": " / ".join(bidder[o] for o in who) if who else offer,
                         "statement": statement, "evidence": evidence,
                         "legal_basis": legal, "status": status})

    for t in low_price_test:
        if t["triggered"]:
            add("low_total_price", t["offer"],
                f"Цената {_fmt(t['price'])} е с {t['pct_below_mean_of_others']}% под средната на останалите "
                f"участници ({_fmt(t['mean_of_others'])}); прагът −{int(low_price_margin * 100)}% е {_fmt(t['threshold'])}.",
                "изчислено от " + ("декларираните цени" if t["basis"] == "declared" else "КСС сумите"),
                LEGAL["low_total"], STATUS_FLAG)

    # A unit price far under the field is a finding when the money is real:
    # (median - price) x quantity of at least 0.1% of an average offer. A cent
    # under a cent on a tiny quantity is noise, and is only counted.
    low_units = []
    minor_low = 0
    material = 0.001 * mean_sum if mean_sum else 0.0
    for e in matrix:
        if e.get("n_bids", 0) < 3 or not e.get("median"):
            continue
        oid = e["min_offer"]
        if e["min"] <= low_unit_ratio * e["median"]:
            rest = sorted(b["rate"] for o, b in e["bids"].items() if o != oid and b.get("rate"))
            money = (e["median"] - e["min"]) * (e.get("qty") or 0)
            if money >= material:
                low_units.append((money, e, oid, rest))
            else:
                minor_low += 1
    for money, e, oid, rest in sorted(low_units, key=lambda t: -t[0])[:6]:
        covered = e["ord"] in doc_coverage[oid]["analizi_coverage"]["covered_ords"]
        has_analyses = bool(doc_coverage[oid]["analizi_coverage"]["files"])
        add("low_unit_price", oid,
            f"Поз. {_pos_label(e)} „{e['desc'][:90]}“ е оферирана на {e['min']:g} "
            f"при поле {rest[0]:g}–{rest[-1]:g} (медиана {e['median']:g}); "
            f"разлика спрямо медианата за цялото количество: {_fmt(money)}.",
            f"{doc_coverage[oid]['kss'] or 'КСС'}; ЦЕНОВА МАТРИЦА ред {e['ord']}; анализ на позицията: "
            + ("открит в анализите" if covered else
               "не е открит по текст в анализите" if has_analyses else "няма файл с анализи"),
            LEGAL["low_unit"], STATUS_FLAG)

    highs: dict[str, list[dict[str, Any]]] = {}
    for e in matrix:
        if e.get("n_bids", 0) >= 3 and e.get("median") and e["max"] >= high_unit_ratio * e["median"]:
            highs.setdefault(e["max_offer"], []).append(e)
    for oid, es in sorted(highs.items(), key=lambda kv: -len(kv[1])):
        if len(es) < 2:
            continue
        ex = "; ".join(f"„{e['desc'][:45]}“ {e['max']:g} (медиана {e['median']:g})"
                       for e in sorted(es, key=lambda e: -e["max"] / e["median"])[:3])
        add("high_unit_prices", oid,
            f"Системно високи единични цени: {len(es)} позиции с цена ≥ {high_unit_ratio:g}× медианата — {ex}.",
            f"{doc_coverage[oid]['kss'] or 'КСС'}; ЦЕНОВА МАТРИЦА редове "
            + ", ".join(str(e["ord"]) for e in es[:8]),
            LEGAL["high_unit"], STATUS_FLAG)

    flagged_pairs = set()
    for cf in correlation_flags:
        if cf["n_identical"] < unusual_min:
            continue
        flagged_pairs.add(tuple(cf["offers"]))
        a, b = cf["offers"]
        add("price_correlation", f"{a} / {b}",
            f"Почти идентични единични цени на {cf['n_identical']} позиции с голям размах в полето "
            f"(напр. поз. {cf['positions'][0]['ord']}: {cf['positions'][0]['rates'][0]:g} срещу "
            f"{cf['positions'][0]['rates'][1]:g}).",
            "ЦЕНОВА МАТРИЦА редове " + ", ".join(str(p["ord"]) for p in cf["positions"][:8]),
            LEGAL["correlation"], STATUS_FLAG, offers=[a, b])
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for lp in lone_pairs:
        by_pair.setdefault(tuple(lp["offers"]), []).append(lp)
    for (a, b), lps in sorted(by_pair.items(), key=lambda kv: -len(kv[1])):
        if (a, b) in flagged_pairs:
            continue
        shown = "; ".join(
            f"поз. {lp['label']} „{lp['desc'][:50]}“ {lp['rates'][0]:g} срещу {lp['rates'][1]:g} "
            f"(разлика {lp['diff_pct']}%; останалите {lp['field'][0]:g}–{lp['field'][1]:g})"
            for lp in lps[:3])
        add("price_correlation", f"{a} / {b}",
            f"Само тези двама участници са с почти еднаква цена, далеч от останалите, на {len(lps)} "
            f"{'позиция' if len(lps) == 1 else 'позиции'}: {shown}.",
            "ЦЕНОВА МАТРИЦА редове " + ", ".join(str(lp["ord"]) for lp in lps[:8]),
            LEGAL["correlation"], STATUS_FLAG, offers=[a, b])

    for oid, s in per_offer.items():
        kss_name = doc_coverage[oid]["kss"] or "КСС"
        if "no_priced_kss" in s["flags"]:
            add("no_priced_bill", oid, "Не е открита остойностена КСС сред файловете на офертата.",
                f"{compliance[oid]['n_files']} файла в офертата", LEGAL["conditions"], STATUS_UNVERIFIED)
            continue
        if s["n_arith"]:
            add("arithmetic", oid, f"{s['n_arith']} реда, в които количество × единична цена не дава посочената стойност.",
                f"{kss_name}; ЦЕНОВА МАТРИЦА — флаг ARITH", LEGAL["conditions"], STATUS_FLAG)
        if s["n_qty_changed"]:
            add("qty_changed", oid, f"{s['n_qty_changed']} позиции с количество, различно от количествената сметка.",
                f"{kss_name}; ЦЕНОВА МАТРИЦА — флаг QTY CHANGED", LEGAL["conditions"], STATUS_FLAG)
        if s["n_missing"] or s["n_zero_rate"]:
            add("missing_positions", oid,
                f"{s['n_missing']} липсващи и {s['n_zero_rate']} неостойностени позиции от {n_pos}.",
                kss_name, LEGAL["conditions"], STATUS_FLAG)
        if parsed[oid]["doc_flags"]:
            add("missing_documents", oid,
                "Сред файловете на офертата не са открити: "
                + ", ".join(_DOC_LABELS.get(t, t) for t in parsed[oid]["doc_flags"])
                + ". Възможно е да са подадени в платформата извън тези файлове.",
                f"списък на {compliance[oid]['n_files']} файла в офертата", LEGAL["conditions"], STATUS_UNVERIFIED)

    if declared_rule:
        for oid, p in declared_rule["per_offer"].items():
            if not p["matches"]:
                add("declared_mismatch", oid,
                    f"Декларираната цена е КСС × {p['ratio']:g}, а при останалите е КСС × {declared_rule['factor']:g}.",
                    "декларирана цена спрямо изчислената КСС сума", LEGAL["conditions"], STATUS_FLAG)
        if declared_rule["consistent"] and declared_rule["n_offers"] > 1:
            add("declared_rule", "ВСИЧКИ",
                f"Декларираната цена = КСС × {declared_rule['factor']:g} при всички {declared_rule['n_offers']} оферти.",
                "декларирани цени спрямо изчислените КСС суми", LEGAL["conformity"], STATUS_OK)

    measured = [t for t in low_price_test if t["triggered"] is not None]
    if measured and not any(t["triggered"] for t in measured):
        lowest = max(measured, key=lambda t: t["pct_below_mean_of_others"])
        add("low_total_price_none", "ВСИЧКИ",
            f"Нито една оферта не е с повече от {int(low_price_margin * 100)}% под средната цена на останалите "
            f"(най-ниската е с {lowest['pct_below_mean_of_others']:.1f}% под средната на останалите).",
            "изчислено от " + ("декларираните цени" if lowest["basis"] == "declared" else "КСС сумите"),
            "чл.72 ЗОП", STATUS_OK)
    clean = [oid for oid, s in per_offer.items()
             if s["n_priced"] and not (s["n_arith"] or s["n_qty_changed"] or s["n_missing"] or s["n_zero_rate"])]
    if clean and len(clean) == len(parsed):
        add("bills_complete", "ВСИЧКИ",
            f"Всички {n_pos} позиции са остойностени във всяка оферта, без аритметични грешки и без променени количества.",
            "КСС на всяка оферта, подравнена към количествената сметка", LEGAL["conformity"], STATUS_OK)

    quiet_pairs = sum(1 for cf in correlation_flags if tuple(cf["offers"]) not in flagged_pairs)
    if minor_low or quiet_pairs:
        add("not_raised", "ВСИЧКИ",
            f"Не са изведени като находки: {minor_low} ниски единични цени с пренебрежима стойност и "
            f"{quiet_pairs} двойки оферти с близки цени в рамките на обичайното за това поле.",
            "ЦЕНОВА МАТРИЦА и АНОМАЛИИ съдържат всички позиции", "за сведение", STATUS_OK)

    order = {STATUS_FLAG: 0, STATUS_UNVERIFIED: 1, STATUS_OK: 2}
    findings.sort(key=lambda f: order[f["status"]])
    for i, f in enumerate(findings, 1):
        f["n"] = i

    # --- per-offer scoring (sheet ОЦЕНКА) ---
    scoring = []
    for oid in parsed:
        c = compliance[oid]
        a = analyses[oid]
        items = {
            "price_offer": "Да" if c["price_offer"] else "?",
            "kss_complete": ("Да" if c["kss_priced"] == n_pos and c["arithmetic_ok"] and not c["n_qty_changed"]
                             else "Не"),
            "analyses": ("Да" if (a["pct"] or 0) >= 95 else "частично" if a["covered"] else "?"),
            "technical_attachments": ("Да" if c["schedule"] and c["labour_diagram"] and c["machinery_diagram"]
                                      else "?"),
            # ЕЕДОП and the platform's yes/no declarations are never in the files.
            "platform_declarations": "?",
        }
        mine = [f for f in findings if oid in f["offers"] and f["status"] != STATUS_OK]
        flags = [f for f in mine if f["status"] == STATUS_FLAG]
        rank = rank_of.get(oid)
        if rank is None:
            verdict = "не може да бъде класирана — няма остойностена КСС"
        elif items["kss_complete"] == "Не":
            verdict = f"№{rank} по цена — КСС с отклонения, провери преди класиране"
        elif flags:
            verdict = f"№{rank} — с {len(flags)} флаг(а) за проверка"
        else:
            verdict = f"№{rank}" + (" — най-ниска цена (при допускане)" if rank == 1 else "")
        scoring.append({
            "offer": oid, "bidder": bidder[oid], "items": items,
            "verifiable": sum(1 for v in items.values() if v != "?"),
            "points": sum(1 for v in items.values() if v == "Да"),
            "price_rank": rank,
            "flags": "; ".join(f["statement"][:110] for f in mine[:2]) or "чист запис",
            "verdict": verdict,
        })
    scoring.sort(key=lambda s: (s["price_rank"] is None, s["price_rank"] or 0))

    # --- requirements checklist (sheet ИЗИСКВАНИЯ) ---
    given = meta.get("requirements")
    if isinstance(given, list) and given:
        requirements = [{"requirement": str(r.get("requirement") or ""), "source": str(r.get("source") or ""),
                         "consequence": str(r.get("consequence") or ""), "checked": str(r.get("checked") or "")}
                        for r in given if isinstance(r, dict)]
    else:
        not_given = "не е предоставен — подай meta.requirements от документацията на поръчката"
        requirements = [{
            "requirement": "Критерий за възлагане: " + str(meta.get("criterion") or "не е посочен"),
            "source": str(meta.get("criterion_source") or not_given),
            "consequence": "определя класирането",
            "checked": "лист КЛАСИРАНЕ (по изчислена КСС сума и декларирана цена)",
        }]
        for t in required_docs:
            have = [oid for oid, pk in parsed.items() if t in pk["types"]]
            requirements.append({
                "requirement": _DOC_LABELS.get(t, t),
                "source": "списък по подразбиране на инструмента; " + not_given,
                "consequence": "възможно отстраняване — " + LEGAL["conditions"],
                "checked": f"открит във файловете на {len(have)} от {len(parsed)} оферти (лист СЪОТВЕТСТВИЕ)",
            })
        if cap:
            over = [r["offer"] for r in ranking if r["over_cap"]]
            requirements.append({
                "requirement": f"Прогнозна стойност {_fmt(cap)}",
                "source": "метаданни на поръчката (estValue)",
                "consequence": "оферта над прогнозната стойност",
                "checked": ("над нея: " + ", ".join(over)) if over else "всички оферти са под нея (лист КЛАСИРАНЕ)",
            })

    return {
        "n_positions": n_pos,
        "n_offers": len(parsed),
        "n_flagged_positions": n_flagged,
        "mean_kss_sum": round(mean_sum, 2) if mean_sum else None,
        "low_price_threshold": round(low_thresh, 2) if low_thresh else None,
        "budget_cap": cap,
        "meta": {k: meta.get(k) for k in ("name", "buyer", "number", "criterion") if meta.get(k)},
        "reference": reference,
        "matrix": matrix,
        "ranking": ranking,
        "low_price_test": low_price_test,
        "declared_rule": declared_rule,
        "correlation_flags": correlation_flags,
        "doc_coverage": doc_coverage,
        "compliance": compliance,
        "analyses": analyses,
        "findings": findings,
        "scoring": scoring,
        "requirements": requirements,
        "params": {"spread_crit": spread_crit, "spread_warn": spread_warn,
                   "low_price_margin": low_price_margin,
                   "collusion_min_hits": collusion_min_hits,
                   "near_identical_pct": near_identical_pct,
                   "pair_apart_ratio": pair_apart_ratio,
                   "low_unit_ratio": low_unit_ratio, "high_unit_ratio": high_unit_ratio,
                   "correlation_unusual_min": round(unusual_min, 2),
                   "required_docs": required_docs},
    }


# ---------------------------------------------------------------------------
# xlsx render — the substrate as the evaluation workbook, the nine sheets of
# the operator's reference in the same order
# ---------------------------------------------------------------------------

def _tick(v: Any) -> str:
    return "✓" if v is True else "—" if v is False else "?"


def render_xlsx(res: dict[str, Any], out_path: Path | str) -> Path:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    bold = Font(bold=True)
    red = PatternFill("solid", fgColor="FFC7CE")
    yellow = PatternFill("solid", fgColor="FFEB9C")
    green = PatternFill("solid", fgColor="C6EFCE")
    status_fill = {STATUS_FLAG: yellow, STATUS_OK: green, STATUS_UNVERIFIED: red}

    def header(ws, cols: list[str]) -> None:
        ws.append(cols)
        for c in ws[ws.max_row]:
            c.font = bold

    def widths(ws, spec: dict[str, int]) -> None:
        for col, w in spec.items():
            ws.column_dimensions[col].width = w

    meta = res.get("meta") or {}
    ranking = res["ranking"]
    findings = res.get("findings") or []
    bidder = {r["offer"]: r["bidder"] for r in ranking}
    for oid, c in (res.get("compliance") or {}).items():
        bidder.setdefault(oid, c["bidder"])

    # 1. РЕЗЮМЕ
    ws = wb.active
    ws.title = "РЕЗЮМЕ"
    ws.append(["ОЦЕНКА НА ОФЕРТИТЕ" + (f" — ОП {meta['number']}" if meta.get("number") else " — обобщение")])
    ws.cell(ws.max_row, 1).font = Font(bold=True, size=13)
    if meta.get("name") or meta.get("buyer"):
        ws.append([" · ".join(str(x) for x in (meta.get("name"), meta.get("buyer")) if x)])
    arith = sum(r["n_arith"] for r in ranking)
    qtyc = sum(r["n_qty_changed"] for r in ranking)
    missing = sum(r["n_missing"] for r in ranking)
    ref = res.get("reference") or {}
    ref_txt = {"consensus": f"съставена от КСС на {ref.get('n_offers_used')} оферти (няма отделна КСС на възложителя)",
               "file": f"файл {ref.get('file')}", "given": "подадена отвън"}.get(ref.get("source"), "—")
    rows = [
        ("КРИТЕРИЙ", str(meta.get("criterion") or "не е предоставен — класирането по-долу е по цена")),
        ("ОФЕРТИ", f"{res['n_offers']} оферти · {res['n_positions']} позиции · {missing} липсващи позиции · "
                   f"{arith} аритметични грешки · {qtyc} променени количества"),
        ("КОЛИЧЕСТВЕНА СМЕТКА", ref_txt),
    ]
    top = ranking[0] if ranking else None
    if top:
        rows.append(("ЛИДЕР", f"{top['bidder']} ({top['offer']}): {_fmt(top['kss_sum'])} КСС сума"
                              + (f" · {_fmt(top['declared'])} декларирани" if top.get("declared") else "")
                              + " — най-ниска цена"))
    tests = [t for t in res.get("low_price_test") or [] if t["triggered"] is not None]
    if tests:
        hit = [t for t in tests if t["triggered"]]
        rows.append(("ЧЛ.72 ТЕСТ", (
            "Задейства се при: " + ", ".join(f"{t['bidder']} ({t['pct_below_mean_of_others']}% под средната на останалите)"
                                              for t in hit)) if hit else
            "НИТО ЕДНА оферта не е с повече от 20% под средната на останалите участници "
            f"(най-ниската е с {max(t['pct_below_mean_of_others'] for t in tests):.1f}% под нея)."))
    dr = res.get("declared_rule")
    if dr:
        rows.append(("ДЕКЛАРИРАНА ЦЕНА", f"КСС × {dr['factor']:g}"
                     + (" при всички оферти" if dr["consistent"] else " — НЕ при всички оферти (виж НАХОДКИ)")))
    for i, f in enumerate([f for f in findings if f["status"] == STATUS_FLAG][:5], 1):
        rows.append((f"ФЛАГ {i} — {f.get('bidder') or f['offer']}", f["statement"]))
    rows.append(("НЕИЗМЕРЕНО", "ЕЕДОП и декларациите, попълвани в платформата · сканирани PDF без текст · "
                               "технически предложения по същество · всичко, което не е сред файловете на офертите"))
    rows.append(("Легенда", "Зелено = потвърдено от файловете · Жълто = флаг за проверка · "
                            "Червено = непроверено / критично отклонение"))
    for k, v in rows:
        ws.append([k, v])
        ws.cell(ws.max_row, 1).font = bold
        ws.cell(ws.max_row, 2).alignment = Alignment(wrap_text=True, vertical="top")
        if k.startswith("ФЛАГ"):
            ws.cell(ws.max_row, 1).fill = yellow
    widths(ws, {"A": 28, "B": 130})

    # 2. КЛАСИРАНЕ
    ws = wb.create_sheet("КЛАСИРАНЕ")
    cap = res.get("budget_cap")
    header(ws, ["Ранг", "Оферта", "Участник", "КСС сума €", "Декларирана €", "% над най-ниска",
                "Разлика €", f"Под прогнозна {_fmt(cap)}" if cap else "Под прогнозна", "Флагове"])
    for r in ranking:
        ws.append([r["rank"], r["offer"], r["bidder"], r["kss_sum"], r["declared"], r["pct_over_min"],
                   r.get("diff_to_min"), _tick(not r["over_cap"]) if r["over_cap"] is not None else "?",
                   "; ".join(r["flags"])])
        if r["rank"] == 1:
            for c in ws[ws.max_row]:
                c.fill = green
    widths(ws, {"A": 6, "B": 14, "C": 34, "D": 14, "E": 15, "F": 15, "G": 12, "H": 18, "I": 30})

    # 3. СЪОТВЕТСТВИЕ
    ws = wb.create_sheet("СЪОТВЕТСТВИЕ")
    factor = f"КСС×{dr['factor']:g}" if dr else "КСС"
    header(ws, ["Оферта", "Участник", "Ценово предложение", f"КСС {res['n_positions']}/{res['n_positions']}",
                "Анализи на ед. цени", "ПЛГ (график)", "Диагр. работна ръка", "Диагр. механизация",
                "Техническо предложение", "Подписани файлове", "Аритметика", f"Декларирана = {factor}"])
    for oid, c in (res.get("compliance") or {}).items():
        ws.append([
            oid, c["bidder"], _tick(c["price_offer"]),
            f"{c['kss_priced']}/{c['kss_total']} · {c['n_arith']} грешки"
            + (f" · {c['n_qty_changed']} пром. кол." if c["n_qty_changed"] else ""),
            f"{c['analyses_covered']}/{c['kss_total']}",
            _tick(c["schedule"]), _tick(c["labour_diagram"]), _tick(c["machinery_diagram"]),
            _tick(c["technical_proposal"]), c["signed_files"] or "няма",
            _tick(c["arithmetic_ok"]), _tick(c["declared_matches"]),
        ])
    ws.append([])
    ws.append(["„—“ = не е открит сред файловете на офертата; може да е подаден в платформата извън тях."])
    widths(ws, {"A": 14, "B": 34, "C": 18, "D": 22, "E": 18, "F": 13, "G": 18, "H": 18, "I": 20, "J": 16, "K": 11, "L": 22})

    # 4. ЦЕНОВА МАТРИЦА
    ws = wb.create_sheet("ЦЕНОВА МАТРИЦА")
    offer_ids = [r["offer"] for r in ranking]
    header(ws, ["№", "Раздел", "Наименование", "Мярка", "Кол-во", "Медиана",
                "Мин", "Макс", "Размах %", "Флаг"] + [f"{o}\n{bidder.get(o, '')[:18]}" for o in offer_ids])
    for e in res["matrix"]:
        row = [e["ord"], e["section"], e["desc"], e["unit"], e["qty"],
               e.get("median"), e.get("min"), e.get("max"),
               e.get("spread_pct"), e.get("flag")]
        for oid in offer_ids:
            b = e["bids"].get(oid) or {}
            row.append(b.get("rate"))
        ws.append(row)
        if e.get("flag") == "КРИТИЧНО":
            for c in ws[ws.max_row]:
                c.fill = red
        elif e.get("flag"):
            for c in ws[ws.max_row]:
                c.fill = yellow
    widths(ws, {"A": 5, "B": 26, "C": 60, "D": 8, "E": 10})

    # 5. АНОМАЛИИ
    ws = wb.create_sheet("АНОМАЛИИ")
    header(ws, ["№", "Раздел", "Наименование", "Мярка", "Медиана €",
                "Мин € (оферта)", "Макс € (оферта)", "Размах %", "Флаг"])
    flagged = sorted((e for e in res["matrix"] if e.get("flag")), key=lambda e: -(e.get("spread_pct") or 0))
    for e in flagged:
        ws.append([e["ord"], e["section"], e["desc"], e["unit"], e.get("median"),
                   f"{e.get('min')} ({bidder.get(e.get('min_offer'), e.get('min_offer'))})",
                   f"{e.get('max')} ({bidder.get(e.get('max_offer'), e.get('max_offer'))})",
                   e.get("spread_pct"), e.get("flag")])
    if not flagged:
        ws.append(["—", "", "няма позиции с размах над прага"])
    widths(ws, {"A": 5, "B": 26, "C": 60, "D": 8, "E": 11, "F": 30, "G": 30, "H": 10, "I": 11})

    # 6. АНАЛИЗИ
    ws = wb.create_sheet("АНАЛИЗИ")
    header(ws, ["Оферта", "Участник", "Файл", "Покритие", "Формат", "Бележка"])
    for oid, a in (res.get("analyses") or {}).items():
        ws.append([oid, a["bidder"], "; ".join(a["files"]) or "—",
                   f"{a['covered']}/{a['total']}" + (f" ({a['pct']}%)" if a["pct"] is not None else ""),
                   a["format"], a["note"]])
    ws.append([])
    ws.append(["Метод: текстът на всяка позиция се търси в съдържанието на файла с анализи. "
               "Несъвпадение по текст не доказва липсващ анализ."])
    widths(ws, {"A": 14, "B": 34, "C": 50, "D": 16, "E": 34, "F": 70})

    # 7. НАХОДКИ
    ws = wb.create_sheet("НАХОДКИ")
    header(ws, ["#", "Оферта", "Констатация", "Доказателство (файл/позиция)", "Правно основание", "Статус"])
    for f in findings:
        who = f.get("bidder") or f["offer"]
        ws.append([f["n"], who if who == f["offer"] else f"{who} ({f['offer']})",
                   f["statement"], f["evidence"], f["legal_basis"], f["status"]])
        ws.cell(ws.max_row, 6).fill = status_fill.get(f["status"], yellow)
        for col in (3, 4, 5):
            ws.cell(ws.max_row, col).alignment = Alignment(wrap_text=True, vertical="top")
    if not findings:
        ws.append(["—", "", "няма констатации"])
    widths(ws, {"A": 4, "B": 22, "C": 80, "D": 50, "E": 60, "F": 15})

    # 8. ОЦЕНКА
    ws = wb.create_sheet("ОЦЕНКА")
    header(ws, ["Оферта", "Участник", "Ценово предложение", "КСС пълна и вярна", "Анализи",
                "ПЛГ + диаграми", "Декларации в платформата", "Проверими", "Ценови ранг",
                "Флаг", "ОБЩА ПРЕЦЕНКА"])
    for s in res.get("scoring") or []:
        it = s["items"]
        ws.append([s["offer"], s["bidder"], it["price_offer"], it["kss_complete"], it["analyses"],
                   it["technical_attachments"], it["platform_declarations"],
                   f"{s['points']} Да / {s['verifiable']} проверими от {len(it)}",
                   s["price_rank"], s["flags"], s["verdict"]])
        ws.cell(ws.max_row, 10).alignment = Alignment(wrap_text=True, vertical="top")
    ws.append([])
    ws.append(["„?“ = не може да се провери от файловете на офертата (не означава, че липсва)."])
    widths(ws, {"A": 14, "B": 34, "C": 18, "D": 18, "E": 10, "F": 15, "G": 22, "H": 26, "I": 11, "J": 70, "K": 46})

    # 9. ИЗИСКВАНИЯ
    ws = wb.create_sheet("ИЗИСКВАНИЯ")
    header(ws, ["#", "Изискване", "Източник", "Последица при липса", "Къде е проверено"])
    for i, r in enumerate(res.get("requirements") or [], 1):
        ws.append([i, r["requirement"], r["source"], r["consequence"], r["checked"]])
        for col in (2, 3, 4, 5):
            ws.cell(ws.max_row, col).alignment = Alignment(wrap_text=True, vertical="top")
    widths(ws, {"A": 4, "B": 50, "C": 55, "D": 55, "E": 55})

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out
