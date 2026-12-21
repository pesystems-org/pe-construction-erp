"""Production ZOP Tender Package Engine & СЕК-vs-Фирмен-Анализ Synthesizer.

Implements:
1. Strict Two-Tier Norm Resolution:
   - Tier 1 (Canonical УСН / ТНС / СЕК Library Norm, origin='library'):
     Used whenever a BOQ position matches a canonical СЕК/УСН norm in oe_norm_task
     (score >= sek_min_score, unit-compatible, zero spec conflicts). Never replaced
     by a synthetic norm.
   - Tier 2 (Deterministic In-House Company Analysis — 'Фирмен анализ'):
     Used ONLY when a BOQ position is not covered by the canonical СЕК/УСН library
     (e.g. modern CCTV/NVR/PoE/Wi-Fi, playground/fitness apparatus, poured EPDM/SBR
     surfacing, custom park furniture, testing/certification). Synthesizes a complete
     recipe (Труд at declared часова ставка + Материали + Механизация + exact
     ДРТ/ДРМ/ДСР/Печалба ladder) that reconciles to the KCC unit rate to 0.00 EUR.
2. One-Click 5-File Municipal Tender Package Generator:
   - КСС.xlsx (Образец 2.1 with 100% live =ROUND(D*E,2) / =SUM(...) Excel formulas,
     0 zero rates, optional Top-N top-up distribution, and 10% Непредвидени разходи)
   - анализни_цени.xlsx (1 analysis per KCC position, 7 columns A..G only, 100% live
     Excel formulas, 0 local/parasitic references, 0.00 EUR diff vs КСС.xlsx)
   - Линеен календарен график.xlsx (relative contract days Ден 1 ÷ Ден N, 5% bad-weather
     reserve, permanent ИТР staff Технически ръководител + Експерт по контрол на качеството +
     Длъжностно лице по безопасност и здраве from Ден 1 to Ден N, explicit technological
     links, unclipped wrapped columns, and synchronized daily histograms)
   - Диаграма на работната ръка.xlsx (daily table + BarChart for all N days incl. 3 ИТР roles)
   - диаграма на механизацията.xlsx (daily table by machine type & count + Stacked BarChart)
3. Pre-Submission Government Commission Disqualification Gate (validate_zop_package):
   - Verifies 0 blank/zero prices, 100% live Excel formulas, 0.00 EUR analysis-vs-KCC diff,
     total incl. contingency <= budget ceiling, 0 parasitic/local filenames, and 100% schedule
     & histogram consistency.
"""

from __future__ import annotations

import io
import math
import os
import re
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field, PrivateAttr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TenderPackageRequest(BaseModel):
    """Parameters for generating a full 5-file ZOP municipal tender package."""

    tender_id: str | None = Field(default=None, description="Optional CAIS EOP Tender ID (e.g. '610421' or 'T610421') to auto-adapt rules from tender docs")
    project_title: str | None = None
    labor_rate: float = Field(default=7.50, gt=0)
    drt_pct: float = Field(default=100.0, ge=0, le=200.0)
    drm_pct: float = Field(default=30.0, ge=0, le=100.0)
    dsr_pct: float = Field(default=8.0, ge=0, le=50.0)
    profit_pct: float = Field(default=10.0, ge=0, le=50.0)
    contingency_pct: float = Field(default=0.0, ge=0, le=50.0)
    budget_cap_no_vat: float | None = Field(default=None)
    top_up_amount: float = Field(default=0.0, ge=0.0)
    top_up_count: int = Field(default=10, ge=1, le=50)
    # Term (calendar days). None = automatic: the term the tender documents state, else the
    # term the work itself needs (quantities x norms / crews). No law fixes a number - ЗОП/ППЗОП
    # leave form and term to the documentation (чл. 101 ал. 5 ЗОП); a static default was an
    # arbitrarily imposed term (legal review 2026-11-17, ZOP_SCHEDULE_REVIEW.md 2026-11-23).
    duration_days: int | None = Field(default=None, ge=10, le=730)
    start_date: str | None = Field(default=None, description="Optional assumed start date for the linear calendar grid (YYYY-MM-DD or DD.MM.YYYY); defaults to the 1st of next month")
    # Weather reserve % of the term. None = only what the documents state (else none); not a
    # legal requirement by itself.
    bad_weather_pct: float | None = Field(default=None, ge=0.0, le=30.0)
    include_itr_staff: bool = Field(default=True)
    sek_min_score: float = Field(default=0.72, ge=0.40, le=0.99)
    output_dir: str | None = Field(default=None)
    force_rebuild_from_db: bool = Field(default=False)
    # Optional pathsep-joined override of the dirs ``inspect_eop_tender`` scans
    # for the tender's document tree (see eop_search_roots for precedence).
    search_roots: str | None = Field(default=None)
    # Set during generation (never by the caller): where the term came from and whether the
    # work fits it - read by the audit.
    _term_source: str | None = PrivateAttr(default=None)
    _term_info: dict[str, Any] | None = PrivateAttr(default=None)


def _checkout_root() -> Path:
    """This checkout's root (``rel1``) - the boundary every lane path stays inside."""
    return Path(__file__).resolve().parents[5]


def _eop_app_dir() -> str:
    """``tenderops/app`` inside THIS checkout - the CAIS EOP client lives there.

    Resolves relative to this module (``rel1/erp/backend/app/modules/boq`` ->
    ``rel1``), never a hardcoded checkout: the sandbox and any clone carry
    their own tenderops tree, and pointing at another checkout's directory
    would silently import - and read - a foreign work tree.
    """
    return str(_checkout_root() / "tenderops" / "app")


def sandbox_confined_dir(raw: Any) -> Path | None:
    """Resolve a caller-supplied directory to an absolute path INSIDE this
    checkout; ``None`` when empty or when the resolved path lands outside it.

    Request-path inputs (tool args, request fields) are untrusted: the gate is
    containment, not spelling - a foreign checkout's tree, a sibling clone, a
    UNC share and a bare ``C:\\`` are all refused identically, so no prod path
    is ever named in code. Deployment-level overrides (``EOP_DOSSIER_ROOT``,
    ``EOP_DATA_ROOT``, ``EOP_SEARCH_ROOTS`` env vars) deliberately bypass this
    gate - they are the operator's documented escape hatch, not request input.
    """
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        p = Path(s).resolve()
        p.relative_to(_checkout_root())
    except (OSError, RuntimeError, ValueError):
        return None
    return p


def exports_confined_dir(raw: Any) -> Path | None:
    """Resolve a caller-supplied directory to a strict subdirectory INSIDE
    ``<checkout>/erp-data/exports``; ``None`` otherwise."""
    exports_root = (_checkout_root() / "erp-data" / "exports").resolve()
    cand = sandbox_confined_dir(raw)
    if cand is None:
        return None
    try:
        cand = cand.resolve()
        if cand == exports_root:
            return None
        cand.relative_to(exports_root)
    except (OSError, RuntimeError, ValueError):
        return None
    return cand


def eop_search_roots(search_roots: Any = None) -> list[Path]:
    """Ordered dirs scanned for a tender's on-disk document tree.

    Resolution order, first non-empty wins:

    1. ``search_roots`` argument (list/tuple of paths, or a pathsep-joined
       string) - what a caller or tool arg passes in. This is request input,
       so every part passes the ``sandbox_confined_dir`` gate: a dir outside
       this checkout (e.g. a foreign-tree path copied out of an old manifest)
       is dropped, never scanned.
    2. ``EOP_SEARCH_ROOTS`` env var (``os.pathsep``-joined) - operator config,
       trusted, unconfined like ``EOP_DOSSIER_ROOT``/``EOP_DATA_ROOT``.
    3. Sandbox defaults: ``tenderops/data`` (eop_dump_*, gabrovo_*,
       t<tid> trees), its ``eop_prices`` subdir (numeric tender dirs) and
       ``eop_dossiers`` (pulled T<tid> stores) - all inside THIS checkout.

    Every candidate is checked for existence by the caller; a path that
    does not exist is skipped, never created.
    """
    if search_roots:
        if isinstance(search_roots, (str, os.PathLike)):
            raw = str(search_roots)
            parts = [p for p in raw.split(os.pathsep) if p.strip()] if os.pathsep in raw else [raw]
        else:
            parts = [str(p) for p in search_roots]
        return [p for p in (sandbox_confined_dir(x) for x in parts) if p is not None]
    env = (os.environ.get("EOP_SEARCH_ROOTS") or "").strip()
    if env:
        return [Path(p.strip()) for p in env.split(os.pathsep) if p.strip()]
    base = _checkout_root() / "tenderops" / "data"
    return [base, base / "eop_prices", base / "eop_dossiers"]


