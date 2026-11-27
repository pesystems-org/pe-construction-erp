"""Command-line face of the offer evaluation.

For callers that cannot import this package. TenderOps' own package is also
called ``app``, so its agent tool (``tenderops/app/ai_tools.py`` ->
``offers_evaluate``) runs this as a separate process:

    python -m app.modules.boq.offer_eval_cli --tender 610421 [--out-xlsx]
    python -m app.modules.boq.offer_eval_cli --offers-dir <dir> [--ref-kss <xlsx>]

Prints ONE JSON object on stdout and opens no database. The default output is
the part a reader needs - ranking, the art.72 test, the declared-price rule,
compliance, analyses, findings, scoring, requirements and the flagged
positions - without the full position-by-offer matrix (``--full`` adds it;
the workbook written by ``--out-xlsx`` always has it).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _compact(res: dict[str, Any], top: int = 15) -> dict[str, Any]:
    bidder = {r["offer"]: r["bidder"] for r in res.get("ranking") or []}
    flagged = sorted((e for e in res.get("matrix") or [] if e.get("flag")),
                     key=lambda e: -(e.get("spread_pct") or 0))
    # doc_coverage repeats compliance + analyses; the pair lists live in the findings.
    out = {k: v for k, v in res.items() if k not in ("matrix", "doc_coverage", "correlation_flags", "params")}
    out["correlation_pairs_seen"] = len(res.get("correlation_flags") or [])
    out["anomalies"] = [{
        "row": e["ord"], "no": e.get("no"), "section": e.get("section"), "desc": (e.get("desc") or "")[:100],
        "unit": e.get("unit"), "median": e.get("median"), "min": e.get("min"), "max": e.get("max"),
        "min_bidder": bidder.get(e.get("min_offer"), e.get("min_offer")),
        "max_bidder": bidder.get(e.get("max_offer"), e.get("max_offer")),
        "spread_pct": e.get("spread_pct"), "flag": e.get("flag"),
    } for e in flagged[:top]]
    out["anomalies_total"] = len(flagged)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate the offers of one tender (deterministic, no database).")
    ap.add_argument("--tender", help="EOP tender id; offers are read from the pulled dossier")
    ap.add_argument("--offers-dir", help="directory with one sub-directory per offer")
    ap.add_argument("--ref-kss", help="the buyer's bill (xlsx); built from the offers when absent")
    ap.add_argument("--out-xlsx", action="store_true", help="also write the nine-sheet workbook under _analysis/")
    ap.add_argument("--full", action="store_true", help="include the full position-by-offer matrix")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from app.modules.boq import offer_eval
    from app.modules.boq.eop_dossier import DOSSIER_ROOT, _tid, load_dossier

    meta: dict[str, Any] = {}
    if args.tender:
        tid = _tid(args.tender)
        if not tid:
            res: dict[str, Any] = {"error": f"not a numeric EOP tender id: {args.tender!r}"}
            print(json.dumps(res, ensure_ascii=False))
            return 2
        root = DOSSIER_ROOT / f"T{tid}"
        offers = offer_eval.collect_offers_manifest(root)
        meta = dict((load_dossier(tid) or {}).get("meta") or {})
        label = f"T{tid}"
    elif args.offers_dir:
        root = Path(args.offers_dir)
        if not root.is_dir():
            print(json.dumps({"error": f"not a directory: {root}"}, ensure_ascii=False))
            return 2
        offers = offer_eval.collect_offers_dir(root)
        label = root.name
    else:
        print(json.dumps({"error": "--tender or --offers-dir is required"}, ensure_ascii=False))
        return 2
    if not offers:
        print(json.dumps({"error": f"no offers found under {root}",
                          "hint": "pull the tender's offers first (pull_eop_offers)"}, ensure_ascii=False))
        return 1

    ref = args.ref_kss or (None if args.tender else offer_eval._find_ref_bill(root))
    res = offer_eval.evaluate_offers(offers, ref_bill=ref, meta=meta)
    if res.get("error"):
        print(json.dumps(res, ensure_ascii=False))
        return 1
    if args.out_xlsx:
        try:
            res["xlsx"] = str(offer_eval.render_xlsx(res, root / "_analysis" / f"offer_eval_{label}.xlsx"))
        except Exception as exc:  # noqa: BLE001 - the evaluation itself still stands
            res["xlsx_error"] = str(exc)
    print(json.dumps(res if args.full else _compact(res), ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
