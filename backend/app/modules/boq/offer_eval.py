# offer_eval.py — deterministic multi-offer KSS evaluation substrate.
#
# Reproduces the manual "Оценка на офертите" workbook pipeline as data:
#   parse each bidder's КСС -> align rows onto the reference bill ->
#   per-position median/min/max/spread -> per-offer totals, ranking,
#   arithmetic/quantity/missing-row flags, identical-rate correlation,
#   doc-type coverage -> JSON substrate (+ optional xlsx render).
#
# Deliberately NO tender-specific rules: award criterion, mandatory-doc
# list, declared-price formula and budget cap arrive via `meta` /
# `required_docs` / `declared` — never baked in. Unparseable inputs stay
# honestly unresolved (missing cells are null, never zero).
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from app.modules.norm_expansion.precedents import BillLine, _fold, load_bill_xlsx
from app.modules.boq.eop_dossier import _offer_doc_types, _localize_manifest, DOSSIER_ROOT

_XLSX_EXTS = {".xlsx", ".xlsm", ".xls"}


# ---------------------------------------------------------------------------
# offer collection — two shapes: plain dir of OF* subdirs, or a pulled
# dossier offers.json manifest (bidder names + declared prices live there)
# ---------------------------------------------------------------------------

def collect_offers_dir(root: Path | str) -> list[dict[str, Any]]:
    """Every OF*/offer_* subdirectory = one offer; files = its workbooks."""
    root = Path(root)
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_")):
        files = [f for f in sorted(d.rglob("*"))
                 if f.is_file() and f.suffix.lower() in _XLSX_EXTS
                 and not f.name.startswith("~$")]
        if files:
            out.append({"offer_id": d.name, "bidder": d.name,
                        "declared": None, "files": files})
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
        files = [Path(f["path"]) for f in rec.get("files") or []
                 if f.get("path") and Path(f["path"]).suffix.lower() in _XLSX_EXTS]
        files = [f for f in files if f.exists()]
        if not files:
            continue
        out.append({
            "offer_id": rec.get("id") or f"offer_{i}",
            "bidder": rec.get("bidder") or rec.get("id") or f"offer_{i}",
            "declared": rec.get("price"),
            "files": files,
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


def _analysis_coverage(ref_lines: list[BillLine], analizi: list[Path]) -> dict[str, Any]:
    if not analizi:
        return {"files": [], "covered": 0, "total": len(ref_lines), "pct": None}
    body = " ".join(_cell_texts(p) for p in analizi)
    covered = 0
    for l in ref_lines:
        probe = _fold(l.name)[:60]
        if probe and probe in body:
            covered += 1
    return {"files": [p.name for p in analizi], "covered": covered,
            "total": len(ref_lines),
            "pct": round(100.0 * covered / len(ref_lines), 1) if ref_lines else None}


# ---------------------------------------------------------------------------
# the evaluation
# ---------------------------------------------------------------------------

def _f(x: Any) -> float | None:
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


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
    if ref_lines is None:
        if not ref_bill:
            return {"error": "no reference bill (ref_bill or ref_lines required)"}
        ref_lines = load_bill_xlsx(str(ref_bill))
    if not ref_lines:
        return {"error": "reference bill parsed to zero positions"}
    meta = meta or {}
    required_docs = list(required_docs or ("price_offer", "kss", "analizi"))

    # --- parse each offer's priced bill + doc inventory ---
    parsed: dict[str, dict[str, Any]] = {}
    for off in offers:
        oid = off["offer_id"]
        files: list[Path] = off.get("files") or []
        types: set[str] = set()
        for f in files:
            types |= _offer_doc_types(f.name)
        kss_cands = [f for f in files if "kss" in _offer_doc_types(f.name)]
        if not kss_cands:  # no name-match -> try every workbook, pricedness decides
            kss_cands = files
        pick = _pick_priced_kss(kss_cands)
        analizi = [f for f in files if "analizi" in _offer_doc_types(f.name)]
        parsed[oid] = {
            "offer": off, "types": types, "kss_pick": pick,
            "analizi": analizi,
            "doc_flags": [t for t in required_docs if t not in types],
        }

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
                o_sum["kss_sum"] += qty * rate
                if stated is not None and abs(qty * rate - stated) > max(0.02 * abs(stated), 0.05):
                    flags.append(f"ARITH {qty}x{rate}={round(qty * rate, 2)} but stated={stated}")
                    o_sum["n_arith"] += 1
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
            "over_cap": (total > cap) if cap else None,
            "below_low_price_threshold": (total < low_thresh) if low_thresh else None,
            "flags": s["flags"],
        }
        ranking.append(entry)

    # --- near-identical-rate correlation between offer pairs ---
    # Two bidders landing within `near_identical_pct` of each other on a
    # position where the FIELD is dispersed is the correlation signal —
    # exact equality is the strongest form but not the only one.
    pair_hits: dict[tuple[str, str], list[dict[str, Any]]] = {}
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
    correlation_flags = [
        {"offers": list(k), "n_identical": len(v), "positions": v[:10]}
        for k, v in sorted(pair_hits.items(), key=lambda kv: -len(kv[1]))
        if len(v) >= collusion_min_hits
    ]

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

    return {
        "n_positions": len(ref_lines),
        "n_offers": len(parsed),
        "n_flagged_positions": n_flagged,
        "mean_kss_sum": round(mean_sum, 2) if mean_sum else None,
        "low_price_threshold": round(low_thresh, 2) if low_thresh else None,
        "budget_cap": cap,
        "matrix": matrix,
        "ranking": ranking,
        "correlation_flags": correlation_flags,
        "doc_coverage": doc_coverage,
        "params": {"spread_crit": spread_crit, "spread_warn": spread_warn,
                   "low_price_margin": low_price_margin,
                   "collusion_min_hits": collusion_min_hits,
                   "near_identical_pct": near_identical_pct,
                   "required_docs": required_docs},
    }


# ---------------------------------------------------------------------------
# xlsx render — the substrate as the evaluation workbook shape
# ---------------------------------------------------------------------------

def render_xlsx(res: dict[str, Any], out_path: Path | str) -> Path:
    import openpyxl
    from openpyxl.styles import Font, PatternFill

    wb = openpyxl.Workbook()
    bold = Font(bold=True)
    red = PatternFill("solid", fgColor="FFC7CE")
    yellow = PatternFill("solid", fgColor="FFEB9C")
    green = PatternFill("solid", fgColor="C6EFCE")

    ws = wb.active
    ws.title = "РЕЗЮМЕ"
    ws.append(["ОЦЕНКА НА ОФЕРТИТЕ — обобщение"])
    ws.cell(ws.max_row, 1).font = bold
    for k, v in [
        ("Позиции", res["n_positions"]), ("Оферти", res["n_offers"]),
        ("Позиции с флаг", res["n_flagged_positions"]),
        ("Средна КСС сума", res.get("mean_kss_sum")),
        ("Праг -20% (чл.72 тест)", res.get("low_price_threshold")),
        ("Таван", res.get("budget_cap")),
        ("Корелационни флагове", len(res["correlation_flags"])),
    ]:
        ws.append([k, v])
    top = res["ranking"][0] if res["ranking"] else None
    if top:
        ws.append(["ЛИДЕР", f"{top['bidder']} ({top['offer']}): {top['kss_sum']} € КСС сума"])

    ws = wb.create_sheet("КЛАСИРАНЕ")
    ws.append(["Ранг", "Оферта", "Участник", "КСС сума €", "Декларирана €",
               "% над най-ниска", "Над таван", "Под чл.72 праг", "Липсващи",
               "Кол-во сменено", "Аритметика", "Флагове"])
    for c in ws[1]:
        c.font = bold
    for r in res["ranking"]:
        ws.append([r["rank"], r["offer"], r["bidder"], r["kss_sum"], r["declared"],
                   r["pct_over_min"], r["over_cap"], r["below_low_price_threshold"],
                   r["n_missing"], r["n_qty_changed"], r["n_arith"],
                   "; ".join(r["flags"])])

    ws = wb.create_sheet("ЦЕНОВА МАТРИЦА")
    offer_ids = [r["offer"] for r in res["ranking"]]
    ws.append(["№", "Раздел", "Наименование", "Мярка", "Кол-во", "Медиана",
               "Мин", "Макс", "Размах %", "Флаг"] + offer_ids)
    for c in ws[1]:
        c.font = bold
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

    ws = wb.create_sheet("АНОМАЛИИ")
    ws.append(["№", "Раздел", "Наименование", "Мярка", "Медиана €",
               "Мин € (оферта)", "Макс € (оферта)", "Размах %", "Флаг"])
    for c in ws[1]:
        c.font = bold
    for e in res["matrix"]:
        if not e.get("flag"):
            continue
        ws.append([e["ord"], e["section"], e["desc"], e["unit"], e.get("median"),
                   f"{e.get('min')} ({e.get('min_offer')})",
                   f"{e.get('max')} ({e.get('max_offer')})",
                   e.get("spread_pct"), e.get("flag")])

    ws = wb.create_sheet("ПОКРИТИЕ")
    ws.append(["Оферта", "Участник", "Типове документи", "Липсващи задължителни",
               "КСС файл", "Оценени позиции", "Анализи покритие"])
    for c in ws[1]:
        c.font = bold
    for oid, cov in res["doc_coverage"].items():
        ac = cov["analizi_coverage"]
        ws.append([oid, cov["bidder"], ", ".join(cov["types"]),
                   ", ".join(cov["missing_required"]) or "—",
                   cov["kss"], cov["kss_priced_rows"],
                   f"{ac['covered']}/{ac['total']}" + (
                       f" ({ac['pct']}%)" if ac.get("pct") is not None else "")])

    ws = wb.create_sheet("КОРЕЛАЦИИ")
    ws.append(["Оферти", "Идентични цени (брой)", "Примери"])
    for c in ws[1]:
        c.font = bold
    for cf in res["correlation_flags"]:
        ws.append([" + ".join(cf["offers"]), cf["n_identical"],
                   "; ".join(f"поз.{p['ord']} @ {p['rates']}" for p in cf["positions"][:5])])

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out