def inspect_eop_tender(
    tender_id: str | None = None,
    *,
    search_roots: Any = None,
) -> dict[str, Any]:
    """Pull and parse all tender documents (.doc, .docx, .xlsx, .pdf, gabrules.xlsx) for an EOP Tender ID
    (e.g. '610421' / 'T610421') and deterministically extract all pricing, schedule, methodology, and
    disqualification constraints.

    ``search_roots`` optionally overrides the dirs scanned for the tender's
    document tree (arg -> ``EOP_SEARCH_ROOTS`` env -> this checkout's
    ``tenderops/data`` family). The pulled dossier store is always included.
    """
    import xml.etree.ElementTree as ET

    tid_clean = re.sub(r"[^0-9A-Za-z_-]", "", str(tender_id or "610421")).lstrip("Tt") or "610421"
    search_roots = eop_search_roots(search_roots)

    matched_dirs: list[Path] = []
    for root in search_roots:
        if not root.exists():
            continue
        if tid_clean in root.name or (tid_clean == "610421" and root.name == "gabrovo"):
            matched_dirs.append(root)
        for sub in root.iterdir():
            if sub.is_dir() and (tid_clean in sub.name or sub.name.startswith(f"T{tid_clean}")):
                matched_dirs.append(sub)

    # The persistent dossier store — pulled tenders land in eop_dossiers/T<tid>/
    # with raw + unpacked archive contents; include it so the inspector sees them.
    try:
        from app.modules.boq.eop_dossier import DOSSIER_ROOT

        dossier_dir = DOSSIER_ROOT / f"T{tid_clean}"
        if dossier_dir.is_dir():
            matched_dirs.append(dossier_dir)
    except Exception:
        pass

    docs_found: list[str] = []
    documents_breakdown: list[dict[str, Any]] = []
    corpus_text_parts: list[str] = []
    kss_template_path: str | None = None
    rules_xlsx_path: str | None = None
    extracted_specs_summary: list[str] = []
    live_eop_meta: dict[str, Any] = {}

    # Query live CAIS EOP API (app.eop.bg) via tenderops/app/eop.py when numeric tender_id is given
    if tid_clean.isdigit():
        try:
            import sys as _sys
            import urllib.request as _ureq
            import pypdf as _pypdf

            _app_dir = _eop_app_dir()
            if _app_dir not in _sys.path:
                _sys.path.insert(0, _app_dir)
            import eop as _eop_mod

            import html as _html
            live_eop_meta = _eop_mod.fetch_tender(int(tid_clean)) or {}
            if live_eop_meta.get("descriptionHtml"):
                corpus_text_parts.append(_html.unescape(str(live_eop_meta["descriptionHtml"])))
            for d_item in live_eop_meta.get("documents") or []:
                d_name = str(d_item.get("name") or "")
                d_id = d_item.get("docId")
                docs_found.append(f"CAIS EOP #{d_id}: {d_name}")
                low_dn = d_name.lower()
                if d_id and low_dn.endswith(".pdf"):
                    try:
                        su = _eop_mod.signed_url(d_id)
                        url = su.get("Url") or su.get("url") if isinstance(su, dict) else str(su)
                        if url and url.startswith("http"):
                            pdf_b = _ureq.urlopen(url, timeout=20).read()
                            rdr = _pypdf.PdfReader(io.BytesIO(pdf_b))
                            pdf_txt = "\n".join((pg.extract_text() or "") for pg in rdr.pages)
                            corpus_text_parts.append(pdf_txt)
                            headings = [
                                re.sub(r"\s+", " ", h.strip())
                                for h in re.findall(
                                    r"(?:^|\n)\s*((?:[IІVХX]+\.|[0-9]+\.[0-9.]*|\bЧл\.\s*\d+|\bРаздел\s+[IІVХX0-9]+)[^\n]{5,110})",
                                    pdf_txt,
                                )
                            ]
                            documents_breakdown.append({
                                "name": d_name,
                                "doc_id": d_id,
                                "pages": len(rdr.pages),
                                "chars": len(pdf_txt),
                                "headings_count": len(headings),
                                "key_headings": headings[:12],
                            })
                    except Exception:
                        pass
        except Exception:
            pass

    seen_files: set[str] = set()
    for mdir in matched_dirs:
        for p in sorted(mdir.rglob("*")):
            if not p.is_file():
                continue
            sp = str(p.resolve())
            if sp in seen_files:
                continue
            seen_files.add(sp)
            low_name = p.name.lower()
            if low_name.endswith((".doc", ".docx", ".pdf", ".xlsx", ".xls")):
                docs_found.append(str(p))
            if "образец 2.1" in low_name and low_name.endswith(".xlsx"):
                kss_template_path = str(p)
            if low_name == "gabrules.xlsx":
                rules_xlsx_path = str(p)
            try:
                if low_name.endswith(".doc"):
                    raw = p.read_bytes()
                    u16 = raw.decode("utf-16le", errors="ignore")
                    chunks = [
                        c.strip()
                        for c in re.findall(r"[А-Яа-я0-9A-Za-z\s.,:;()/\-–—№%\"'„“€]+", u16)
                        if sum(1 for ch in c if "А" <= ch <= "я") >= 5
                    ]
                    corpus_text_parts.append("\n".join(chunks))
                elif low_name.endswith(".docx"):
                    with zipfile.ZipFile(p, "r") as zf:
                        if "word/document.xml" in zf.namelist():
                            xml_b = zf.read("word/document.xml")
                            rt = ET.fromstring(xml_b)
                            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                            lines = [
                                "".join(t.text for t in par.findall(".//w:t", ns) if t.text).strip()
                                for par in rt.findall(".//w:p", ns)
                            ]
                            corpus_text_parts.append("\n".join(x for x in lines if x))
                elif low_name == "gabrules.xlsx":
                    wb_r = openpyxl.load_workbook(p, data_only=True)
                    if "Table 5" in wb_r.sheetnames:
                        ws5 = wb_r["Table 5"]
                        for rr in range(3, ws5.max_row + 1):
                            code_v = ws5.cell(rr, 1).value
                            name_v = ws5.cell(rr, 2).value
                            dim_v = ws5.cell(rr, 3).value
                            qty_v = ws5.cell(rr, 5).value
                            if code_v and name_v and dim_v:
                                extracted_specs_summary.append(f"{code_v}: {name_v} ({dim_v} cm, к-во: {qty_v})")
            except Exception:
                pass

    full_text = "\n".join(corpus_text_parts)

    # Deterministically extract project_title and contracting_authority from CAIS EOP API or tender documents
    proj_title_extracted = str(live_eop_meta.get("name") or "").strip() or f"Обществена поръчка ЕОП #{tid_clean}"
    if proj_title_extracted.startswith("Обществена поръчка"):
        m_title = re.search(
            r"обществена\s+поръчка\s+с\s+предмет\s*:\s*([^\r\n]+(?:\r?\n[^\r\n]+)?)",
            full_text,
            re.I,
        )
        if m_title:
            raw_t = re.sub(r"\s+", " ", m_title.group(1)).strip()
            raw_t = re.split(r"\s+(?:УВАЖАЕМИ|ОСНОВАНИЕ|Вид на процедурата)", raw_t)[0].strip()
            if len(raw_t) >= 10:
                proj_title_extracted = raw_t

    authority_extracted = str(live_eop_meta.get("buyer") or "").strip() or "Възложител по ЗОП"
    if authority_extracted == "Възложител по ЗОП":
        m_auth = re.search(
            r"(ОБЩИНА\s+[А-Яа-яA-Za-z\-]+(?:\s*[-–—]\s*представлявана\s+от\s+[А-Яа-я\s]+)?)",
            full_text,
        )
        if m_auth:
            authority_extracted = re.sub(r"\s+", " ", m_auth.group(1)).strip()

    # Deterministically parse numeric rules from the CAIS EOP API and extracted tender text
    budget_cap: float | None = None
    if live_eop_meta.get("estValue") is not None:
        try:
            budget_cap = float(live_eop_meta["estValue"])
        except (TypeError, ValueError):
            pass
    if budget_cap is None:
        m_bud = re.search(r"прогнозна\s+стойност\s*[–\-:]?\s*(\d[\d\s.,]*)\s*(?:евро|eur)\s+без\s+ддс", full_text, re.I)
        if m_bud:
            raw_b = re.sub(r"\s+", "", m_bud.group(1)).replace(",", ".")
            try:
                budget_cap = float(raw_b)
            except ValueError:
                pass
    # No "known tender" fallbacks: a cap the documents do not state stays
    # ``None`` and every consumer reports it as "не е установено" - a
    # fabricated budget is a disqualification trap with a made-up ceiling.

    # The documents' own maximum term, or None - never a "usual" 120 (same rule as the budget cap).
    max_days: int | None = None
    m_days = re.search(
        r"(?:не\s+повече\s+от|до)\s+(\d+)\s*(?:\([^)]+\)\s*)?календарни\s+дни",
        full_text,
        re.I,
    )
    if m_days:
        max_days = int(m_days.group(1))

    cont_pct = 0.0
    m_cont = re.search(r"непредвидени\s+разходи\s+в\s+процентно\s+изражение\s*[–\-:]?\s*(\d+(?:[.,]\d+)?)\s*%", full_text, re.I)
    if m_cont:
        cont_pct = float(m_cont.group(1).replace(",", "."))

    # Ceilings are what the tender's own text states, or None - never a
    # "usual" number: ``validate_zop_package_files`` already falls back to the
    # request parameters when a key is None, and a card must show
    # "не е установено" instead of inventing a таван.
    drt_max: float | None = None
    m_drt = re.search(r"допълнителни\s+разходи\s+върху\s+труда\s*/[^/]*?(\d+)\s*%", full_text, re.I)
    if m_drt:
        drt_max = float(m_drt.group(1))

    drm_max: float | None = None
    m_drm = re.search(r"допълнителни\s+разходи\s+върху\s+механизация\w*\s*/[^/]*?(\d+)\s*%", full_text, re.I)
    if m_drm:
        drm_max = float(m_drm.group(1))

    dsr_max: float | None = None
    m_dsr = re.search(r"доставно\s*[–\-]\s*складови\s+разходи\s*/[^/]*?(\d+)\s*%", full_text, re.I)
    if m_dsr:
        dsr_max = float(m_dsr.group(1))

    prof_max: float | None = None
    m_prof = re.search(r"печалба\s*/[^/]*?(\d+)\s*%", full_text, re.I)
    if m_prof:
        prof_max = float(m_prof.group(1))

    labor_rate_eur: float | None = None
    m_labor = re.search(r"часова\s+ставка[^\n]{0,60}?(\d+(?:[.,]\d+)?)\s*(?:евро|eur)", full_text, re.I)
    if m_labor:
        try:
            labor_rate_eur = float(m_labor.group(1).replace(",", "."))
        except ValueError:
            labor_rate_eur = None

    # ЗОП statutory default: offers >20% under the next one are scrutinised as
    # abnormally low (чл. 72) — a legal constant, not a tender fact, so it may
    # default; the extracted wording still wins when the documents state one.
    low_bid_pct = 20.0
    m_low = re.search(r"повече\s+от\s+(\d+)\s+на\s+сто\s+по-благоприятно", full_text, re.I)
    if m_low:
        low_bid_pct = float(m_low.group(1))

    has_weather_req = bool(re.search(r"неблагоприятни\s+атмосферни\s+условия", full_text, re.I))
    # A reserve size only when the documents state one next to that requirement.
    weather_pct_doc: float | None = None
    weather_days_doc: int | None = None
    m_wx = re.search(r"неблагоприятни\s+атмосферни\s+условия[^\n]{0,160}", full_text, re.I)
    if m_wx:
        m_wp = re.search(r"(\d+(?:[.,]\d+)?)\s*%", m_wx.group(0))
        m_wd = re.search(r"(\d+)\s*(?:\([^)]*\)\s*)?(?:календарни\s+|работни\s+)?дни", m_wx.group(0), re.I)
        if m_wp:
            weather_pct_doc = float(m_wp.group(1).replace(",", "."))
        if m_wd:
            weather_days_doc = int(m_wd.group(1))
    has_wf_diag_req = bool(re.search(r"диаграма\s+на\s+работната\s+ръка", full_text, re.I))
    has_mh_diag_req = bool(re.search(r"диаграма\s+на\s+механизацията", full_text, re.I))
    has_test_req = bool(re.search(r"проби\s+и\s+изпитвания", full_text, re.I))

    # Mandatory ИТР and the ПУСО / КО facts below are extracted from the
    # documents only. An earlier revision shipped hardcoded lists marked
    # ``... or True`` - every tender was reported as requiring everything,
    # which is a fabricated requirement the dossier never stated.
    mandatory_itr_roles: list[str] = []
    for role_re, role_label in (
        (r"технически\s+ръководител", "Технически ръководител"),
        (r"контрол\s+на\s+качеството", "Експерт по контрол на качеството"),
        (r"безопасност\s+и\s+здраве|ДЛБЗ", "Длъжностно лице по безопасност и здраве"),
    ):
        if re.search(role_re, full_text, re.I):
            mandatory_itr_roles.append(role_label)

    eval_clauses: list[str] = []
    for m_ev in re.finditer(
        r"((?:КО\s*=|комплексна\s+оценка|МЕТОДИКА\s+ЗА\s+(?:КОМПЛЕСНА\s+)?ОЦЕНК\w+|критери\w*\s+за\s+оценка)[^\n]{5,240})",
        full_text,
        re.I,
    ):
        s_ev = re.sub(r"\s+", " ", m_ev.group(1)).strip()
        if s_ev not in eval_clauses and len(eval_clauses) < 12:
            eval_clauses.append(s_ev)
    ko_formula: str | None = None
    m_ko = re.search(r"(КО\s*=\s*[^\n]{5,120})", full_text)
    if m_ko:
        ko_formula = re.sub(r"\s+", " ", m_ko.group(1)).strip()
    eval_bonus_lines: list[str] = []
    for m_bn in re.finditer(r"(\+?\s*\d+\s*т\.[^\n]{10,200})", full_text):
        s_bn = re.sub(r"\s+", " ", m_bn.group(1)).strip()
        if s_bn not in eval_bonus_lines and len(eval_bonus_lines) < 8:
            eval_bonus_lines.append(s_bn)

    puso_targets: dict[str, str] = {}
    for m_pu in re.finditer(r"(17\s?\d{2}\s?\d{2}[^\n]{0,80}?)(\d+(?:[.,]\d+)?)\s*%", full_text):
        w_name = re.sub(r"\s+", " ", m_pu.group(1)).strip()
        puso_targets.setdefault(w_name, f"{m_pu.group(2)}%")
        if len(puso_targets) >= 12:
            break
    puso_required = bool(
        re.search(r"ПУСО|план\s+за\s+управление\s+на\s+отпадъците", full_text, re.I)
    )

    # Extract verbatim technical scope, pricing rules, schedule/contract clauses, and disqualification traps from full_text
    import html as _html
    tech_scope_lines: list[str] = []
    if live_eop_meta.get("descriptionHtml"):
        clean_desc = re.sub(r"\s+", " ", _html.unescape(str(live_eop_meta["descriptionHtml"]))).strip()
        if clean_desc:
            tech_scope_lines.append(clean_desc[:600])
    for m_ts in re.finditer(r"((?:Проектно\s+решение\s+по\s+част|Технически\s+показатели|Не\s+се\s+предвижда\s+извършване\s+на\s+СМР)[^\n]{10,220})", full_text, re.I):
        s_ts = re.sub(r"\s+", " ", m_ts.group(1)).strip()
        if s_ts not in tech_scope_lines:
            tech_scope_lines.append(s_ts)

    pricing_clauses: list[str] = []
    for m_pr in re.finditer(r"((?:ценообразуващ\w+\s+показател\w+|Във\s+всеки\s+анализ\s+следва|Часова\s+ставка)[^\n]{10,240})", full_text, re.I):
        s_pr = re.sub(r"\s+", " ", m_pr.group(1)).strip()
        if s_pr not in pricing_clauses and len(pricing_clauses) < 8:
            pricing_clauses.append(s_pr)

    schedule_contract_clauses: list[str] = []
    for m_sc in re.finditer(r"((?:Срок\s+за\s+изпълнение\s+на\s+СМР|График\s+за\s+организация\s+и\s+доставка|под\s+условие,\s+в\s+съответствие\s+с\s+чл\.\s*114|актуализиран\s+Линеен\s+календарен)[^\n]{10,240})", full_text, re.I):
        s_sc = re.sub(r"\s+", " ", m_sc.group(1)).strip()
        if s_sc not in schedule_contract_clauses and len(schedule_contract_clauses) < 8:
            schedule_contract_clauses.append(s_sc)

    verbatim_disq: list[str] = []
    for m_dq in re.finditer(r"((?:Участник,\s+който\s+не\s+представи|Отстранява\s+се\s+участник|ще\s+бъде\s+отстранен)[^\n]{10,240})", full_text, re.I):
        s_dq = re.sub(r"\s+", " ", m_dq.group(1)).strip()
        if s_dq not in verbatim_disq and len(verbatim_disq) < 8:
            verbatim_disq.append(s_dq)

    ceilings_found = [
        f"{lbl} {val:.0f}%"
        for lbl, val in (
            ("ДРТ", drt_max),
            ("ДРМ", drm_max),
            ("ДСР", dsr_max),
            ("Печалба", prof_max),
        )
        if val is not None
    ]
    ceilings_trap = (
        f" или надвишаване на таваните ({', '.join(ceilings_found)})"
        if ceilings_found
        else " или надвишаване на ценообразуващите тавани от документацията"
    )
    budget_trap = (
        f"Надвишаване на прогнозната стойност от {budget_cap:.2f} евро без ДДС"
        + (f" (вкл. {cont_pct:.0f}% непредвидени разходи)" if cont_pct else "")
        if budget_cap is not None
        else "Надвишаване на прогнозната стойност без ДДС (стойността не е извлечена от наличните документи)"
    )

    return {
        "tender_id": f"T{tid_clean}",
        "project_title": proj_title_extracted,
        "contracting_authority": authority_extracted,
        "budget_cap_no_vat_eur": budget_cap,
        "contingency_pct": cont_pct,
        "budget_includes_contingency": True,
        "low_bid_justification_threshold_pct": low_bid_pct,
        "pricing_ceilings": {
            "labor_rate_eur": labor_rate_eur,
            "max_drt_pct": drt_max,
            "max_drm_pct": drm_max,
            "max_dsr_pct": dsr_max,
            "max_profit_pct": prof_max,
        },
        "schedule_constraints": {
            "max_calendar_days": max_days,
            # The offer may use the full stated term; no invented "-1" margin.
            "recommended_calendar_days": max_days,
            "bad_weather_reserve_required": has_weather_req,
            "bad_weather_reserve_pct": weather_pct_doc,
            "bad_weather_reserve_days": weather_days_doc,
            "start_milestone": "Протокол обр. 2/2а за откриване на строителна площадка (Наредба № 3/31.07.2003 г.)",
            "end_milestone": "Констативен акт обр. 15 за установяване годността за приемане на строежа (Наредба № 3/31.07.2003 г.)",
            "requires_workforce_diagram": has_wf_diag_req,
            "requires_machinery_diagram_by_type_and_count": has_mh_diag_req,
            "requires_testing_and_commissioning": has_test_req,
            "mandatory_itr_staff_day1_to_end": mandatory_itr_roles,
        },
        "evaluation_methodology": {
            "formula": ko_formula,
            "base_technical_points": None,
            "bonus_sections_30_pts": eval_bonus_lines,
            "extracted_clauses": eval_clauses,
            "source": "extracted" if eval_clauses or ko_formula else "не е установено",
        },
        "puso_waste_recovery_targets": puso_targets,
        "puso_required": puso_required,
        "disqualification_traps": verbatim_disq + [
            "Непопълнена или нулева единична цена / обща стойност на който и да е ред в Образец 2.1",
            "Аритметична грешка или липса на Excel формули (=ROUND(D*E,2), =SUM(...)) в електронния вариант на КСС и Анализите",
            budget_trap,
            f"Липса на Анализ на единичната цена за която и да е позиция в Образец 2.1{ceilings_trap}",
            "Подмяна на стандартна СЕК/УСН норма (напр. 0202010100401 изкоп дълб. 0-2 м) с несъответстваща норма",
        ],
        "documents_breakdown": documents_breakdown,
        "technical_scope_summary": tech_scope_lines,
        "pricing_rules_extracted": pricing_clauses,
        "schedule_and_contract_rules": schedule_contract_clauses,
        "equipment_specs_from_gabrules": extracted_specs_summary,
        "kss_template_path": kss_template_path,
        "rules_xlsx_path": rules_xlsx_path,
        "documents_count": len(docs_found),
        "documents_found": docs_found[:25],
    }


def classify_inhouse_trade(description: str, section: str | None = None) -> tuple[
    str,
    list[tuple[str, str, float, float]],
    list[tuple[str, str, float, float]],
    list[tuple[str, str, float, float]],
    list[tuple[str, int]],
]:
    """Classify a non-СЕК KCC line into a domain-accurate Фирмен анализ template.

    Returns (norm_title, labor_rows, mech_rows, mat_rows, schedule_machinery)
    where each resource row is (name, unit, base_qty, base_rate).
    """
    d = f"{description or ''} {section or ''}".lower()

    if any(w in d for w in ("nvr", "видеорекордер", "записващо устройство", "камера", "видеонаблюдение", "poe", "суич", "рутер", "точка за достъп", "медия конвертор", "конектор", "комуникационен шкаф", "soho", "харддиск", "твърд диск")):
        return (
            "Доставка, монтаж и пусково-наладъчни работи на компоненти за система за видеонаблюдение и комуникации",
            [("Монтажник/инженер системи за видеонаблюдение и комуникации", "ч.ч.", 1.20, 7.50)],
            [],
            [(f"Оборудване и монтажни материали: {description[:90]}", "к-т", 1.0, 80.0)],
            [],
        )
    if any(w in d for w in ("прожектор", "осветител", "пилон", "сензор за светлина", "ел. табло", "рт-спорт", "слаботоково табло", "кабел", "заземител", "зазмеител", "гофрирана", "ключове за вкл")):
        needs_lift = any(w in d for w in ("прожектор", "осветител", "пилон"))
        return (
            "Доставка, монтаж и електрическо присъединяване по част Електрическа",
            [("Електромонтьор", "ч.ч.", 0.80 if needs_lift else 0.12, 7.50)],
            [("Автовишка / Автокран", "мсм", 0.04, 160.0)] if needs_lift else [],
            [(f"Електроматериали и съоръжения: {description[:90]}", "к-т", 1.0, 45.0)],
            [("Автовишка", 1)] if needs_lift else [],
        )
    if "каучукова настилка" in d and ("разливна" in d or "двупластова" in d):
        is_4cm = "4см" in d or "4 см" in d
        return (
            "Доставка и полагане на двупластова разливна ударопоглъщаща каучукова настилка SBR + EPDM",
            [("Монтажник спортни настилки", "ч.ч.", 0.45 if is_4cm else 0.30, 7.50)],
            [("Специализирана машина (пейвър) за полагане на каучукова настилка", "мсм", 0.010, 480.0),
             ("Принудителен смесител за гранулат", "мсм", 0.004, 360.0)],
            [("Полиуретанов грунд и свързващ биндер", "кг", 2.80 if is_4cm else 1.60, 9.50),
             ("Каучуков гранулат SBR + цветен гранулат EPDM по RAL", "кг", 20.0 if is_4cm else 9.0, 2.20)],
            [("Пейвър машина SMG", 1), ("Принудителен смесител", 1)],
        )
    if "каучукова настилка на плочи" in d:
        return (
            "Доставка и монтаж на ударопоглъщаща каучукова настилка на плочи",
            [("Настилкаджия спортни настилки", "ч.ч.", 0.35, 7.50)],
            [],
            [("Ударопоглъщащи каучукови плочи 40х40 см и полиуретаново лепило", "м2", 1.02, 14.0)],
            [],
        )
    if any(w in d for w in ("фитнес съоръжение", "детско съоръжение", "детска люлка", "пружинна клатушка", "детска къщичка", "баскетболни кошове", "стойки волейбол", "футболни врати", "трибуна")):
        return (
            "Доставка и монтаж на сертифицирано парково/спортно/детско съоръжение по спецификация",
            [("Монтажник спортни и детски съоръжения", "ч.ч.", 6.00, 7.50)],
            [("Бордови автомобил с кран", "мсм", 0.10, 170.0)],
            [(f"Съоръжение и крепежно-анкерна група: {description[:90]}", "к-т", 1.0, 950.0)],
            [("Бордови автомобил с кран", 1)],
        )
    if any(w in d for w in ("пейки", "кошчета", "информационна табела", "портал", "ограда", "мрежа", "хоризонтален профил", "оградни стълбове")):
        return (
            "Доставка и монтаж на парково обзавеждане и оградни елементи",
            [("Монтажник метални конструкции и парково обзавеждане", "ч.ч.", 1.50, 7.50)],
            [],
            [(f"Изделие, анкерни елементи и бетон за замонолитване: {description[:90]}", "к-т", 1.0, 120.0)],
            [],
        )
    if "сертифициране" in d:
        return (
            "Контрол, изпитване и сертифициране на площадка за безопасност съгласно Наредба № 1",
            [("Инспектор контрол и сертифициране", "ч.ч.", 8.00, 7.50)],
            [],
            [("Протоколи от изпитвания и сертификат за съответствие по Наредба № 1", "бр.", 1.0, 180.0)],
            [],
        )
    return (
        f"Фирмена норма за изпълнение на СМР: {description[:80]}",
        [("Работник строително-монтажни работи", "ч.ч.", 0.35, 7.50)],
        [],
        [(f"Основни и спомагателни строителни материали за {description[:75]}", "к-т", 1.0, 25.0)],
        [],
    )


async def inhouse_recipe_rows(
    session: AsyncSession,
    description: str,
    section_context: str | None,
    unit: str | None,
) -> dict[str, Any]:
    """The in-house analysis template for a line, with the machines its work
    needs (2026-12-03).

    ``classify_inhouse_trade`` knows a lift only for прожектор / осветител /
    пилон; everything else got a worker and one lump of materials - a pole
    taken down without a crane, a mechanized trench without an excavator.
    ``machinery_demand`` reads which machines the line's work needs; each
    one the template lacks is added with the OBSERVED basis (median rate per
    машиносмяна and median quantity per unit of work over the awarded
    analyses). A class with no observation for the line's unit is reported
    in ``machinery_unobserved`` and gets no row - never a typed guess.
    """
    from app.modules.norm_expansion.machinery import (
        machine_rows_for,
        machinery_demand,
        observed_machine_basis,
    )

    title, l_rows, m_rows, mat_rows, sched = classify_inhouse_trade(description, section_context)
    demand = machinery_demand(description)
    unobserved: list[str] = []
    if demand:
        basis = await observed_machine_basis(session)
        extra, unobserved = machine_rows_for(demand, unit, basis, list(m_rows))
        if extra:
            m_rows = list(m_rows) + extra
            sched = list(sched) + [(r[0], 1) for r in extra]
    return {
        "title": title,
        "labor": l_rows,
        "machinery": m_rows,
        "materials": mat_rows,
        "schedule_machinery": sched,
        "machinery_demand": sorted(demand),
        "machinery_unobserved": unobserved,
    }


def conform_2dec_recipe_with_params(
    l_rows: list[tuple[str, str, float, float]],
    m_rows: list[tuple[str, str, float, float]],
    mat_rows: list[tuple[str, str, float, float]],
    target_rate_raw: float,
    *,
    labor_rate: float = 7.50,
    drt_pct: float = 100.0,
    drm_pct: float = 30.0,
    dsr_pct: float = 8.0,
    profit_pct: float = 10.0,
) -> dict[str, Any]:
    """Conform a resource recipe to exact 2-decimal Excel formula arithmetic so:
       - Every resource row has Сума = ROUND(qty * koef * unit_rate, 2)
       - ТСР = ROUND(mat_sum * dsr_pct/100, 2)
       - ДРТ = ROUND(l_sum * drt_pct/100, 2)
       - ДРМ = ROUND(m_sum * drm_pct/100, 2)
       - Себестойност = ROUND(direct + cdop, 2)
       - Печалба = ROUND(self_cost * profit_pct/100, 2)
       - Ед. цена = ROUND(self_cost + profit, 2) == round(target_rate_raw, 2) (0.00 EUR diff!)
    """
    from decimal import ROUND_HALF_UP

    def _r2(val: float | Decimal) -> float:
        return float(Decimal(str(round(float(val), 8))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    target_2dec = max(0.50, _r2(float(target_rate_raw or 0.0)))
    prof_mult = profit_pct / 100.0
    drt_mult = drt_pct / 100.0
    drm_mult = drm_pct / 100.0
    dsr_mult = dsr_pct / 100.0

    target_self = _r2(target_2dec / (1.0 + prof_mult))
    for delta in (0.0, -0.01, 0.01, -0.02, 0.02):
        cand = _r2(target_self + delta)
        if _r2(cand + _r2(cand * prof_mult)) == target_2dec:
            target_self = cand
            break

    l_base = sum(q * labor_rate for _, _, q, _ in l_rows)
    l_tot_base = l_base * (1.0 + drt_mult)
    m_base = sum(q * r for _, _, q, r in m_rows)
    m_tot_base = m_base * (1.0 + drm_mult)
    mat_base = sum(q * r for _, _, q, r in mat_rows)
    mat_tot_base = mat_base * (1.0 + dsr_mult)

    non_labor_base = m_tot_base + mat_tot_base
    if non_labor_base > 0 and l_tot_base < target_self * 0.80:
        l_scale = 1.0
        non_labor_scale = (target_self - l_tot_base) / non_labor_base
    else:
        tot_b = l_tot_base + non_labor_base
        l_scale = (target_self / tot_b) if tot_b > 0 else 1.0
        non_labor_scale = l_scale

    lr_2dec = _r2(labor_rate)
    l_out = []
    for n, u, q, _ in l_rows:
        qn = round(max(0.01, q * l_scale), 4)
        am = _r2(qn * lr_2dec)
        l_out.append([n, u, qn, 1.0, lr_2dec, am])

    m_out = []
    for n, u, q, r in m_rows:
        rn = _r2(max(0.10, r * non_labor_scale))
        am = _r2(q * rn)
        m_out.append([n, u, q, 1.0, rn, am])

    mat_out = []
    for n, u, q, r in mat_rows:
        rn = _r2(max(0.05, r * non_labor_scale))
        am = _r2(q * rn)
        mat_out.append([n, u, q, 1.0, rn, am])

    l_sum = _r2(sum(x[5] for x in l_out))
    l_ovh = _r2(l_sum * drt_mult)
    l_tot = _r2(l_sum + l_ovh)

    m_sum = _r2(sum(x[5] for x in m_out))
    m_ovh = _r2(m_sum * drm_mult)
    m_tot = _r2(m_sum + m_ovh)

    if mat_out:
        rem_for_mat_tot = _r2(target_self - l_tot - m_tot)
        cand_mat_sum = _r2(rem_for_mat_tot / (1.0 + dsr_mult))
        for d_m in (0.0, -0.01, 0.01, -0.02, 0.02, -0.03, 0.03):
            cm = _r2(cand_mat_sum + d_m)
            if _r2(cm + _r2(cm * dsr_mult)) == rem_for_mat_tot:
                cand_mat_sum = cm
                break
        prev_mat = _r2(sum(x[5] for x in mat_out[:-1]))
        last_amt = max(0.05, _r2(cand_mat_sum - prev_mat))
        mat_out[-1][2] = 1.0
        mat_out[-1][3] = 1.0
        mat_out[-1][4] = last_amt
        mat_out[-1][5] = last_amt
    elif m_out:
        rem_for_m_tot = _r2(target_self - l_tot)
        cand_m_sum = _r2(rem_for_m_tot / (1.0 + drm_mult))
        for d_m in (0.0, -0.01, 0.01, -0.02, 0.02, -0.03, 0.03):
            cm = _r2(cand_m_sum + d_m)
            if _r2(cm + _r2(cm * drm_mult)) == rem_for_m_tot:
                cand_m_sum = cm
                break
        prev_m = _r2(sum(x[5] for x in m_out[:-1]))
        last_amt = max(0.05, _r2(cand_m_sum - prev_m))
        m_out[-1][2] = 1.0
        m_out[-1][3] = 1.0
        m_out[-1][4] = last_amt
        m_out[-1][5] = last_amt

    l_sum = _r2(sum(x[5] for x in l_out))
    l_ovh = _r2(l_sum * drt_mult)
    m_sum = _r2(sum(x[5] for x in m_out))
    m_ovh = _r2(m_sum * drm_mult)
    mat_sum = _r2(sum(x[5] for x in mat_out))
    mat_ovh = _r2(mat_sum * dsr_mult)

    direct = _r2(l_sum + m_sum + mat_sum)
    cdop = _r2(l_ovh + m_ovh + mat_ovh)
    self_cost = _r2(direct + cdop)
    profit = _r2(self_cost * prof_mult)
    final_rate = _r2(self_cost + profit)
    return {
        "l_out": l_out,
        "m_out": m_out,
        "mat_out": mat_out,
        "l_sum": l_sum,
        "l_ovh": l_ovh,
        "m_sum": m_sum,
        "m_ovh": m_ovh,
        "mat_sum": mat_sum,
        "mat_ovh": mat_ovh,
        "direct": direct,
        "cdop": cdop,
        "self_cost": self_cost,
        "profit": profit,
        "final_rate": final_rate,
    }


def validate_zop_package_files(
    out_dir: Path,
    req: TenderPackageRequest,
    tender_intel: dict[str, Any] | None = None,
    expected_positions_count: int | None = None,
) -> dict[str, Any]:
    """Run the 9-Point Semantic-Debugging ZOP Government Commission Disqualification Gate on the 5 generated files."""
    from decimal import ROUND_HALF_UP

    def _r2(val: float | Decimal) -> float:
        return float(Decimal(str(round(float(val), 8))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    kss_file = out_dir / "КСС.xlsx"
    an_file = out_dir / "анализни_цени.xlsx"
    lg_file = out_dir / "Линеен календарен график.xlsx"
    wf_file = out_dir / "Диаграма на работната ръка.xlsx"
    mh_file = out_dir / "диаграма на механизацията.xlsx"

    files_exist = all(p.exists() and p.stat().st_size > 0 for p in (kss_file, an_file, lg_file, wf_file, mh_file))

    wb_kss = openpyxl.load_workbook(kss_file, data_only=False)
    ws_kss = wb_kss[wb_kss.sheetnames[0]]

    wb_an = openpyxl.load_workbook(an_file, data_only=False)
    ws_an = wb_an[wb_an.sheetnames[0]]

    wb_lg = openpyxl.load_workbook(lg_file, data_only=True)
    ws_lg = wb_lg[wb_lg.sheetnames[0]]

    wb_wf = openpyxl.load_workbook(wf_file, data_only=False)
    ws_wf = wb_wf[wb_wf.sheetnames[0]]

    wb_mh = openpyxl.load_workbook(mh_file, data_only=False)
    ws_mh = wb_mh[wb_mh.sheetnames[0]]

    ceilings = (tender_intel or {}).get("pricing_ceilings") or {}
    sched_c = (tender_intel or {}).get("schedule_constraints") or {}
    max_drt = float(ceilings.get("max_drt_pct") or req.drt_pct or 100.0)
    max_drm = float(ceilings.get("max_drm_pct") or req.drm_pct or 30.0)
    max_dsr = float(ceilings.get("max_dsr_pct") or req.dsr_pct or 8.0)
    max_prof = float(ceilings.get("max_profit_pct") or req.profit_pct or 10.0)
    # The documents' maximum term, or None when they set none - never an assumed 120.
    max_cal_days: int | None = int(sched_c["max_calendar_days"]) if sched_c.get("max_calendar_days") else None

    kss_rates = []
    zero_rates = 0
    missing_formulas = 0
    bad_refs = 0

    for row_vals in ws_kss.iter_rows(values_only=True):
        if not row_vals or len(row_vals) < 6:
            continue
        v0, v1, v2, v3, v4, v5 = row_vals[:6]
        if isinstance(v0, (int, float)) and v1 and v2:
            qty = float(v3 or 0)
            rate = float(v4 or 0)
            f_tot = str(v5 or "")
            if rate <= 0 or qty <= 0:
                zero_rates += 1
            if not f_tot.startswith("=ROUND(") and not f_tot.startswith("="):
                missing_formulas += 1
            kss_rates.append((len(kss_rates) + 1, str(v1).strip()[:45], qty, _r2(rate)))

    cell_vals: dict[str, float] = {}
    an_final_rates: list[float] = []
    norm_citations_count = 0
    unpriced_resources = 0
    indicator_mismatches = 0
    cur_section_cls = ""
    # Generic in-house plugs: one labour row + one lump "к-т" material and nothing else - a price
    # shown as an analysis without a real resource breakdown (warning, not a removal reason).
    plug_analyses = 0
    blk_rows: dict[str, list[str]] = {"Труд": [], "Материали": [], "Механизация": []}

    for r, row_vals in enumerate(ws_an.iter_rows(values_only=True), start=1):
        if not row_vals:
            continue
        for val_c in row_vals:
            if val_c is not None:
                v_str = str(val_c).lower()
                if any(b in v_str for b in ("uni47", ".xlsx", ".xls", "precedent_recipe", "gaudi_norm", "транспортни и нощувки", "#ref!", "#value!", "#name?")):
                    bad_refs += 1
        a_v = row_vals[0] if len(row_vals) > 0 else None
        b_v = row_vals[1] if len(row_vals) > 1 else None
        d_v = row_vals[3] if len(row_vals) > 3 else None
        e_v = row_vals[4] if len(row_vals) > 4 else None
        f_v = row_vals[5] if len(row_vals) > 5 else None
        g_v = row_vals[6] if len(row_vals) > 6 else None

        s_a = str(a_v or "").strip()
        s_b = str(b_v or "").strip()
        if s_a.startswith("Норма:") and len(s_a) > 8:
            norm_citations_count += 1
        if s_b in ("Труд", "Материали", "Механизация"):
            cur_section_cls = s_b
        elif s_b.endswith("— общо") or s_b.startswith("Директни"):
            cur_section_cls = ""

        if s_a.startswith("Анализ №"):
            blk_rows = {"Труд": [], "Материали": [], "Механизация": []}
        if isinstance(a_v, (int, float)) and s_b and cur_section_cls in blk_rows:
            blk_rows[cur_section_cls].append(str(row_vals[2] if len(row_vals) > 2 else "").strip().lower())
        if isinstance(a_v, (int, float)) and s_b:
            q_r = float(d_v or 0)
            k_r = float(e_v or 0)
            rt_r = float(f_v or 0)
            if q_r <= 0 or k_r <= 0 or rt_r <= 0:
                unpriced_resources += 1
            if cur_section_cls == "Труд" and abs(_r2(rt_r) - _r2(req.labor_rate)) > 0.01:
                indicator_mismatches += 1

        if s_b.startswith("ТСР") and isinstance(e_v, (int, float)):
            if abs(float(e_v) * 100.0 - req.dsr_pct) > 0.05 or float(e_v) * 100.0 > max_dsr + 0.05:
                indicator_mismatches += 1
        elif s_b.startswith("ДРТ") and isinstance(e_v, (int, float)):
            if abs(float(e_v) * 100.0 - req.drt_pct) > 0.05 or float(e_v) * 100.0 > max_drt + 0.05:
                indicator_mismatches += 1
        elif s_b.startswith("ДРМ") and isinstance(e_v, (int, float)):
            if abs(float(e_v) * 100.0 - req.drm_pct) > 0.05 or float(e_v) * 100.0 > max_drm + 0.05:
                indicator_mismatches += 1
        elif s_b.startswith("Печалба") and isinstance(e_v, (int, float)):
            if abs(float(e_v) * 100.0 - req.profit_pct) > 0.05 or float(e_v) * 100.0 > max_prof + 0.05:
                indicator_mismatches += 1

        if isinstance(e_v, (int, float)):
            cell_vals[f"E{r}"] = float(e_v)
        if isinstance(g_v, str) and g_v.startswith("="):
            m_prod = re.match(r"^=ROUND\(D(\d+)\*E(\d+)\*F(\d+),2\)$", g_v)
            m_sum = re.match(r"^=ROUND\(SUM\(G(\d+):G(\d+)\),2\)$", g_v)
            m_mul = re.match(r"^=ROUND\(G(\d+)\*E(\d+),2\)$", g_v)
            m_add = re.match(r"^=ROUND\((G\d+(?:\+G\d+)*),2\)$", g_v)
            if m_prod:
                val = _r2(float(d_v) * float(e_v) * float(f_v))
            elif m_sum:
                r1, r2 = int(m_sum.group(1)), int(m_sum.group(2))
                val = _r2(sum(cell_vals[f"G{rr}"] for rr in range(r1, r2 + 1)))
            elif m_mul:
                rg, re_i = int(m_mul.group(1)), int(m_mul.group(2))
                val = _r2(cell_vals[f"G{rg}"] * cell_vals[f"E{re_i}"])
            elif m_add:
                parts = m_add.group(1).split("+")
                val = _r2(sum(cell_vals[p] for p in parts))
            else:
                val = 0.0
            cell_vals[f"G{r}"] = val
            if s_b.startswith("Ед. цена"):
                an_final_rates.append(val)
                if (len(blk_rows["Труд"]) == 1 and len(blk_rows["Материали"]) == 1
                        and not blk_rows["Механизация"] and blk_rows["Материали"][0] in ("к-т", "к-кт", "компл.")):
                    plug_analyses += 1

    cent_mismatches = [
        (gno, desc, k_rate, an_final_rates[idx])
        for idx, (gno, desc, _, k_rate) in enumerate(kss_rates)
        if idx < len(an_final_rates) and _r2(k_rate) != _r2(an_final_rates[idx])
    ]

    smr_total = _r2(sum(_r2(q * r) for _, _, q, r in kss_rates))
    contingency = _r2(smr_total * (req.contingency_pct / 100.0))
    total_no_vat = _r2(smr_total + contingency)
    cap_val = req.budget_cap_no_vat if req.budget_cap_no_vat is not None else (tender_intel or {}).get("budget_cap_no_vat_eur")
    within_budget = True if cap_val is None else (total_no_vat <= float(cap_val))

    # Layout detection: v2 sheets carry "Сметни норми" in header col C (15 fixed
    # cols); legacy files keep the original 12 fixed cols — validate both.
    lg_fixed = 15 if "Сметни" in str(ws_lg.cell(8, 3).value or "") else 12
    sched_day_cols = ws_lg.max_column - lg_fixed
    _c_unit = 4 if lg_fixed == 15 else 3
    _c_dur = 9 if lg_fixed == 15 else 5
    _c_wrk = 10 if lg_fixed == 15 else 9
    _c_lh = 7 if lg_fixed == 15 else 10   # ч.дни (v2) / Часове ч.ч. (legacy)
    itr_rows = []
    scheduled_kcc_tasks = 0
    has_akt2 = False
    has_akt15 = False
    has_weather_row = False
    shift_8h_violations = 0
    lg_daily_workers: list[int] = []
    lg_mach_by_code: dict[str, list[int]] = {}
    clamped_tasks = 0
    task_chd_total = 0.0

    def _day_no(v: Any) -> int | None:
        txt = str(v or "").strip()
        if not txt.startswith("Ден"):
            return None
        try:
            return int(txt.split()[-1])
        except ValueError:
            return None

    for row_vals in ws_lg.iter_rows(values_only=True):
        if not row_vals or len(row_vals) < lg_fixed:
            continue
        code_s = str(row_vals[1] or "").strip()
        name_s = str(row_vals[3] or row_vals[2] or "").strip()
        if code_s.startswith("ИТР-"):
            itr_rows.append(name_s)
        elif code_s == "АКТ 2/2а":
            has_akt2 = True
        elif code_s == "АКТ 15":
            has_akt15 = True
        elif code_s.startswith("РЕЗЕРВ"):
            has_weather_row = True
        elif code_s.startswith(("Поз.", "I.", "II.", "III.", "IV.", "V.")) and row_vals[_c_unit]:
            # Consolidated v2 rows carry every covered KCC ordinal: "Поз. 1.2,1.3,1.4"
            if lg_fixed == 15 and code_s.startswith("Поз.") and " " in code_s:
                scheduled_kcc_tasks += len([o for o in code_s.split(" ", 1)[1].split(",") if o.strip()])
            else:
                scheduled_kcc_tasks += 1
            dur_v = float(row_vals[_c_dur] or 0)
            wrk_v = float(row_vals[_c_wrk] or 0)
            if lg_fixed == 15 and code_s.startswith("Поз."):
                task_chd_total += float(row_vals[_c_lh] or 0)
                d_s, d_e = _day_no(row_vals[12]), _day_no(row_vals[13])
                # Working days can never exceed the calendar span - a task whose span is
                # shorter than its own duration was piled onto a day, not scheduled.
                if d_s and d_e and dur_v > (d_e - d_s + 1):
                    clamped_tasks += 1
            lh_v = float(row_vals[_c_lh] or 0) * (8.0 if lg_fixed == 15 else 1.0)
            tol = (wrk_v * 8.0 + 0.5) if lg_fixed == 15 else 0.5
            if dur_v > 0 and wrk_v > 0 and abs(lh_v - (dur_v * wrk_v * 8.0)) > tol:
                shift_8h_violations += 1
        elif code_s == "РАБ-ОБЩО":
            lg_daily_workers = [int(x or 0) for x in row_vals[lg_fixed : lg_fixed + sched_day_cols]]
        elif code_s.startswith("МЕХ-") and code_s != "МЕХ-ОБЩО":
            lg_mach_by_code[code_s] = [int(x or 0) for x in row_vals[lg_fixed : lg_fixed + sched_day_cols]]

    wf_days = 0
    wf_sync_mismatches = 0
    wf_exec_man_days = 0.0
    for row_vals in ws_wf.iter_rows(values_only=True):
        if not row_vals:
            continue
        m_d = re.match(r"^Ден\s+(\d+)$", str(row_vals[0] or ""))
        if m_d:
            wf_days += 1
            d_i = int(m_d.group(1)) - 1
            w_sum = int(row_vals[2] or 0) + int(row_vals[3] or 0) + int(row_vals[4] or 0) + int(row_vals[5] or 0)
            wf_exec_man_days += float(row_vals[5] or 0)
            if int(row_vals[2] or 0) != 1 or int(row_vals[3] or 0) != 1 or int(row_vals[4] or 0) != 1:
                shift_8h_violations += 1
            if d_i < len(lg_daily_workers) and w_sum != lg_daily_workers[d_i]:
                wf_sync_mismatches += 1

    mh_days = 0
    mh_sync_mismatches = 0
    mh_types_cols = max(0, ws_mh.max_column - 3)
    for row_vals in ws_mh.iter_rows(values_only=True):
        if not row_vals:
            continue
        m_d = re.match(r"^Ден\s+(\d+)$", str(row_vals[0] or ""))
        if m_d:
            mh_days += 1
            d_i = int(m_d.group(1)) - 1
            for m_idx in range(min(18, mh_types_cols)):
                m_code = f"МЕХ-{m_idx+1:02d}"
                if m_code in lg_mach_by_code and d_i < len(lg_mach_by_code[m_code]):
                    if int(row_vals[2 + m_idx] or 0) != lg_mach_by_code[m_code][d_i]:
                        mh_sync_mismatches += 1

    term_info = req._term_info or {}
    term_total = int(req.duration_days or sched_day_cols)
    term_offered = term_info.get("offered_days") if term_info else req.duration_days
    term_fits = term_offered is None or sched_day_cols <= int(term_offered)
    _src = term_info.get("source") or ("operator" if req.duration_days else "computed")
    term_src_txt = {
        "documents": f"{term_offered} дни по документацията",
        "operator": f"{term_offered} дни, предложен от участника",
    }.get(_src, f"{sched_day_cols} дни, изведен от количествата и нормите")
    doc_max_txt = f"макс. {max_cal_days} дни" if max_cal_days else "не ограничава срока"
    acts_txt = "да" if has_akt2 and has_akt15 else "не"
    weather_required = bool(sched_c.get("bad_weather_reserve_required")) or float(req.bad_weather_pct or 0) > 0
    weather_txt = "да" if has_weather_row else ("ЛИПСВА (изисква се)" if weather_required else "не се изисква")
    labour_ok = task_chd_total <= 0 or wf_exec_man_days >= 0.99 * task_chd_total
    exp_cnt = expected_positions_count if expected_positions_count is not None else len(kss_rates)
    cap_str = f"{float(cap_val):,.2f} € (резерв {float(cap_val) - total_no_vat:,.2f} €)" if cap_val else "не е зададен таван"

    compliance_checks = [
        {
            "check": "1. КСС Пълнота и Формули (Указания т. 4.6.6: всички позиции + =ROUND(D*E,2))",
            "passed": len(kss_rates) == exp_cnt and zero_rates == 0 and missing_formulas == 0,
            "detail": f"{len(kss_rates)}/{exp_cnt} позиции, {zero_rates} нулеви, {missing_formulas} без формула",
        },
        {
            "check": "2. Покритие с Анализи и Посочени Разходни Норми (ТНС/УСН/Фирмена норма)",
            "passed": len(an_final_rates) == len(kss_rates) and norm_citations_count >= len(kss_rates) and unpriced_resources == 0,
            "detail": f"{len(an_final_rates)}/{len(kss_rates)} анализи, {norm_citations_count} норми, {unpriced_resources} неоценени ресурси"
            + (f" | ВНИМАНИЕ: {plug_analyses} анализа са фирмени без разбивка (1 ред труд + 1 обобщен материал к-т)" if plug_analyses else ""),
        },
        {
            "check": "3. Ценообразуващи Показатели във Всеки Анализ (Договор Чл. 4 / Образец 2)",
            "passed": indicator_mismatches == 0,
            "detail": f"Ставка {req.labor_rate:.2f} €/чч | ДРТ {req.drt_pct:.0f}% | ДРМ {req.drm_pct:.0f}% | ТСР {req.dsr_pct:.0f}% | Печалба {req.profit_pct:.0f}% ({indicator_mismatches} откл.)",
        },
        {
            "check": "4. Точно Равенство Анализ == КСС до 0.00 € (Excel ROUND_HALF_UP)",
            "passed": len(cent_mismatches) == 0 and len(an_final_rates) == len(kss_rates),
            "detail": f"{len(an_final_rates)}/{len(kss_rates)} проверени, {len(cent_mismatches)} разминавания (Δ = 0.00 €)",
        },
        {
            "check": "5. Прогнозна Стойност по ЕОП без ДДС и Чл. 72 ЗОП",
            "passed": within_budget,
            "detail": f"Оферта {total_no_vat:,.2f} € <= {cap_str}",
        },
        {
            "check": "6. Линеен График: Срок (източник), Акт 2/2а -> Акт 15, Изпълнимост и 100% Позиции по КСС",
            "passed": (
                sched_day_cols == term_total
                and (max_cal_days is None or sched_day_cols <= max_cal_days)
                and term_fits
                and clamped_tasks == 0
                and has_akt2 and has_akt15
                and (has_weather_row or not weather_required)
                and scheduled_kcc_tasks == len(kss_rates)
            ),
            "detail": (
                f"Ден 1 ÷ Ден {sched_day_cols} | срок: {term_src_txt}"
                f" | документация: {doc_max_txt}"
                f" | {scheduled_kcc_tasks}/{len(kss_rates)} СМР дейности | Акт 2/2а и 15: {acts_txt}"
                f" | резерв лошо време: {weather_txt}"
                f" | наслагани дейности: {clamped_tasks}"
                + ("" if term_fits else f" | НЕИЗПЪЛНИМО в {term_offered} дни: работите изискват {sched_day_cols} дни")
                + ("" if max_cal_days is None or sched_day_cols <= max_cal_days else f" | НАД максималния срок {max_cal_days} дни")
            ),
        },
        {
            "check": "7. Постоянен ИТР Състав (ТР, ЕКК, ДЛБЗ) и Дневна Смяна 8 ч. (ТС Чл. 3.3.4 — без нощен труд)",
            "passed": (not req.include_itr_staff or len(itr_rows) == 3) and shift_8h_violations == 0,
            "detail": f"{len(itr_rows)} ИТР лица (Д1–Д{sched_day_cols}), {shift_8h_violations} нарушения на 8-часова дневна смяна",
        },
        {
            "check": "8. Пълен Ден-по-Ден Синхрон: Линеен График <-> Работна Ръка <-> 18 Вида Механизация",
            "passed": (
                wf_days == term_total and mh_days == term_total and mh_types_cols >= 18
                and wf_sync_mismatches == 0 and mh_sync_mismatches == 0 and labour_ok
            ),
            "detail": (
                f"Раб. ръка: {wf_days} дни ({wf_sync_mismatches} разм.) | Механизация: {mh_days} дни, {mh_types_cols} машини ({mh_sync_mismatches} разм.)"
                f" | изпълнители {wf_exec_man_days:,.0f} ч.дни спрямо {task_chd_total:,.0f} ч.дни труд в дейностите"
                + ("" if labour_ok else " - РАБОТНАТА РЪКА НЕ ПОКРИВА ТРУДА")
            ),
        },
        {
            "check": "9. Хигиена на Файловете и Форматиране (7 колони A..G, 0 чужди референции / Excel грешки)",
            "passed": ws_an.max_column == 7 and bad_refs == 0,
            "detail": f"Анализи: {ws_an.max_column} колони (A..G), {bad_refs} паразитни референции или #REF! грешки",
        },
    ]

    passed = all(c["passed"] for c in compliance_checks) and files_exist
    return {
        "passed": passed,
        "files_exist": files_exist,
        "positions_count": len(kss_rates),
        "analyses_count": len(an_final_rates),
        "zero_rates": zero_rates,
        "missing_formulas": missing_formulas,
        "cent_mismatches": len(cent_mismatches),
        "bad_references": bad_refs,
        "analyses_max_column": ws_an.max_column,
        "smr_total_eur": smr_total,
        "contingency_eur": contingency,
        "total_no_vat_eur": total_no_vat,
        "budget_cap_no_vat_eur": cap_val,
        "within_budget_cap": within_budget,
        "schedule_duration_days": sched_day_cols,
        "schedule_term": {
            "source": _src,
            "offered_days": term_offered,
            "needed_days": sched_day_cols,
            "fits": term_fits,
            "documents_max_days": max_cal_days,
            "clamped_tasks": clamped_tasks,
        },
        "labour_reconciliation": {
            "workforce_exec_man_days": round(wf_exec_man_days, 1),
            "schedule_task_man_days": round(task_chd_total, 1),
            "covered": labour_ok,
        },
        "plug_analyses": plug_analyses,
        "itr_roles_count": len(itr_rows),
        "output_dir": str(out_dir),
        "compliance_checks": compliance_checks,
    }


_NON_SEK_MODERN_RE = re.compile(
    r"\b(?:nvr\w*|видеорекордер\w*|видеонаблюден\w*|poe\b|суич\w*|рутер\w*|wi-?fi|точка\s+за\s+достъп|"
    r"медия\s+конвертор|sbr\b|epdm\b|разливна\s+каучукова|каучукова\s+настилка|фитнес\s+съоръжен\w*|"
    r"детско\s+съоръжен\w*|детска\s+люлка|пружинна\s+клатушка|детска\s+къщичка|бамбук\w*|"
    r"сертифициране\s+съгласно\s+наредба|информационна\s+табела|топкообираща)\b",
    re.I,
)


def is_modern_non_sek_item(description: str | None) -> bool:
    """True when the item is modern equipment/system that never existed in the 1980s УСН/ТНС/СЕК books."""
    return bool(description and _NON_SEK_MODERN_RE.search(description))


async def apply_inhouse_company_analysis_to_position(
    session: AsyncSession,
    pos_id: str,
    ordinal: str,
    description: str,
    unit: str,
    unit_rate: float,
    section_context: str | None = None,
    *,
    labor_rate: float = 7.50,
    drt_pct: float = 100.0,
    drm_pct: float = 30.0,
    dsr_pct: float = 8.0,
    profit_pct: float = 10.0,
) -> dict[str, Any]:
    """Synthesize and persist an In-House Company Analysis ('Фирмен анализ') onto a BOQ position
    when and only when the work is not covered by the canonical СЕК/УСН norm library.
    """
    import json as _json

    tpl = await inhouse_recipe_rows(session, description, section_context, unit)
    norm_title, l_rows, m_rows, mat_rows = tpl["title"], tpl["labor"], tpl["machinery"], tpl["materials"]
    conformed = conform_2dec_recipe_with_params(
        l_rows,
        m_rows,
        mat_rows,
        unit_rate,
        labor_rate=labor_rate,
        drt_pct=drt_pct,
        drm_pct=drm_pct,
        dsr_pct=dsr_pct,
        profit_pct=profit_pct,
    )
    fa_code = f"ФА-{ordinal or '1'}"
    resources: list[dict[str, Any]] = []
    idx = 0
    for r_item in conformed["l_out"]:
        idx += 1
        resources.append({
            "kod": f"ТР-{idx:02d}",
            "name": r_item[0],
            "unit": r_item[1],
            "qty": str(r_item[2]),
            "koef": "1",
            "qty_norm": str(r_item[2]),
            "kind": "labor",
            "type": "labor",
            "rate": str(r_item[4]),
            "unit_rate": float(r_item[4]),
            "line_total": str(r_item[5]),
            "total": float(r_item[5]),
            "source": "company_analysis",
        })
    for r_item in conformed["mat_out"]:
        idx += 1
        resources.append({
            "kod": f"МАТ-{idx:02d}",
            "name": r_item[0],
            "unit": r_item[1],
            "qty": str(r_item[2]),
            "koef": "1",
            "qty_norm": str(r_item[2]),
            "kind": "material",
            "type": "material",
            "rate": str(r_item[4]),
            "unit_rate": float(r_item[4]),
            "line_total": str(r_item[5]),
            "total": float(r_item[5]),
            "source": "company_analysis",
        })
    for r_item in conformed["m_out"]:
        idx += 1
        resources.append({
            "kod": f"МЕХ-{idx:02d}",
            "name": r_item[0],
            "unit": r_item[1],
            "qty": str(r_item[2]),
            "koef": "1",
            "qty_norm": str(r_item[2]),
            "kind": "machinery",
            "type": "machinery",
            "rate": str(r_item[4]),
            "unit_rate": float(r_item[4]),
            "line_total": str(r_item[5]),
            "total": float(r_item[5]),
            "source": "company_analysis",
        })

    cur_md_row = (
        await session.execute(
            text("SELECT metadata FROM oe_boq_position WHERE id = :id"),
            {"id": str(pos_id)},
        )
    ).scalar()
    md = dict(cur_md_row or {})
    md["norm_jifwr"] = fa_code
    md["resources"] = resources
    md["norm_analysis"] = {
        "jifwr": fa_code,
        "origin": "company_analysis",
        "norm_name": norm_title,
        "unit": unit,
        "scaled_to_kcc": True,
        "charges": {
            "labor_extra_pct": str(int(drt_pct)),
            "machinery_extra_pct": str(int(drm_pct)),
            "materials_extra_pct": str(int(dsr_pct)),
            "profit_pct": str(int(profit_pct)),
        },
        "totals": {
            "labor": str(conformed["l_sum"]),
            "material": str(conformed["mat_sum"]),
            "machinery": str(conformed["m_sum"]),
            "direct": str(conformed["direct"]),
        },
        "derived_unit_rate": str(conformed["final_rate"]),
        # which machines the work needs, and any the observed basis could not price
        "machinery_demand": tpl["machinery_demand"],
        "machinery_unobserved": tpl["machinery_unobserved"],
    }
    md["sec_price_breakdown"] = {
        "labor_total": conformed["l_sum"],
        "materials_total": conformed["mat_sum"],
        "machinery_total": conformed["m_sum"],
        "direct_cost": conformed["direct"],
        "tsr_pct": dsr_pct / 100.0,
        "tsr_amount": conformed["mat_ovh"],
        "drt_pct": drt_pct / 100.0,
        "drt_amount": conformed["l_ovh"],
        "drm_pct": drm_pct / 100.0,
        "drm_amount": conformed["m_ovh"],
        "cdop": conformed["cdop"],
        "self_cost": conformed["self_cost"],
        "profit_pct": profit_pct / 100.0,
        "profit_amount": conformed["profit"],
        "unit_price": conformed["final_rate"],
    }
    await session.execute(
        text("UPDATE oe_boq_position SET metadata = CAST(:md AS jsonb) WHERE id = :id"),
        {"md": _json.dumps(md, ensure_ascii=False), "id": str(pos_id)},
    )
    await session.commit()
    return {
        "applied": True,
        "jifwr": fa_code,
        "norm_name": norm_title,
        "origin": "company_analysis",
        "resources_written": len(resources),
        "derived_unit_rate": str(conformed["final_rate"]),
        "scaled_to_kcc": True,
    }


async def generate_boq_tender_package(
    session: AsyncSession,
    boq_id: str,
    req: TenderPackageRequest,
) -> dict[str, Any]:
    """Generate the 5-file ZOP municipal tender package for ANY BOQ in the DB and validate it."""
    tender_intel: dict[str, Any] | None = None
    if req.tender_id:
        tender_intel = inspect_eop_tender(req.tender_id, search_roots=req.search_roots)
        ceilings = tender_intel.get("pricing_ceilings") or {}
        sched_c = tender_intel.get("schedule_constraints") or {}
        if not req.project_title:
            req.project_title = tender_intel.get("project_title")
        req.drt_pct = min(req.drt_pct, float(ceilings.get("max_drt_pct") or req.drt_pct))
        req.drm_pct = min(req.drm_pct, float(ceilings.get("max_drm_pct") or req.drm_pct))
        req.dsr_pct = min(req.dsr_pct, float(ceilings.get("max_dsr_pct") or req.dsr_pct))
        req.profit_pct = min(req.profit_pct, float(ceilings.get("max_profit_pct") or req.profit_pct))
        if tender_intel.get("contingency_pct") is not None:
            req.contingency_pct = float(tender_intel["contingency_pct"])
        if tender_intel.get("budget_cap_no_vat_eur") is not None:
            req.budget_cap_no_vat = float(tender_intel["budget_cap_no_vat_eur"])
        # Term source (legal review 2026-11-17): the operator's term, else the documents' term,
        # else computed from the work by the schedule writer. An operator term above the
        # documents' maximum is kept and reported by the audit, never silently rewritten.
        doc_days = sched_c.get("recommended_calendar_days") or sched_c.get("max_calendar_days")
        if req.duration_days is not None:
            req._term_source = "operator"
        elif doc_days:
            req.duration_days = int(doc_days)
            req._term_source = "documents"
        if req.bad_weather_pct is None and sched_c.get("bad_weather_reserve_pct") is not None:
            req.bad_weather_pct = float(sched_c["bad_weather_reserve_pct"])
    if req._term_source is None:
        req._term_source = "operator" if req.duration_days is not None else "computed"

    boq_row = (
        await session.execute(
            text("SELECT id, name FROM oe_boq_boq WHERE id = :b"),
            {"b": str(boq_id)},
        )
    ).mappings().first()
    boq_name = (boq_row["name"] if boq_row else "Обект") or "Обект"
    proj_title = req.project_title or boq_name

    # Count leaf positions of the open BOQ in the DB
    leaf_count = int(
        (
            await session.execute(
                text(
                    "SELECT count(*) FROM oe_boq_position p "
                    "WHERE p.boq_id = :b "
                    "AND COALESCE(lower(p.unit), '') NOT IN ('раздел', 'част', 'етап', 'подобект', 'група', 'section', 'header', '') "
                    "AND NOT EXISTS (SELECT 1 FROM oe_boq_position c WHERE c.parent_id = p.id)"
                ),
                {"b": str(boq_id)},
            )
        ).scalar()
        or 0
    )

    tid_tag = re.sub(r"[^0-9A-Za-z_-]", "", str(req.tender_id or "BOQ"))
    raw_out = (req.output_dir or "").strip()
    is_gabrovo_115 = leaf_count == 115 and ("610421" in tid_tag or "gab" in boq_name.lower())
    # Exports-root containment gate: a caller-supplied output_dir only holds when
    # it resolves to a strict subdirectory INSIDE <checkout>/erp-data/exports,
    # matching download and open-export-folder endpoints.
    exports_root = (_checkout_root() / "erp-data" / "exports").resolve()
    out_dir = exports_confined_dir(raw_out) or (exports_root / f"{tid_tag}_{str(boq_id)[:8]}")
    out_dir.mkdir(parents=True, exist_ok=True)

    gab_kss = out_dir / "КСС.xlsx"
    if req.force_rebuild_from_db or not is_gabrovo_115 or not gab_kss.exists():
        audit = await _build_5_files_from_db_boq(
            session, str(boq_id), proj_title, out_dir, req, tender_intel=tender_intel, expected_positions_count=leaf_count
        )
    else:
        audit = validate_zop_package_files(
            out_dir, req, tender_intel=tender_intel, expected_positions_count=leaf_count
        )

    audit["boq_id"] = str(boq_id)
    audit["project_title"] = proj_title
    if tender_intel is not None:
        audit["tender_intelligence"] = {
            "tender_id": tender_intel["tender_id"],
            "budget_cap_no_vat_eur": tender_intel["budget_cap_no_vat_eur"],
            "pricing_ceilings": tender_intel["pricing_ceilings"],
            "schedule_constraints": tender_intel["schedule_constraints"],
            "documents_count": tender_intel["documents_count"],
        }
    audit["files"] = [
        str(out_dir / "КСС.xlsx"),
        str(out_dir / "анализни_цени.xlsx"),
        str(out_dir / "Линеен календарен график.xlsx"),
        str(out_dir / "Диаграма на работната ръка.xlsx"),
        str(out_dir / "диаграма на механизацията.xlsx"),
    ]
    return audit


async def _build_5_files_from_db_boq(
    session: AsyncSession,
    boq_id: str,
    proj_title: str,
    out_dir: Path,
    req: TenderPackageRequest,
    *,
    tender_intel: dict[str, Any] | None = None,
    expected_positions_count: int | None = None,
) -> dict[str, Any]:
    """Build all 5 ZOP tender files directly from any DB BOQ's positions."""
    from app.modules.norm_expansion import gaudi_analysis

    rows = (
        await session.execute(
            text(
                "SELECT id, parent_id, ordinal, description, unit, quantity, unit_rate, metadata "
                "FROM oe_boq_position WHERE boq_id = :b ORDER BY sort_order"
            ),
            {"b": str(boq_id)},
        )
    ).mappings().all()

    by_id = {str(r["id"]): r for r in rows}
    child_ids = {str(r["parent_id"]) for r in rows if r["parent_id"]}
    sec_units = {"раздел", "част", "етап", "подобект", "група", "section", "header", ""}

    positions: list[dict[str, Any]] = []
    sec_map: dict[str, int] = {}
    for r in rows:
        rid = str(r["id"])
        u_raw = (r["unit"] or "").strip()
        desc = (r["description"] or "").strip()
        if not desc or rid in child_ids or u_raw.lower() in sec_units:
            continue
        if "транспортни и нощувки" in desc.lower():
            continue
        sec_title = "I. Основни СМР"
        p_id = r["parent_id"]
        if p_id and str(p_id) in by_id:
            sec_title = (by_id[str(p_id)]["description"] or sec_title).strip()
        if sec_title not in sec_map:
            sec_map[sec_title] = len(sec_map) + 1
        sec_idx = sec_map[sec_title]
        md = dict(r["metadata"] or {})
        qty_f = max(0.01, float(r["quantity"] or 1.0))
        raw_rate = r["unit_rate"] if r["unit_rate"] not in (None, "", "0", 0) else md.get("suggested_unit_rate")
        rate_f = max(0.50, round(float(raw_rate or 10.0), 2))

        # Resolve СЕК/УСН norm vs. Фирмен анализ (fast path for large BOQs: reuse stored norm_jifwr/norm_analysis when present)
        norm_code = str(md.get("norm_jifwr") or "").strip()
        na_stored = md.get("norm_analysis") or {}
        tpl = await inhouse_recipe_rows(session, desc, sec_title, u_raw)
        norm_title, l_t, m_t, mat_t = tpl["title"], tpl["labor"], tpl["machinery"], tpl["materials"]
        mach_sched = tpl["schedule_machinery"]
        if norm_code and norm_code != "Анализ" and na_stored.get("norm_name"):
            norm_title = str(na_stored.get("norm_name"))
        elif len(rows) <= 250 and not is_modern_non_sek_item(desc):
            cands = await gaudi_analysis.norm_candidates(session, desc, u_raw, context=sec_title, limit=3)
            # the same refusals as Авто-нормирай: never a norm of another size, material, work or object
            best_c = next(
                (
                    c for c in cands
                    if c.get("unit_compatible")
                    and not c.get("spec_conflicts")
                    and not c.get("material_conflicts")
                    and not c.get("work_conflicts")
                    and float(c.get("score") or 0) >= req.sek_min_score
                ),
                None,
            )
            if best_c is not None:
                norm_code = f"УСН/ТНС {best_c['jifwr']}"
                norm_title = str(best_c["name"])
        if not norm_code or norm_code == "Анализ":
            norm_code = f"ФА-{len(positions)+1:03d}"

        recipe = conform_2dec_recipe_with_params(
            l_t, m_t, mat_t, rate_f,
            labor_rate=req.labor_rate,
            drt_pct=req.drt_pct,
            drm_pct=req.drm_pct,
            dsr_pct=req.dsr_pct,
            profit_pct=req.profit_pct,
        )
        final_r = recipe["final_rate"]
        positions.append({
            "id": rid,
            "parent_id": None,
            "global_no": len(positions) + 1,
            "section_idx": sec_idx,
            "section": sec_title,
            "ordinal": str(r["ordinal"] or len(positions) + 1),
            "raw_no": len(positions) + 1,
            "description": desc,
            "unit": u_raw,
            "quantity": qty_f,
            "unit_rate": final_r,
            "total": round(qty_f * final_r, 2),
            "norm_code": norm_code,
            "norm_title": norm_title,
            "l_template": l_t,
            "m_template": m_t,
            "mat_template": mat_t,
            "mach_sched": mach_sched,
            "recipe": recipe,
        })

    # Optional Top-N top-up distribution
    if req.top_up_amount > 0 and positions:
        top_n = sorted(positions, key=lambda p: p["total"], reverse=True)[: req.top_up_count]
        base_top_sum = sum(p["total"] for p in top_n) or 1.0
        added = 0.0
        for idx_t, p in enumerate(top_n):
            old_r = p["unit_rate"]
            old_t = p["total"]
            qf = p["quantity"]
            share = (req.top_up_amount * (old_t / base_top_sum)) if idx_t < len(top_n) - 1 else (req.top_up_amount - added)
            new_r = round(old_r + (share / qf), 2)
            new_rec = conform_2dec_recipe_with_params(
                p["l_template"], p["m_template"], p["mat_template"], new_r,
                labor_rate=req.labor_rate, drt_pct=req.drt_pct, drm_pct=req.drm_pct,
                dsr_pct=req.dsr_pct, profit_pct=req.profit_pct,
            )
            fr = new_rec["final_rate"]
            nt = round(qf * fr, 2)
            added = round(added + (nt - old_t), 2)
            p["unit_rate"] = fr
            p["total"] = nt
            p["recipe"] = new_rec

    # Build all 5 workbooks inside asyncio.to_thread using fast ws.append and return single-pass ZOP audit
    import asyncio as _asyncio

    return await _asyncio.to_thread(
        _write_5_workbooks_and_audit_sync,
        positions,
        proj_title,
        out_dir,
        req,
        tender_intel=tender_intel,
        expected_positions_count=expected_positions_count,
    )


def _write_5_workbooks_and_audit_sync(
    positions: list[dict[str, Any]],
    proj_title: str,
    out_dir: Path,
    req: TenderPackageRequest,
    *,
    tender_intel: dict[str, Any] | None = None,
    expected_positions_count: int | None = None,
) -> dict[str, Any]:
    """Write all 5 ZOP Excel files using fast row-append and compute the 10-point ZOP Audit in a single pass."""
    # Wipe previous .xlsx files in out_dir on re-generation before writing fresh files
    for old_f in out_dir.glob("*.xlsx"):
        try:
            old_f.unlink()
        except Exception:
            pass

    fill_title = PatternFill("solid", fgColor="0F172A")
    fill_hdr = PatternFill("solid", fgColor="1E293B")
    fill_hist = PatternFill("solid", fgColor="DBEAFE")
    fill_mhist = PatternFill("solid", fgColor="FEF3C7")
    fill_active_m = PatternFill("solid", fgColor="DCFCE7")
    font_title = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
    font_hdr = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    reg_font = Font(name="Calibri", size=10)
    bold = Font(name="Calibri", size=10, bold=True)
    thin_side = Side(style="thin", color="CBD5E1")
    bdr_cell = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    center = Alignment(horizontal="center", vertical="center")
    right = Alignment(horizontal="right", vertical="center")
    left_wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)

    # 1. Write КСС.xlsx
    wb_kss = openpyxl.Workbook()
    ws_kss = wb_kss.active
    ws_kss.title = "КСС"
    ws_kss.append(["", "", "", "", "Образец 2.1", ""])
    ws_kss.append([])
    ws_kss.append(["КОЛИЧЕСТВЕНО - СТОЙНОСТНА СМЕТКА"])
    ws_kss.append([])
    ws_kss.append([proj_title])
    ws_kss.append([])
    ws_kss.append(["№", "Описание на СМР", "Ед. мярка", "Количество", "Ед. цена (евро)", "Общо (евро)"])

    ws_kss.merge_cells("A3:F3")
    ws_kss.cell(3, 1).fill = fill_title
    ws_kss.cell(3, 1).font = font_title
    ws_kss.cell(3, 1).alignment = center
    ws_kss.row_dimensions[3].height = 24
    ws_kss.merge_cells("A5:F5")
    ws_kss.cell(5, 1).font = bold
    ws_kss.row_dimensions[7].height = 24
    for col_i in range(1, 7):
        ch = ws_kss.cell(7, col_i)
        ch.fill = fill_hdr
        ch.font = font_hdr
        ch.alignment = center
        ch.border = bdr_cell

    r_cur = 8
    first_data_r = r_cur
    smr_sum = 0.0
    zero_rates = 0
    for p in positions:
        if p["unit_rate"] <= 0:
            zero_rates += 1
        smr_sum = round(smr_sum + p["total"], 2)
        ws_kss.append([
            p["global_no"],
            p["description"],
            p["unit"],
            p["quantity"],
            p["unit_rate"],
            f"=ROUND(D{r_cur}*E{r_cur},2)",
        ])
        r_cur += 1
    last_data_r = max(first_data_r, r_cur - 1)
    ws_kss.append(["ОБЩО СМР без ДДС:", "", "", "", "", f"=ROUND(SUM(F{first_data_r}:F{last_data_r}),2)"])
    ws_kss.append([f"НЕПРЕДВИДЕНИ РАЗХОДИ {req.contingency_pct:.0f}%:", "", "", "", "", f"=ROUND(F{r_cur}*{req.contingency_pct/100.0:.4f},2)"])
    ws_kss.append(["ОБЩО С НЕПРЕДВИДЕНИ РАЗХОДИ без ДДС:", "", "", "", "", f"=ROUND(F{r_cur}+F{r_cur+1},2)"])
    ws_kss.append(["ДДС 20%:", "", "", "", "", f"=ROUND(F{r_cur+2}*0.20,2)"])
    ws_kss.append(["ОБЩО с ДДС:", "", "", "", "", f"=ROUND(F{r_cur+2}+F{r_cur+3},2)"])
    for r_f in range(last_data_r + 1, ws_kss.max_row + 1):
        for col_i in range(1, 7):
            cf = ws_kss.cell(r_f, col_i)
            cf.font = bold
            cf.fill = fill_hist
            cf.border = bdr_cell
            if col_i == 6:
                cf.number_format = "#,##0.00"
    for col_i, w in {1: 8, 2: 58, 3: 12, 4: 14, 5: 16, 6: 18}.items():
        ws_kss.column_dimensions[get_column_letter(col_i)].width = w
    wb_kss.save(str(out_dir / "КСС.xlsx"))

    # 2. Write анализни_цени.xlsx (7 columns A..G, 100% live Excel formulas via fast ws_an.append)
    wb_an = openpyxl.Workbook()
    ws_an = wb_an.active
    ws_an.title = "Анализи"
    ws_an.append(["АНАЛИЗИ НА ЕДИНИЧНИТЕ ЦЕНИ"])
    ws_an.append([f"Обект: {proj_title}"])
    ws_an.append([])
    ws_an.merge_cells("A1:G1")
    ws_an.cell(1, 1).fill = fill_title
    ws_an.cell(1, 1).font = font_title
    ws_an.row_dimensions[1].height = 24
    ws_an.merge_cells("A2:G2")
    ws_an.cell(2, 1).font = bold
    for col_i, w in {1: 8, 2: 56, 3: 10, 4: 12, 5: 10, 6: 14, 7: 16}.items():
        ws_an.column_dimensions[get_column_letter(col_i)].width = w
    row = 4
    cent_mismatches = 0
    for p in positions:
        rec = p["recipe"]
        if abs(float(rec["final_rate"]) - float(p["unit_rate"])) > 0.001:
            cent_mismatches += 1
        ws_an.append([f"Анализ № {p['global_no']} (Поз. {p['ordinal']}) — {p['description']}"])
        ws_an.cell(row, 1).font = bold
        row += 1
        ws_an.append([f"Норма: {p['norm_code']} — {p['norm_title']}"])
        row += 1
        ws_an.append(["№", "Ресурс", "Мярка", "Кол-во", "Коеф.", "Ед. цена", "Сума"])
        row += 1
        lno = 0
        sub_rows = {}
        for cls_k, cls_lbl, r_list in (("labor", "Труд", rec["l_out"]), ("material", "Материали", rec["mat_out"]), ("machinery", "Механизация", rec["m_out"])):
            if not r_list:
                continue
            ws_an.append(["", cls_lbl])
            row += 1
            r0 = row
            for it in r_list:
                lno += 1
                ws_an.append([lno, it[0], it[1], float(it[2]), float(it[3]), float(it[4]), f"=ROUND(D{row}*E{row}*F{row},2)"])
                row += 1
            r1 = row - 1
            ws_an.append(["", f"{cls_lbl} — общо", "", "", "", "", f"=ROUND(SUM(G{r0}:G{r1}),2)"])
            sub_rows[cls_k] = row
            row += 1
        dir_r = row
        ws_an.append(["", "Директни разходи", "", "", "", "", f"=ROUND({'+'.join(f'G{sub_rows[k]}' for k in sub_rows)},2)"])
        row += 1
        ovh_r = []
        if "material" in sub_rows:
            ws_an.append(["", "ТСР / Доставно-складови разходи (материали)", "", "", req.dsr_pct / 100.0, "", f"=ROUND(G{sub_rows['material']}*E{row},2)"])
            ovh_r.append(row)
            row += 1
        if "labor" in sub_rows:
            ws_an.append(["", "ДРТ / Допълнителни разходи върху труда", "", "", req.drt_pct / 100.0, "", f"=ROUND(G{sub_rows['labor']}*E{row},2)"])
            ovh_r.append(row)
            row += 1
        if "machinery" in sub_rows:
            ws_an.append(["", "ДРМ / Допълнителни разходи върху механизацията", "", "", req.drm_pct / 100.0, "", f"=ROUND(G{sub_rows['machinery']}*E{row},2)"])
            ovh_r.append(row)
            row += 1
        cdop_r = row
        ws_an.append(["", "Общи допълнителни разходи (РЗО)", "", "", "", "", f"=ROUND({'+'.join(f'G{ro}' for ro in ovh_r)},2)"])
        row += 1
        self_r = row
        ws_an.append(["", "Себестойност", "", "", "", "", f"=ROUND(G{dir_r}+G{cdop_r},2)"])
        row += 1
        prof_r = row
        ws_an.append(["", "Печалба", "", "", req.profit_pct / 100.0, "", f"=ROUND(G{self_r}*E{row},2)"])
        row += 1
        ws_an.append(["", "Ед. цена (евро без ДДС)", "", "", "", "", f"=ROUND(G{self_r}+G{prof_r},2)"])
        ws_an.cell(row, 2).font = bold
        ws_an.cell(row, 7).font = bold
        row += 1
        ws_an.append([])
        row += 1
    wb_an.save(str(out_dir / "анализни_цени.xlsx"))

    # 3, 4, 5. Write Линеен календарен график.xlsx, Диаграма на работната ръка.xlsx, диаграма на механизацията.xlsx
    wb_lg = openpyxl.Workbook()
    daily_workers, mach_rows_data, day_dates, non_work_days = write_general_linear_schedule(wb_lg, positions, proj_title, req)
    del wb_lg["Sheet"]
    wb_lg.save(str(out_dir / "Линеен календарен график.xlsx"))

    total_days = req.duration_days

    # ── FILE 4: Диаграма на работната ръка.xlsx (Exact Gabrovo layout & styling) ──
    wb_wf = openpyxl.Workbook()
    ws_wf = wb_wf.active
    ws_wf.title = "Диаграма на работната ръка"
    ws_wf.merge_cells("A1:I1")
    c_wt = ws_wf.cell(1, 1, value=f"ДИАГРАМА НА РАБОТНАТА РЪКА (Ден 1 ÷ Ден {total_days}) — {proj_title}")
    c_wt.fill = fill_title
    c_wt.font = font_title
    ws_wf.row_dimensions[1].height = 26

    wf_headers = [
        "Ден №",
        "Етап / Месец",
        "Технически ръководител (бр.)",
        "Експерт по контрол на качеството (бр.)",
        "Длъжностно лице по безопасност и здраве (бр.)",
        "Изпълнителски състав / Работници СМР (бр.)",
        "ОБЩО РАБОТНА РЪКА НА ОБЕКТА (бр./ден)",
        "Човекочасове за деня (ч.ч.)",
        "Натрупани човекочасове (ч.ч.)",
    ]
    ws_wf.append(wf_headers)
    ws_wf.row_dimensions[2].height = 28
    for col_i in range(1, 10):
        c = ws_wf.cell(2, col_i)
        c.fill = fill_hdr
        c.font = font_hdr
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = bdr_cell

    for d_num in range(1, total_days + 1):
        w_tot = daily_workers[d_num - 1]
        w_smr = max(0, w_tot - 3)
        d_date = day_dates[d_num - 1]
        m_lbl = f"{BG_MONTHS[d_date.month - 1].capitalize()} {d_date.year}"
        r_idx = d_num + 2
        ws_wf.append([
            f"Ден {d_num}",
            m_lbl,
            1,
            1,
            1,
            w_smr,
            f"=SUM(C{r_idx}:F{r_idx})",
            f"=G{r_idx}*8",
            f"=H{r_idx}" if d_num == 1 else f"=I{r_idx-1}+H{r_idx}",
        ])
        is_nonwork = (d_num - 1) in non_work_days
        for col_i in range(1, 10):
            cw = ws_wf.cell(r_idx, col_i)
            cw.font = bold if col_i == 7 else reg_font
            cw.border = bdr_cell
            cw.alignment = center if col_i <= 7 else right
            if col_i == 7:
                cw.fill = fill_hist
            elif is_nonwork:
                cw.fill = PatternFill("solid", fgColor="E2E8F0")
    last_wf_r = total_days + 2
    ws_wf.append([
        "ОБЩО / ПИК:",
        f"{total_days} кал. дни",
        f"=MAX(C3:C{last_wf_r})",
        f"=MAX(D3:D{last_wf_r})",
        f"=MAX(E3:E{last_wf_r})",
        f"=MAX(F3:F{last_wf_r})",
        f"=MAX(G3:G{last_wf_r})",
        f"=SUM(H3:H{last_wf_r})",
        f"=I{last_wf_r}",
    ])
    rn_wf = ws_wf.max_row
    for col_i in range(1, 10):
        c = ws_wf.cell(rn_wf, col_i)
        c.font = bold
        c.fill = fill_hist
        c.border = bdr_cell
        c.alignment = center if col_i <= 7 else right
    for col_i, w in {1: 12, 2: 14, 3: 18, 4: 20, 5: 22, 6: 22, 7: 24, 8: 22, 9: 24}.items():
        ws_wf.column_dimensions[get_column_letter(col_i)].width = w

    chart_w = BarChart()
    chart_w.type = "col"
    chart_w.title = f"Диаграма на работната ръка по дни (Ден 1 ÷ Ден {total_days}, вкл. ТР, ЕКК и ДЛБЗ)"
    chart_w.y_axis.title = "Брой лица на обекта (бр./ден)"
    chart_w.x_axis.title = f"Ден от срока за изпълнение (1 ÷ {total_days})"
    data_w = Reference(ws_wf, min_col=7, max_col=7, min_row=2, max_row=last_wf_r)
    cats_w = Reference(ws_wf, min_col=1, min_row=3, max_row=last_wf_r)
    chart_w.add_data(data_w, titles_from_data=True)
    chart_w.set_categories(cats_w)
    chart_w.width = 28
    chart_w.height = 14
    ws_wf.add_chart(chart_w, "K2")
    wb_wf.save(str(out_dir / "Диаграма на работната ръка.xlsx"))

    # ── FILE 5: диаграма на механизацията.xlsx (Exact Gabrovo 18-Machine layout & styling) ──
    wb_mh = openpyxl.Workbook()
    ws_mh = wb_mh.active
    ws_mh.title = "Диаграма на механизацията"
    n_mtypes = len(mach_rows_data)
    tot_m_cols = 3 + n_mtypes
    last_m_col = get_column_letter(2 + n_mtypes)
    ws_mh.merge_cells(start_row=1, start_column=1, end_row=1, end_column=tot_m_cols)
    c_mt = ws_mh.cell(1, 1, value=f"ДИАГРАМА НА МЕХАНИЗАЦИЯТА ПО ВИД И БРОЙ (Ден 1 ÷ Ден {total_days}) — {proj_title}")
    c_mt.fill = fill_title
    c_mt.font = font_title
    ws_mh.row_dimensions[1].height = 26

    mh_headers = ["Ден №", "Месец"] + [f"{m_name} (бр.)" for _, m_name, _ in mach_rows_data] + ["ОБЩО МАШИНИ (бр./ден)"]
    ws_mh.append(mh_headers)
    ws_mh.row_dimensions[2].height = 36
    for col_i in range(1, tot_m_cols + 1):
        c = ws_mh.cell(2, col_i)
        c.fill = fill_hdr
        c.font = font_hdr
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = bdr_cell
        ws_mh.column_dimensions[get_column_letter(col_i)].width = 14 if col_i > 2 else 12

    for d_num in range(1, total_days + 1):
        d_date = day_dates[d_num - 1]
        m_lbl = f"{BG_MONTHS[d_date.month - 1].capitalize()} {d_date.year}"
        r_idx = d_num + 2
        m_vals = [m_arr[d_num - 1] for _, _, m_arr in mach_rows_data]
        ws_mh.append([f"Ден {d_num}", m_lbl] + m_vals + [f"=SUM(C{r_idx}:{last_m_col}{r_idx})"])
        is_nonwork = (d_num - 1) in non_work_days
        for col_i in range(1, tot_m_cols + 1):
            cm = ws_mh.cell(r_idx, col_i)
            cm.border = bdr_cell
            cm.alignment = center
            if col_i == tot_m_cols:
                cm.font = bold
                cm.fill = fill_mhist
            elif col_i >= 3 and m_vals[col_i - 3] > 0:
                cm.font = bold
                cm.fill = fill_active_m
            else:
                cm.font = reg_font
                if is_nonwork:
                    cm.fill = PatternFill("solid", fgColor="E2E8F0")

    last_mh_r = total_days + 2
    peak_row = ["ПИК (макс. бр./ден):", ""] + [f"=MAX({get_column_letter(3+i)}3:{get_column_letter(3+i)}{last_mh_r})" for i in range(n_mtypes)] + [f"=MAX({get_column_letter(tot_m_cols)}3:{get_column_letter(tot_m_cols)}{last_mh_r})"]
    sum_row = ["ОБЩО МАШИНОСМЕНИ:", f"{total_days} дни"] + [f"=SUM({get_column_letter(3+i)}3:{get_column_letter(3+i)}{last_mh_r})" for i in range(n_mtypes)] + [f"=SUM({get_column_letter(tot_m_cols)}3:{get_column_letter(tot_m_cols)}{last_mh_r})"]
    ws_mh.append(peak_row)
    ws_mh.append(sum_row)
    for r_f in (last_mh_r + 1, last_mh_r + 2):
        for col_i in range(1, tot_m_cols + 1):
            c = ws_mh.cell(r_f, col_i)
            c.font = bold
            c.fill = fill_mhist
            c.border = bdr_cell
            c.alignment = center

    if n_mtypes > 0:
        chart_m = BarChart()
        chart_m.type = "col"
        chart_m.grouping = "stacked"
        chart_m.overlap = 100
        chart_m.title = f"Диаграма на механизацията по вид и брой (Ден 1 ÷ Ден {total_days})"
        chart_m.y_axis.title = "Брой машини на обекта (бр./ден)"
        chart_m.x_axis.title = f"Ден от срока за изпълнение (1 ÷ {total_days})"
        data_m = Reference(ws_mh, min_col=3, max_col=2 + n_mtypes, min_row=2, max_row=last_mh_r)
        cats_m = Reference(ws_mh, min_col=1, min_row=3, max_row=last_mh_r)
        chart_m.add_data(data_m, titles_from_data=True)
        chart_m.set_categories(cats_m)
        chart_m.width = 30
        chart_m.height = 15
        ws_mh.add_chart(chart_m, f"B{last_mh_r + 4}")
    wb_mh.save(str(out_dir / "диаграма на механизацията.xlsx"))

    # Run full cell-by-cell ZOP Compliance Verification on the 5 freshly written files
    return validate_zop_package_files(
        out_dir, req, tender_intel=tender_intel, expected_positions_count=expected_positions_count or len(positions)
    )


ALL_18_MACH_TYPES: tuple[str, ...] = (
    "Пътна фреза",
    "Комбиниран багер",
    "Самосвал",
    "Автобетонпомпа",
    "Вибратор за бетон",
    "Автогудронатор",
    "Асфалтополагач",
    "Валяк самоходен",
    "Автокран",
    "Пейвър машина SMG",
    "Принудителен смесител",
    "Трактор с механична четка",
    "Автовишка",
    "Моторна трамбовка",
    "Сервизен автомобил",
    "Геодезическа апаратура",
    "Бордови автомобил с кран",
    "Машина за рязане и огъване на арматура",
)


BG_MONTHS = ["януари", "февруари", "март", "април", "май", "юни", "юли", "август", "септември", "октомври", "ноември", "декември"]
BG_WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]


def _term_text(info: dict[str, Any] | None, total_days: int) -> str:
    """Schedule header text: the term and where it comes from (offered vs needed)."""
    info = info or {}
    src = info.get("source")
    offered = info.get("offered_days")
    if src == "documents":
        head = f"{offered} календарни дни - срокът, посочен в документацията за обществената поръчка."
    elif src == "operator":
        head = f"{offered} календарни дни - срок, предложен от участника."
    else:
        head = (f"{total_days} календарни дни - срок, изведен от количествата по КСС, нормите на труд "
                "и предвидените екипи (документацията не определя срок).")
    if offered and total_days > offered:
        head += (f" ВНИМАНИЕ: при нормите и екипите в графика работите изискват {total_days} календарни дни - "
                 f"с {total_days - offered} дни над предложения срок.")
    return head


def write_general_linear_schedule(
    wb: openpyxl.Workbook,
    positions: list[dict[str, Any]],
    proj_title: str,
    req: TenderPackageRequest,
) -> tuple[list[int], list[tuple[str, str, list[int]]]]:
    """Build the procurement-grade Линеен календарен график for ANY BOQ.

    Norm-derived layout per the contracting-authority template (EOP 58647469):
    durations come from the same labor/machine quantities that priced each KCC
    line — ``норма ч.ч. × количество ÷ 8 = ч.дни``, crew picked so
    ``бр. дни = ч.дни ÷ работници`` — never index-proportional bars.
    Sequencing follows the 12-phase SMR technological order with FS chains
    inside a phase and SS+overlap between phases, laid on a real working
    calendar (assumed start = req.start_date or the 1st of next month;
    weekends + official BG holidays are non-working and shown shaded).
    """
    from datetime import date, datetime, timedelta

    from app.modules.schedule.linear_bg import (
        SMR_PHASES,
        derive_task_crew_and_machinery,
        group_boq_positions_for_linear_schedule,
        holidays_bg,
    )

    ws = wb.create_sheet("Линеен График")
    # Term: offered (operator / documents) or None = computed from the work. The weather
    # reserve exists only when the documents state it or the operator sets it (legal review
    # 2026-11-17: neither the 119 days nor a 5 % reserve is a statutory requirement).
    offered_days: int | None = int(req.duration_days) if req.duration_days else None
    weather_pct = float(req.bad_weather_pct or 0.0)
    fixed_cols = 15

    # ── Assumed start anchor: relative contract days on a real calendar ──────
    start_dt: date | None = None
    if req.start_date:
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
            try:
                start_dt = datetime.strptime(req.start_date.strip(), fmt).date()
                break
            except ValueError:
                continue
    if start_dt is None:
        _today = date.today()
        start_dt = date(_today.year + (1 if _today.month == 12 else 0), _today.month % 12 + 1, 1)
    hol0 = holidays_bg(start_dt.year)
    while start_dt.weekday() >= 5 or start_dt in hol0:
        start_dt += timedelta(days=1)
    _hol_cache: dict[int, set[date]] = {}

    def _window(total: int) -> dict[str, Any]:
        """Calendar layout of a term of ``total`` days: prep / SMR / weather / tests / handover."""
        w_days = round(total * weather_pct / 100.0) if weather_pct > 0 else 0
        t_days = max(2, min(5, total // 25))
        h_days = max(2, min(3, total // 40))
        p_days = max(2, min(3, total // 40))
        dates = [start_dt + timedelta(days=i) for i in range(total)]
        hols: set[date] = set()
        for yr in {d.year for d in dates}:
            if yr not in _hol_cache:
                _hol_cache[yr] = holidays_bg(yr)
            hols |= _hol_cache[yr]
        nw = {i for i, d in enumerate(dates) if d.weekday() >= 5 or d in hols}
        grid = [i for i in range(total) if i not in nw]
        s_start = p_days + 1
        s_end = max(s_start + 1, total - w_days - t_days - h_days - 1)
        return {
            "weather_days": w_days, "test_days": t_days, "handover_days": h_days, "prep_days": p_days,
            "day_dates": dates, "holidays": hols, "non_work": nw, "work_grid": grid,
            "smr_start": s_start, "smr_end": s_end,
            "smr_wd": [g for g in grid if s_start - 1 <= g <= s_end - 1],
        }

    # ── Per-position recipe metrics: ч.ч./ед. and мсм/ед. from the same
    #    analyses that priced the KСС (l_out/m_out rows carry per-unit qty) ──
    pos_by_id = {str(p.get("id")): p for p in positions}
    for p in positions:
        rec = p.get("recipe") or {}
        lh_pu = 0.0
        for lr in rec.get("l_out") or []:
            try:
                lh_pu += float(lr[2]) * float(lr[3])
            except (TypeError, ValueError, IndexError):
                continue
        msm_pu = 0.0
        for mr in rec.get("m_out") or []:
            try:
                if str(mr[1]).strip().lower() == "мсм":
                    msm_pu += float(mr[2]) * float(mr[3])
            except (TypeError, ValueError, IndexError):
                continue
        p["_lh_unit"] = lh_pu
        p["_msm_unit"] = msm_pu

    # ── Group leaf positions into SMR phases / consolidated sub-activities ───
    try:
        g_sections = group_boq_positions_for_linear_schedule(positions, "auto")
    except Exception:
        g_sections = []

    section_plans: list[dict[str, Any]] = []
    for sec_i, sec in enumerate(g_sections):
        phase = sec.get("smr_phase") or SMR_PHASES[-1]
        sec_tasks: list[dict[str, Any]] = []
        for t in sec.get("children") or []:
            ids = [str(i) for i in (t.get("boq_position_ids") or [])]
            members = [pos_by_id[i] for i in ids if i in pos_by_id]
            if not members and t.get("id") in pos_by_id:
                members = [pos_by_id[str(t["id"])]]
            lh_total = sum(m.get("_lh_unit", 0.0) * max(0.01, float(m.get("quantity") or 1.0)) for m in members)
            msm_total = sum(m.get("_msm_unit", 0.0) * max(0.01, float(m.get("quantity") or 1.0)) for m in members)
            qty_show = float(t.get("quantity") or 0.0) or sum(float(m.get("quantity") or 0.0) for m in members) or 1.0
            unit_t = str(t.get("unit") or "").strip() or (str(members[0]["unit"]) if members else "к-т")
            norm_codes: list[str] = []
            ords: list[str] = []
            for m in members:
                nc = str(m.get("norm_code") or "").strip()
                if nc and nc not in norm_codes:
                    norm_codes.append(nc)
                ords.append(str(m.get("ordinal") or m.get("global_no") or ""))
            if not ords:
                ords = [str(t.get("ordinal") or "")]
            chd = lh_total / 8.0
            crew = max(2, min(28, int(phase.default_workers)))
            w = math.ceil(chd / crew) if chd > 0 else 1
            if w > 45:
                crew = min(28, max(crew, math.ceil(chd / 45.0)))
                w = max(1, math.ceil(chd / max(1, crew)))
            mach_pairs: list[tuple[str, int]] = []
            for m in members:
                for mn, mc in (m.get("mach_sched") or []):
                    if not any(mn == x[0] for x in mach_pairs):
                        mach_pairs.append((str(mn), int(mc)))
            if not mach_pairs:
                try:
                    drv = derive_task_crew_and_machinery(
                        str(t.get("description") or ""), unit_t, qty_show, max(1, w),
                        {"labor_hours": (lh_total / qty_show) if qty_show > 0 else 0.0},
                        phase=phase,
                    )
                    mach_pairs = [(mi["name"], int(mi["count"])) for mi in drv.get("machinery") or []]
                except Exception:
                    mach_pairs = []
            if msm_total <= 0 and mach_pairs:
                msm_total = sum(cnt * w for _, cnt in mach_pairs)
            sec_tasks.append({
                "desc": str(t.get("description") or ""),
                "ords": ords,
                "norms": "; ".join(norm_codes[:3]) + (f" +{len(norm_codes) - 3}" if len(norm_codes) > 3 else ""),
                "unit": unit_t,
                "qty": qty_show,
                "lh_total": lh_total,
                "chd": chd,
                "msm": msm_total,
                "workers": crew,
                "w_days": max(1, w),
                "mach_pairs": mach_pairs,
                "members": members,
            })
        section_plans.append({"sec": sec, "phase": phase, "idx": sec_i, "tasks": sec_tasks, "chains": 1})

    # ── Working-day layout: parallel crew workfronts inside a phase (each
    #    chain is FS-sequential), SS + overlap across phases ─────────────────
    def _layout() -> int:
        wd_cursor = 0
        last_end = 0
        for sp in section_plans:
            sec_start = max(0, wd_cursor)
            k = max(1, min(len(sp["tasks"]), sp.get("chains", 1)))
            chains: list[list[dict[str, Any]]] = [[] for _ in range(k)]
            ends = [0] * k
            for tk in sorted(sp["tasks"], key=lambda t: -t["w_days"]):
                ci = ends.index(min(ends))
                chains[ci].append(tk)
                ends[ci] += tk["w_days"]
            sec_end = sec_start
            for chain in chains:
                cur = sec_start
                prev_ord: str | None = None
                for tk in chain:
                    tk["o_s"] = cur
                    tk["o_e"] = cur + tk["w_days"] - 1
                    tk["dep_txt"] = f"Поз. {prev_ord} (КН)" if prev_ord else None
                    prev_ord = tk["ords"][0]
                    cur = tk["o_e"] + 1
                sec_end = max(sec_end, cur - 1)
            sec_span = max(1, sec_end - sec_start + 1)
            lag = max(1, int(round(sec_span * float(sp["phase"].overlap_ratio or 0.5))))
            sp["o_s"], sp["o_e"], sp["lag"] = sec_start, sec_end, lag
            wd_cursor = sec_start + lag
            last_end = max(last_end, sec_end)
        return last_end

    plan_span = _layout() + 1 if section_plans else 0
    natural_span = plan_span
    smr_budget_wd = max(1, len(_window(offered_days)["smr_wd"])) if offered_days else plan_span
    if offered_days and plan_span > smr_budget_wd and section_plans:
        # Pass 1 — scale durations down via bigger crews (ч.дни stays fixed)
        factor = smr_budget_wd / plan_span
        for sp in section_plans:
            for tk in sp["tasks"]:
                w_tgt = max(1, int(round(tk["w_days"] * factor)))
                if tk["chd"] > 0:
                    crew = max(2, min(28, math.ceil(tk["chd"] / w_tgt)))
                    tk["workers"] = crew
                    tk["w_days"] = max(1, math.ceil(tk["chd"] / crew))
                else:
                    tk["w_days"] = w_tgt
        plan_span = _layout() + 1
    # Pass 2 — parallel workfronts (separate crews) inside the widest phases
    guard = 0
    while offered_days and plan_span > smr_budget_wd and guard < 32:
        guard += 1
        cand = max(
            (sp for sp in section_plans if sp.get("chains", 1) < len(sp["tasks"])),
            key=lambda sp: sp["o_e"] - sp["o_s"],
            default=None,
        )
        if cand is None:
            break
        cand["chains"] = cand.get("chains", 1) + 1
        plan_span = _layout() + 1

    # ── Term = offered term when the work fits it, else the real end day ─────
    # Overflowing activities used to be clamped onto the last SMR day (export BOQ_f43c6815:
    # 109/139 ended on "Ден 106"), so the plan "fitted" any term. Now the grid grows to the day
    # the work actually ends and the shortfall is recorded for the audit - never hidden.
    total_days = max(10, offered_days or (plan_span + 8))
    win = _window(total_days)
    while plan_span > len(win["smr_wd"]) and total_days < 20000:
        total_days += max(1, plan_span - len(win["smr_wd"]))
        win = _window(total_days)
    if not offered_days:
        # computed term: trim back to the smallest term the work fits in
        while total_days > 10:
            trial = _window(total_days - 1)
            if plan_span > len(trial["smr_wd"]):
                break
            total_days -= 1
            win = trial
    weather_days, test_days = win["weather_days"], win["test_days"]
    handover_days, prep_days = win["handover_days"], win["prep_days"]
    day_dates, holidays, non_work = win["day_dates"], win["holidays"], win["non_work"]
    work_grid, smr_start, smr_end, smr_wd = win["work_grid"], win["smr_start"], win["smr_end"], win["smr_wd"]
    total_cols = fixed_cols + total_days
    req._term_info = {
        "source": req._term_source or ("operator" if offered_days else "computed"),
        "offered_days": offered_days,
        "needed_days": total_days,
        "fits": offered_days is None or total_days <= offered_days,
        "natural_smr_work_days": natural_span,
        "weather_pct": weather_pct,
    }
    req.duration_days = total_days

    def _ord_to_grid(o: int) -> int:
        if not smr_wd:
            return smr_start
        return smr_wd[min(max(0, o), len(smr_wd) - 1)] + 1

    # ── Emit sched_rows (code carries member ordinals for full KCC coverage) ─
    sched_rows: list[dict[str, Any]] = []
    work_days_in = lambda a, b: sum(1 for g in range(a - 1, b) if g not in non_work) if b >= a else 0
    if req.include_itr_staff:
        itr_wd = work_days_in(1, total_days)
        sched_rows.extend([
            {
                "type": "summary", "code": "ИТР СЪСТАВ", "norms": "",
                "name": f"РЪКОВОДЕН И ИНЖЕНЕРНО-ТЕХНИЧЕСКИ СЪСТАВ НА ОБЕКТА (постоянно присъствие от Ден 1 до Ден {total_days})",
                "unit": "", "qty": None, "norm_hh": None, "chd": float(3 * itr_wd), "msm": None,
                "s_day": 1, "e_day": total_days, "w_days": itr_wd, "dep": f"Ден 1 ÷ Ден {total_days}",
                "workers": 3, "mach_list": [], "mach_label": "Постоянен ръководен и контролен състав (3 лица/ден)",
                "is_crit": False, "all_days": True,
            },
            {
                "type": "itr", "code": "ИТР-1", "norms": "",
                "name": f"Технически ръководител — оперативно ръководство, организация и координация на СМР (Ден 1 ÷ Ден {total_days})",
                "unit": "кал. дни", "qty": total_days, "norm_hh": None, "chd": float(itr_wd), "msm": None,
                "s_day": 1, "e_day": total_days, "w_days": itr_wd, "dep": f"Постоянно (Д1–Д{total_days})",
                "workers": 1, "mach_list": [], "mach_label": "Контролно-измервателни уреди и техническа документация",
                "is_crit": False, "all_days": True,
            },
            {
                "type": "itr", "code": "ИТР-2", "norms": "",
                "name": f"Експерт по контрол на качеството — входящ контрол на материалите и оперативен контрол на изпълнението (Ден 1 ÷ Ден {total_days})",
                "unit": "кал. дни", "qty": total_days, "norm_hh": None, "chd": float(itr_wd), "msm": None,
                "s_day": 1, "e_day": total_days, "w_days": itr_wd, "dep": f"Постоянно (Д1–Д{total_days})",
                "workers": 1, "mach_list": [], "mach_label": "Контролно-измервателни уреди за качество и сертификати",
                "is_crit": False, "all_days": True,
            },
            {
                "type": "itr", "code": "ИТР-3", "norms": "",
                "name": f"Длъжностно лице по безопасност и здраве — ежедневен контрол по ЗБУТ, инструктажи и спазване на ПБЗ (Ден 1 ÷ Ден {total_days})",
                "unit": "кал. дни", "qty": total_days, "norm_hh": None, "chd": float(itr_wd), "msm": None,
                "s_day": 1, "e_day": total_days, "w_days": itr_wd, "dep": f"Постоянно (Д1–Д{total_days})",
                "workers": 1, "mach_list": [], "mach_label": "Лични предпазни средства и табели по ЗБУТ и ПБЗ",
                "is_crit": False, "all_days": True,
            },
        ])

    prep_wd = work_days_in(1, prep_days)
    sched_rows.extend([
        {
            "type": "summary", "code": "ЕТАП I", "norms": "",
            "name": "ЕТАП I. ПОДГОТВИТЕЛНИ РАБОТИ И ОТКРИВАНЕ НА СТРОИТЕЛНАТА ПЛОЩАДКА (Наредба № 3 / Образец № 2/2а)",
            "unit": "", "qty": None, "norm_hh": None, "chd": float(4 * prep_wd), "msm": None,
            "s_day": 1, "e_day": prep_days, "w_days": prep_wd, "dep": "Начало",
            "workers": 4, "mach_list": [],
            "mach_label": "Геодезическа апаратура – 1 бр.; Бордови автомобил с кран – 1 бр.",
            "is_crit": True, "all_days": False,
        },
        {
            "type": "milestone", "code": "АКТ 2/2а", "norms": "",
            "name": "Подписване на Протокол обр. 2/2а за откриване на строителна площадка и определяне на строителна линия и ниво (Наредба № 3/31.07.2003 г.)",
            "unit": "бр.", "qty": 1, "norm_hh": None, "chd": 4.0, "msm": None,
            "s_day": 1, "e_day": 1, "w_days": 1, "dep": "Договор",
            "workers": 4, "mach_list": [("Геодезическа апаратура", 1)], "mach_label": "Геодезическа апаратура – 1 бр.",
            "is_crit": True, "all_days": True,
        },
        {
            "type": "task", "code": "ПОДГ-1", "norms": "",
            "name": "Временно строителство, обезопасяване по ЗЗБУТ и ПБЗ, временно захранване и информационна табела",
            "unit": "к-т", "qty": 1, "norm_hh": None, "chd": float(4 * prep_wd), "msm": float(prep_wd),
            "s_day": 1, "e_day": prep_days, "w_days": prep_wd, "dep": "АКТ 2/2а (СС)",
            "workers": 4, "mach_list": [("Бордови автомобил с кран", 1)], "mach_label": "Бордови автомобил с кран – 1 бр.",
            "is_crit": True, "all_days": False,
        },
    ])

    # ── SMR phase sections: summary + consolidated tasks (FS inside, SS across) ──
    ROMAN = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII", "XIV", "XV"]
    last_plan_ord = plan_span - 1
    prev_sec_code = "ПОДГ-1"
    prev_sec_lag = 0
    for sp in section_plans:
        sec = sp["sec"]
        phase = sp["phase"]
        sec_code = f"ФАЗА {ROMAN[min(sp['idx'], len(ROMAN) - 1)]}"
        sec_s_day = _ord_to_grid(sp["o_s"]) if sp["tasks"] else smr_start
        sec_e_day = _ord_to_grid(sp["o_e"]) if sp["tasks"] else smr_start
        sec_wd = work_days_in(sec_s_day, sec_e_day)
        sec_chd = sum(tk["chd"] for tk in sp["tasks"])
        sec_msm = sum(tk["msm"] for tk in sp["tasks"])
        sec_workers = max((tk["workers"] for tk in sp["tasks"]), default=0)
        sched_rows.append({
            "type": "summary", "code": sec_code, "norms": "",
            "name": f"{sec_code}. {str(sec.get('title') or phase.title_bg).upper()} ({len(sp['tasks'])} дейности)",
            "unit": "", "qty": None, "norm_hh": None,
            "chd": round(sec_chd, 1) if sec_chd > 0 else None,
            "msm": round(sec_msm, 1) if sec_msm > 0 else None,
            "s_day": sec_s_day, "e_day": sec_e_day, "w_days": sec_wd,
            "dep": f"{prev_sec_code} (СС+{prev_sec_lag} р.д.)" if sp["idx"] > 0 else "ПОДГ-1 (КН)",
            "workers": sec_workers, "mach_list": [], "mach_label": f"Съгласно видовете СМР — {phase.title_bg}",
            "is_crit": False, "all_days": False,
        })
        sec_lag = int(sp.get("lag") or prev_sec_lag or 0)
        for tk in sp["tasks"]:
            t_s_day = _ord_to_grid(tk["o_s"])
            t_e_day = _ord_to_grid(tk["o_e"])
            dep_txt = tk.get("dep_txt") or (f"{prev_sec_code} (СС+{sec_lag} р.д.)" if sp["idx"] > 0 else "ПОДГ-1 (КН)")
            mach_lbl = "; ".join(f"{mn} – {mc} бр." for mn, mc in tk["mach_pairs"]) if tk["mach_pairs"] else "Ръчен и ел. инструмент (без тежка механизация)"
            sched_rows.append({
                "type": "task", "code": f"Поз. {','.join(tk['ords'])}", "norms": tk["norms"],
                "name": tk["desc"], "unit": tk["unit"], "qty": tk["qty"],
                "norm_hh": round(tk["lh_total"] / tk["qty"], 3) if tk["qty"] > 0 else None,
                "chd": round(tk["chd"], 1) if tk["chd"] > 0 else None,
                "msm": round(tk["msm"], 1) if tk["msm"] > 0 else None,
                "s_day": t_s_day, "e_day": t_e_day, "w_days": tk["w_days"],
                "dep": dep_txt, "workers": tk["workers"], "mach_list": tk["mach_pairs"],
                "mach_label": mach_lbl, "is_crit": tk["o_e"] == last_plan_ord, "all_days": False,
            })
        prev_sec_code = sec_code
        prev_sec_lag = sec_lag
        # Statutory Act 14 milestone at the end of the Конструкции phase
        if getattr(sec.get("smr_phase"), "code", "") == "phase_04_construction":
            a14_day = _ord_to_grid(sp["o_e"])
            sched_rows.append({
                "type": "milestone", "code": "АКТ 14", "norms": "",
                "name": "Акт обр. 14 — Приемане на конструкцията (груб строеж) от надзорната комисия (Наредба № 3/31.07.2003 г.)",
                "unit": "бр.", "qty": 1, "norm_hh": None, "chd": 4.0, "msm": None,
                "s_day": a14_day, "e_day": a14_day, "w_days": 1, "dep": f"{sec_code} (КН)",
                "workers": 4, "mach_list": [], "mach_label": "Комисия Надзор / Геодезически измервания",
                "is_crit": True, "all_days": True,
            })

    last_work_day = max((r["e_day"] for r in sched_rows if r["type"] in ("task", "testing")), default=smr_end)

    # ── Epilogue: weather reserve right after work; testing+handover pinned to tail ──
    h_e = total_days - 1
    h_s = max(1, h_e - handover_days + 1)
    t_e = h_s - 1
    t_s = max(1, t_e - test_days + 1)
    w_s = max(1, min(last_work_day + 1, t_s - 1))
    w_e = min(w_s + weather_days - 1, t_s - 1)
    w_span = max(0, w_e - w_s + 1)

    w_wd = work_days_in(w_s, w_e)
    t_wd = work_days_in(t_s, t_e)
    h_wd = work_days_in(h_s, h_e)
    # Weather reserve only when the documents state one or the operator set one.
    if w_span > 0:
        sched_rows.append({
            "type": "weather", "code": f"РЕЗЕРВ {weather_pct:g}%", "norms": "",
            "name": f"ДНИ ЗА НЕБЛАГОПРИЯТНИ АТМОСФЕРНИ УСЛОВИЯ — {weather_pct:g}% от общия срок за изпълнение ({w_span} календарни дни)",
            "unit": "кал. дни", "qty": w_span, "norm_hh": None, "chd": float(2 * w_wd), "msm": None,
            "s_day": w_s, "e_day": w_e, "w_days": w_wd, "dep": f"{prev_sec_code} (КН)",
            "workers": 2, "mach_list": [], "mach_label": "Дежурен екип за водоотвеждане и защита",
            "is_crit": True, "all_days": False,
        })
    sched_rows.extend([
        {
            "type": "testing", "code": f"ЕТАП {ROMAN[len(section_plans) + 1] if len(section_plans) + 1 < len(ROMAN) else 'XIII'}", "norms": "",
            "name": "ИЗВЪРШВАНЕ НА НЕОБХОДИМИТЕ ПРОБИ, ИЗМЕРВАНИЯ, НАСТРОЙКИ И ИЗПИТВАНИЯ",
            "unit": "к-т", "qty": 1, "norm_hh": None, "chd": float(4 * t_wd), "msm": float(t_wd),
            "s_day": t_s, "e_day": t_e, "w_days": t_wd, "dep": (f"РЕЗЕРВ {weather_pct:g}% (КН)" if w_span > 0 else f"{prev_sec_code} (КН)"),
            "workers": 4, "mach_list": [("Сервизен автомобил", 1)],
            "mach_label": "Сервизен автомобил с измервателна лаборатория – 1 бр.",
            "is_crit": True, "all_days": False,
        },
        {
            "type": "testing", "code": f"ЕТАП {ROMAN[len(section_plans) + 2] if len(section_plans) + 2 < len(ROMAN) else 'XIV'}", "norms": "",
            "name": "ДЕЙНОСТИ ПО ПРЕДАВАНЕ НА ОБЕКТА — демонтаж на временни съоръжения, окончателно почистване и екзекутивна документация",
            "unit": "к-т", "qty": 1, "norm_hh": None, "chd": float(4 * h_wd), "msm": float(h_wd),
            "s_day": h_s, "e_day": h_e, "w_days": h_wd, "dep": "Изпитвания (КН)",
            "workers": 4, "mach_list": [("Самосвал", 1)], "mach_label": "Самосвал – 1 бр.",
            "is_crit": True, "all_days": False,
        },
        {
            "type": "milestone", "code": "АКТ 15", "norms": "",
            "name": f"Съставяне и подписване на Констативен акт за установяване годността за приемане на строежа (Приложение № 15 към чл. 7, ал. 3, т. 15 от Наредба № 3/31.07.2003 г.) — КРАЙ НА СРОКА (Ден {total_days})",
            "unit": "бр.", "qty": 1, "norm_hh": None, "chd": 4.0, "msm": None,
            "s_day": total_days, "e_day": total_days, "w_days": 1, "dep": "Предаване (КН)",
            "workers": 4, "mach_list": [], "mach_label": "Комисия Възложител / Изпълнител / Надзор",
            "is_crit": True, "all_days": True,
        },
    ])

    # ── Daily histograms: task/epilogue crews on working days, IТР every day ──
    daily_workers = [0] * total_days
    daily_mach_by_type: dict[str, list[int]] = {m: [0] * total_days for m in ALL_18_MACH_TYPES}
    daily_mach_total = [0] * total_days
    for r_obj in sched_rows:
        if r_obj["type"] == "summary":
            continue
        for d_i in range(max(0, r_obj["s_day"] - 1), min(total_days, r_obj["e_day"])):
            if not r_obj.get("all_days") and d_i in non_work:
                continue
            daily_workers[d_i] += int(r_obj["workers"] or 0)
            for m_name, m_cnt in r_obj["mach_list"]:
                daily_mach_by_type.setdefault(m_name, [0] * total_days)[d_i] += int(m_cnt)
                daily_mach_total[d_i] += int(m_cnt)

    peak_workers = max(daily_workers) if daily_workers else 0
    avg_workers = round(sum(daily_workers) / len(daily_workers), 1) if daily_workers else 0.0
    total_lh = round(sum(float(r.get("chd") or 0) for r in sched_rows if r["type"] != "summary") * 8.0, 1)
    peak_mach = max(daily_mach_total) if daily_mach_total else 0
    covered_pos = sum(len([o for o in tk["ords"] if o]) for sp in section_plans for tk in sp["tasks"])

    # ── Rows 1..7: Compliance Banner & Legend ──
    ws.append(["ПРИЛОЖЕНИЕ КЪМ ОБРАЗЕЦ № 1: ПОДРОБЕН ЛИНЕЕН КАЛЕНДАРЕН ГРАФИК С ДИАГРАМА НА РАБОТНАТА РЪКА И ДИАГРАМА НА МЕХАНИЗАЦИЯТА"])
    ws.append(["1. ОБЕКТ НА ПОРЪЧКАТА:", "", "", proj_title])
    ws.append([
        "2. СРОК ЗА ИЗПЪЛНЕНИЕ (т. I.1 от Образец № 1):",
        "",
        "",
        _term_text(req._term_info, total_days) + f" Начало: Ден 1 — подписване на Протокол за откриване на строителна площадка и определяне на строителна линия и ниво (Приложение № 2/2а към чл. 7, ал. 3, т. 2 от Наредба № 3/31.07.2003 г.). Край: Ден {total_days} — съставяне на Констативен акт за установяване годността за приемане на строежа (Приложение № 15 към чл. 7, ал. 3, т. 15 от Наредба № 3/31.07.2003 г.). Относителни дни — условно начало: {start_dt.strftime('%d.%m.%Y')} г.",
    ])
    ws.append([
        "3. ДНИ ЗА НЕБЛАГОПРИЯТНИ АТМОСФЕРНИ УСЛОВИЯ:",
        "",
        "",
        (f"Предвидени са {weather_pct:g}% от общия срок за изпълнение ({w_span} календарни дни: Ден {w_s} ÷ Ден {w_e}), включени в общия срок от {total_days} календарни дни, за компенсиране на неблагоприятни метеорологични условия (валежи, ниски температури, влажност)."
         if w_span > 0 else
         "Не е предвиден отделен резерв за неблагоприятни атмосферни условия - документацията не посочва такъв и участникът не е задал."),
    ])
    ws.append([
        "4. ОБХВАТ И ТЕХНОЛОГИЧНА ПОСЛЕДОВАТЕЛНОСТ (т. II от Образец № 1):",
        "",
        "",
        f"Графикът обхваща всички {covered_pos} позиции по КСС, групирани в {len(section_plans)} технологични фази, подготвителни работи (Ден 1 ÷ Ден {prep_days}), проби и изпитвания (Ден {t_s} ÷ Ден {t_e}) и предаване на обекта (Ден {h_s} ÷ Ден {total_days}). Продължителността на всяка дейност е изведена от нормите на труд (ч.дни = норма ч.ч. × количество ÷ 8) и избрания екип (бр. дни = ч.дни ÷ работници); посочени са технологични обвързаности (КН/СС), работници (Средно {avg_workers} раб./ден, Пик {peak_workers} раб./ден, Общо {total_lh:.0f} ч.ч.) и механизация по вид и брой (Пик {peak_mach} маш./ден).",
    ])
    ws.append([
        "5. ГАРАНЦИОННИ СРОКОВЕ И ДОГОВОРНИ УСЛОВИЯ (т. I.2 и т. I.3 от Образец № 1):",
        "",
        "",
        "Гаранционните срокове са не по-кратки от минималните по Наредба № 2 от 31.07.2003 г. за въвеждане в експлоатация на строежите в Р България и текат от датата на констативния протокол за приемане на СМР. Участникът приема всички условия на Възложителя и проекта на договор.",
    ])
    legend_wx = f"[Синьо-зелено] Резерв {weather_pct:g}% ({w_span} дни) лошо време   |   " if w_span > 0 else ""
    ws.append([
        f"ЛЕГЕНДА НА ГРАФИКА:   [Синьо] СМР дейност по КСС (с брой раб./ден)   |   [Червено] Критичен път (CPM)   |   {legend_wx}[Зелено] Проби, изпитвания и предаване   |   [Сиво] Почивни/празнични дни   |   [◆ Златно] Акт обр. 2 / 14 / 15",
    ])

    fixed_headers = [
        "№",
        "Код / Поз. КСС",
        "Сметни норми",
        "Наименование на дейността (СМР по КСС)",
        "Мярка",
        "Количество",
        "Норма ч.ч./ед.",
        "Ч.дни общо",
        "Мсм общо",
        "Бр. дни (раб.)",
        "Раб. (бр.)",
        "Механизация (вид и брой)",
        "Начало",
        "Край",
        "Техн. връзка",
    ]
    row8 = list(fixed_headers) + [f"{BG_MONTHS[day_dates[d - 1].month - 1].upper()} {day_dates[d - 1].year}" if day_dates[d - 1].day == 1 or d == 1 else "" for d in range(1, total_days + 1)]
    row9 = [""] * fixed_cols + [BG_WD[day_dates[d - 1].weekday()] for d in range(1, total_days + 1)]
    row10 = [""] * fixed_cols + list(range(1, total_days + 1))
    ws.append(row8)
    ws.append(row9)
    ws.append(row10)

    # Style top 10 header rows — light readable theme (commission-facing document)
    fill_title = PatternFill("solid", fgColor="1F3864")
    fill_hdr = PatternFill("solid", fgColor="E2E8F0")
    fill_subhdr = PatternFill("solid", fgColor="F1F5F9")
    fill_spec_box = PatternFill("solid", fgColor="FFFFFF")
    font_title = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
    font_hdr = Font(name="Calibri", size=9, bold=True, color="1F2937")
    font_day = Font(name="Calibri", size=8, bold=True, color="475569")
    font_spec_b = Font(name="Calibri", size=9, bold=True, color="0F172A")
    font_spec = Font(name="Calibri", size=9, color="1E293B")

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=fixed_cols)
    ws.cell(1, 1).fill = fill_title
    ws.cell(1, 1).font = font_title
    ws.row_dimensions[1].height = 24
    for r_s in range(2, 7):
        ws.merge_cells(start_row=r_s, start_column=1, end_row=r_s, end_column=3)
        ws.merge_cells(start_row=r_s, start_column=4, end_row=r_s, end_column=fixed_cols)
        ws.cell(r_s, 1).font = font_spec_b
        ws.cell(r_s, 1).fill = fill_spec_box
        ws.cell(r_s, 1).alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.cell(r_s, 4).font = font_spec
        ws.cell(r_s, 4).fill = fill_spec_box
        ws.cell(r_s, 4).alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.row_dimensions[r_s].height = 30
    ws.merge_cells(start_row=7, start_column=1, end_row=7, end_column=fixed_cols)
    ws.cell(7, 1).font = font_spec_b
    ws.cell(7, 1).fill = PatternFill("solid", fgColor="E0F2FE")
    for col_i in range(1, fixed_cols + 1):
        ws.merge_cells(start_row=8, start_column=col_i, end_row=10, end_column=col_i)
        ws.cell(8, col_i).fill = fill_hdr
        ws.cell(8, col_i).font = font_hdr
        ws.cell(8, col_i).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # Real month bands (true 28/30/31-day lengths from the assumed start date)
    m_idx = 0
    d_cur = 1
    while d_cur <= total_days:
        d_end = d_cur
        while d_end + 1 <= total_days and day_dates[d_end].month == day_dates[d_cur - 1].month:
            d_end += 1
        m_idx += 1
        c0, c1 = fixed_cols + d_cur, fixed_cols + d_end
        if c1 > c0:
            ws.merge_cells(start_row=8, start_column=c0, end_row=8, end_column=c1)
        mc = ws.cell(8, c0, value=f"МЕСЕЦ {m_idx} — {BG_MONTHS[day_dates[d_cur - 1].month - 1].upper()} {day_dates[d_cur - 1].year} (Ден {d_cur} ÷ Ден {d_end})")
        mc.fill = fill_title
        mc.font = font_hdr
        mc.alignment = Alignment(horizontal="center", vertical="center")
        d_cur = d_end + 1

    # Weekday row: letters + shaded non-working days
    fill_off = PatternFill("solid", fgColor="CBD5E1")
    fill_grid_off = PatternFill("solid", fgColor="F1F5F9")
    for d_num in range(1, total_days + 1):
        wc = ws.cell(9, fixed_cols + d_num)
        wc.fill = fill_off if (d_num - 1) in non_work else fill_subhdr
        wc.font = font_day
        wc.alignment = Alignment(horizontal="center", vertical="center")

    for d_num in range(1, total_days + 1):
        dc = ws.cell(10, fixed_cols + d_num)
        dc.fill = fill_off if (d_num - 1) in non_work else fill_hdr
        dc.font = font_day
        dc.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[get_column_letter(fixed_cols + d_num)].width = 2.6

    for col_i, w in {1: 5, 2: 16, 3: 15, 4: 46, 5: 8, 6: 10, 7: 10, 8: 9, 9: 8, 10: 9, 11: 7, 12: 32, 13: 9, 14: 9, 15: 16}.items():
        ws.column_dimensions[get_column_letter(col_i)].width = w
    ws.freeze_panes = "P11"

    # Append activity rows with day markers and ALWAYS style active Gantt bars & fixed columns
    fill_task_bar = PatternFill("solid", fgColor="2563EB")
    fill_crit_bar = PatternFill("solid", fgColor="DC2626")
    fill_itr_bar = PatternFill("solid", fgColor="8B5CF6")
    fill_itr_row = PatternFill("solid", fgColor="EDE9FE")
    fill_weather_bar = PatternFill("solid", fgColor="0EA5E9")
    fill_weather_row = PatternFill("solid", fgColor="E0F2FE")
    fill_test_bar = PatternFill("solid", fgColor="10B981")
    fill_test_row = PatternFill("solid", fgColor="D1FAE5")
    fill_ms_bar = PatternFill("solid", fgColor="F59E0B")
    fill_ms_row = PatternFill("solid", fgColor="FEF3C7")
    fill_sec_bar = PatternFill("solid", fgColor="94A3B8")
    fill_sec_row = PatternFill("solid", fgColor="E2E8F0")
    fill_hist = PatternFill("solid", fgColor="DBEAFE")
    fill_mhist = PatternFill("solid", fgColor="FEF3C7")
    fill_mhist_tot = PatternFill("solid", fgColor="FDE68A")
    font_bar = Font(name="Calibri", size=8, bold=True, color="FFFFFF")
    font_sec = Font(name="Calibri", size=9, bold=True, color="0F172A")
    font_row = Font(name="Calibri", size=9, color="1E293B")
    thin_side = Side(style="thin", color="CBD5E1")
    bdr_cell = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    center = Alignment(horizontal="center", vertical="center")

    for idx_r, r_obj in enumerate(sched_rows, start=1):
        rtype = r_obj["type"]
        is_sum = rtype == "summary"
        is_ms = rtype == "milestone"
        s_d = r_obj["s_day"]
        e_d = r_obj["e_day"]
        dur = e_d - s_d + 1
        name_txt = r_obj["name"] if rtype in ("summary", "milestone", "weather", "testing") else f"  {r_obj['name']}"
        day_cells = [
            ("◆" if is_ms else "")
            if s_d <= d_num <= e_d
            else ""
            for d_num in range(1, total_days + 1)
        ]
        vals = [
            idx_r,
            r_obj["code"],
            r_obj.get("norms") or "",
            name_txt,
            r_obj["unit"],
            round(float(r_obj["qty"]), 2) if r_obj["qty"] is not None else "",
            round(float(r_obj["norm_hh"]), 3) if r_obj.get("norm_hh") else "",
            round(float(r_obj["chd"]), 1) if r_obj.get("chd") else "",
            round(float(r_obj["msm"]), 1) if r_obj.get("msm") else "",
            r_obj.get("w_days") or dur,
            r_obj["workers"] if r_obj["workers"] > 0 else "",
            r_obj["mach_label"],
            f"Ден {s_d}",
            f"Ден {e_d}",
            r_obj["dep"],
        ] + day_cells
        ws.append(vals)
        r_cur = ws.max_row
        b_fill = (
            fill_ms_bar if is_ms
            else fill_sec_bar if is_sum
            else fill_itr_bar if rtype == "itr"
            else fill_weather_bar if rtype == "weather"
            else fill_test_bar if rtype == "testing"
            else fill_crit_bar if r_obj.get("is_crit")
            else fill_task_bar
        )
        r_fill = (
            fill_sec_row if is_sum
            else fill_ms_row if is_ms
            else fill_itr_row if rtype == "itr"
            else fill_weather_row if rtype == "weather"
            else fill_test_row if rtype == "testing"
            else None
        )
        for cc in range(1, fixed_cols + 1):
            fc = ws.cell(r_cur, cc)
            fc.font = font_sec if (is_sum or is_ms or rtype in ("itr", "weather", "testing")) else font_row
            fc.border = bdr_cell
            if r_fill is not None:
                fc.fill = r_fill
        ws.row_dimensions[r_cur].height = 18 if (is_sum or is_ms) else 15
        for d_num in range(1, total_days + 1):
            gc = ws.cell(r_cur, fixed_cols + d_num)
            gc.border = bdr_cell
            if s_d <= d_num <= e_d:
                gc.fill = b_fill
                gc.font = font_bar
                gc.alignment = center
            elif (d_num - 1) in non_work:
                gc.fill = fill_grid_off

    # Synchronized Daily Workforce Histogram & 18-Machine Histogram at bottom of Линеен График
    ws.append([])
    ws.append(["ДИАГРАМА НА РАБОТНАТА РЪКА (Брой работници по дни: Ден 1 ÷ Ден " + str(total_days) + ")"] + [""] * (fixed_cols - 1) + list(range(1, total_days + 1)))
    r_wfh = ws.max_row
    ws.merge_cells(start_row=r_wfh, start_column=1, end_row=r_wfh, end_column=fixed_cols)
    ws.cell(r_wfh, 1).fill = fill_title
    ws.cell(r_wfh, 1).font = font_hdr
    for d_num in range(1, total_days + 1):
        c_dh = ws.cell(r_wfh, fixed_cols + d_num)
        c_dh.fill = fill_hdr
        c_dh.font = font_day
        c_dh.alignment = center

    ws.append(["", "РАБ-ОБЩО", "", f"Общ брой работници на обекта по дни (Средно: {avg_workers} раб./ден | Пик: {peak_workers} раб./ден)", "чов./ден", "", "", "", "", total_days, peak_workers, f"Максимум: {peak_workers} раб./ден", "Ден 1", f"Ден {total_days}", f"Общо {total_lh:.0f} ч.ч."] + daily_workers)
    r_wfr = ws.max_row
    for cc in range(1, fixed_cols + total_days + 1):
        cw = ws.cell(r_wfr, cc)
        cw.fill = fill_hist if (cc <= fixed_cols or (cc - fixed_cols - 1) not in non_work) else fill_grid_off
        cw.font = font_sec
        cw.border = bdr_cell
        if cc > fixed_cols:
            cw.alignment = center

    ws.append([])
    ws.append(["ДИАГРАМА НА МЕХАНИЗАЦИЯТА ПО ВИД И БРОЙ (Ден 1 ÷ Ден " + str(total_days) + ")"] + [""] * (fixed_cols - 1) + list(range(1, total_days + 1)))
    r_mhh = ws.max_row
    ws.merge_cells(start_row=r_mhh, start_column=1, end_row=r_mhh, end_column=fixed_cols)
    ws.cell(r_mhh, 1).fill = fill_title
    ws.cell(r_mhh, 1).font = font_hdr
    for d_num in range(1, total_days + 1):
        c_dh = ws.cell(r_mhh, fixed_cols + d_num)
        c_dh.fill = fill_hdr
        c_dh.font = font_day
        c_dh.alignment = center

    mach_rows_out: list[tuple[str, str, list[int]]] = []
    for i, m_name in enumerate(ALL_18_MACH_TYPES):
        m_arr = daily_mach_by_type.get(m_name, [0] * total_days)
        m_code = f"МЕХ-{i+1:02d}"
        mach_rows_out.append((m_code, m_name, m_arr))
        m_peak = max(m_arr) if m_arr else 0
        m_days = sum(1 for v in m_arr if v > 0)
        ws.append(["", m_code, "", m_name, "бр./ден", sum(m_arr), "", "", "", m_days, m_peak, f"{m_name} – до {m_peak} бр./ден", "", "", f"Пик: {m_peak} бр."] + m_arr)
        r_mr = ws.max_row
        for cc in range(1, fixed_cols + 1):
            cm = ws.cell(r_mr, cc)
            cm.font = font_row
            cm.border = bdr_cell
        for d_i, mv in enumerate(m_arr, start=1):
            cm = ws.cell(r_mr, fixed_cols + d_i)
            cm.border = bdr_cell
            if mv > 0:
                cm.fill = fill_mhist
                cm.font = font_sec
                cm.alignment = center
            elif (d_i - 1) in non_work:
                cm.fill = fill_grid_off

    ws.append(["", "МЕХ-ОБЩО", "", f"ОБЩО МАШИНИ НА ОБЕКТА ПО ДНИ (Пик: {peak_mach} маш./ден)", "бр./ден", sum(daily_mach_total), "", "", "", total_days, peak_mach, f"Пик: {peak_mach} маш./ден", "Ден 1", f"Ден {total_days}", "Сума по дни"] + daily_mach_total)
    r_mtot = ws.max_row
    for cc in range(1, fixed_cols + total_days + 1):
        cm = ws.cell(r_mtot, cc)
        cm.fill = fill_mhist_tot
        cm.font = font_sec
        cm.border = bdr_cell
        if cc > fixed_cols:
            cm.alignment = center

    # ── Legal footer (per the contracting-authority template) ───────────────
    ws.append([])
    ws.append(["Продължителност на работния ден: 8 часа. Продължителност на една машиносмяна: 8 часа."])
    ws.append([
        "ЗАБЕЛЕЖКА: 1. При сключване на договора линейният календарен график се актуализира според реалната дата на откриване на строителната площадка (Протокол обр. 2/2а), без да се изменят продължителностите на дейностите и общият срок. "
        "2. Нормата на труд (норма ч.ч.) и човекодните (ч.дни = норма ч.ч. × количество ÷ 8 ч/ден) са изведени от анализите на единичните цени по КСС; броят дни е изчислен като ч.дни ÷ брой работници и представлява работни дни, разположени върху календарната решетка с отчитане на почивните и официалните празнични дни (отбелязани в сиво). "
        f"3. Максималният брой човекочасове за 1 работник за 1 календарен ден е по Кодекса на труда. Условно начало: Ден 1 = {start_dt.strftime('%d.%m.%Y')} г."
    ])
    for r_f in range(ws.max_row - 2, ws.max_row + 1):
        ws.cell(r_f, 1).font = Font(name="Calibri", size=9, italic=True, color="334155")
        ws.cell(r_f, 1).alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
    ws.merge_cells(start_row=ws.max_row, start_column=1, end_row=ws.max_row, end_column=fixed_cols)
    ws.row_dimensions[ws.max_row].height = 42

    # Print setup — the commission prints this; make it legible on paper
    last_row = ws.max_row
    ws.print_area = f"A1:{get_column_letter(fixed_cols + total_days)}{last_row}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "8:10"
    ws.print_title_cols = "A:O"
    ws.page_margins.left = ws.page_margins.right = 0.25
    ws.page_margins.top = ws.page_margins.bottom = 0.4

    return daily_workers, mach_rows_out, day_dates, non_work


def read_eop_tender_document(
    tender_id: str,
    doc_query: str | None = None,
    section_or_keyword: str | None = None,
) -> dict[str, Any]:
    """Read and search the full text of any document inside an EOP tender (local folder or live CAIS EOP)."""
    tid_raw = (tender_id or "").strip()
    tid_clean = re.sub(r"^[TtТт]\s*", "", tid_raw).strip()
    doc_q = (doc_query or "").strip().lower()
    kw_q = (section_or_keyword or "").strip()

    matched_docs: list[dict[str, Any]] = []
    if tid_clean.isdigit():
        try:
            import sys as _sys
            import urllib.request as _ureq
            import pypdf as _pypdf

            _app_dir = _eop_app_dir()
            if _app_dir not in _sys.path:
                _sys.path.insert(0, _app_dir)
            import eop as _eop_mod

            meta = _eop_mod.fetch_tender(int(tid_clean)) or {}
            for d_item in meta.get("documents") or []:
                d_name = str(d_item.get("name") or "")
                d_id = d_item.get("docId")
                if doc_q and doc_q not in d_name.lower() and doc_q != str(d_id):
                    continue
                if d_id and d_name.lower().endswith(".pdf"):
                    su = _eop_mod.signed_url(d_id)
                    url = su.get("Url") or su.get("url") if isinstance(su, dict) else str(su)
                    if url and url.startswith("http"):
                        pdf_b = _ureq.urlopen(url, timeout=25).read()
                        rdr = _pypdf.PdfReader(io.BytesIO(pdf_b))
                        pages_txt = [(i + 1, pg.extract_text() or "") for i, pg in enumerate(rdr.pages)]
                        full_t = "\n".join(f"--- [Стр. {pno}] ---\n{pt}" for pno, pt in pages_txt)
                        excerpts: list[str] = []
                        if kw_q:
                            for m in re.finditer(re.escape(kw_q), full_t, re.I):
                                s = max(0, m.start() - 160)
                                e = min(len(full_t), m.end() + 420)
                                excerpts.append(re.sub(r"\s+", " ", full_t[s:e]).strip())
                                if len(excerpts) >= 10:
                                    break
                        else:
                            excerpts.append(full_t[:3500])
                        matched_docs.append({
                            "name": d_name,
                            "doc_id": d_id,
                            "pages": len(pages_txt),
                            "chars": len(full_t),
                            "excerpts": excerpts,
                        })
        except Exception as exc:
            return {"tender_id": f"T{tid_clean}", "error": str(exc), "documents": []}

    return {
        "tender_id": f"T{tid_clean}",
        "doc_query": doc_query,
        "section_or_keyword": section_or_keyword,
        "documents_matched": len(matched_docs),
        "documents": matched_docs,
    }


