// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Per-line candidates hub — opened from the red "Кандидати" beacon chip the
 * ordinal cell paints on every unpriced leaf row.
 *
 * Three doors, one drawer:
 *
 * - "Кандидати" — the advisory corpus shortlist (top-10 CWICR matches for the
 *   line's own wording, spec-verdict chips included). Every row carries an
 *   Apply; nothing is written until the operator clicks it. This is the
 *   suggestion contract made visible: ten closest candidates, not one forced
 *   answer.
 * - "Добави от анализни норми" — a launch card into the existing price-analysis
 *   (анализ на цена) drawer for the same position. The hub defers to that
 *   drawer rather than re-implementing norm work-ups.
 * - "Избери от база данни" — a launch card into the existing cost-database
 *   search modal for the same position.
 *
 * The drawer never writes: `onApply` is owned by the host (BOQEditorPage),
 * which runs the same guarded update path as the cost-finder apply.
 */
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Calculator, Database, Globe, Info, ListChecks, Sigma, X } from 'lucide-react';
import { apiGet } from '@/shared/lib/api';
import { formatSourceLabel as fmtSourceLabel } from '@/shared/lib/formatters';
import { buildWebSearchUrl } from '@/shared/lib/websearch';
import { CwicrMatchPanel } from '../costs/CwicrMatchPanel';
import type { CwicrMatchResult } from '../costs/api';

/** One row of the batch-pass shortlist persisted on the position. */
export interface StoredCandidate {
  code: string;
  description?: string;
  unit?: string;
  rate?: string | number;
  rate_line_unit?: number | null;
  score?: string | number;
  currency?: string;
  canonized?: boolean;
  spec_verdict?: string;
  cost_item_id?: string;
  price_as_of?: string;
}

/** One row of the precedent arm stored on the position. */
export interface StoredPrecedent {
  id?: string;
  name?: string;
  unit?: string;
  observed_rate?: number | string;
  /** observed_rate converted into the position's unit (backend). */
  rate_line_unit?: number | null;
  unit_factor?: string | null;
  unit_compatible?: boolean;
  score?: string | number;
  source_doc?: string;
  /** Tender's public id emitted by the backend (or null when unresolvable) —
   *  the provenance line shows id + date, never the filename. */
  source_label?: string | null;
  /** Observed/source date of the analysis. */
  date?: string | null;
  /** Awarded recipe rows for the "рецепта" expander (oe_norm_precedent.resources). */
  recipe?: RecipeRow[];
}

/** One recipe component in the "рецепта" expander (norm/precedent/corpus row). */
export interface RecipeRow {
  name?: string | null;
  qty?: string | number | null;
  unit?: string | null;
  rate?: string | number | null;
  amount?: string | number | null;
  kind?: string | null;
  /** Where the rate came from: map (corpus) / project_rate / resource_price
   *  (operator card edit). */
  rate_source?: string | null;
  /** Norm book's own list column (unedited Ed_Cena) — a hint the operator
   *  may overtype, never a resolved rate. */
  book_rate?: string | number | null;
  book_currency?: string | null;
  /** Source unit-vs-recipe quantity mismatch — amount withheld as unsafe. */
  qty_suspect?: boolean | null;
}

/** Shape persisted by the batch pass at `metadata.price_suggestion`. */
export interface PriceSuggestion {
  at?: string;
  corpus?: StoredCandidate[];
  precedents?: StoredPrecedent[];
  median?: {
    /** Backend stores the wrapper even when no canonized median exists. */
    median: number | null;
    /** Currency the member rates were normalised into (bill currency). */
    currency?: string;
    codes?: string[];
    n_canonized?: number;
    n_fresh?: number;
    n_excluded_currency?: number;
    stale?: boolean;
    /** Single canonized row priced at its own observed rate (twin or
     *  score >= 0.85) - never named "median of N" in the card. */
    lone?: boolean;
    /** Pool spread past 3x with no coherent pair - the number is the
     *  observed middle but the evidence is weak. */
    diverged?: boolean;
    /** No coherent pair inside the 3x band - flagged disagreement. */
    disagreeing?: boolean;
  };
}

/* ── Price-evidence endpoint payload ──────────────────────────────────
 * GET /v1/boq/positions/{id}/price-evidence/ answers the drawer's honest
 * two vectors: ``voters`` (corpus rows the veto gates admitted into this
 * line's semantic cell — the ONLY median participants) and ``candidates``
 * (the closest recalled rows the gates EXCLUDED, each with a named veto).
 * Every row carries ``provenance`` — bidder / tender / date — resolved
 * server-side; every field may be null when the tender never resolved.
 */

/** Resolved provenance for one corpus row (every field may be absent). */
export interface EvidenceProvenance {
  bidder?: string | null;
  buyer?: string | null;
  tender_id?: string | null;
  tender_title?: string | null;
  tender_number?: string | null;
  tender_url?: string | null;
  offer_id?: string | null;
  bid_total?: string | null;
  date?: string | null;
  /** Harvest sheet/section the row was pulled from — context, NOT a tender. */
  context?: string | null;
  origin_ref?: string | null;
  source_kind?: string | null;
  /** Clean provenance label (``doc · file``) emitted by the backend —
   *  replaces the raw ``…__Анализи опN(…).xlsx`` harvest filename. */
  source_label?: string | null;
}

/** One voter / candidate row of the price-evidence payload. */
export interface EvidenceRow {
  cost_item_id?: string | null;
  code: string;
  description?: string;
  unit?: string;
  /** Decimal-as-string (v3 §10 contract); the raw corpus rate in ``unit``. */
  rate?: string | number | null;
  currency?: string;
  score?: number | null;
  /** Gate veto code on candidates (WHY it is not a voter); null on voters. */
  veto?: string | null;
  /** Short Bulgarian veto label for the candidate chip. */
  veto_bg?: string | null;
  provenance?: EvidenceProvenance | null;
  /** Twin-pool receipt: this chip (or one of its echoes) actually voted
   *  in the median. Undefined on candidates. */
  voted?: boolean;
  /** Identical (desc, unit, rate) rows minted under other codes — the
   *  same offer repeated, collapsed for display. */
  echoes?: number;
  also_codes?: string[];
  /** Candidate-collapse price span: rival-priced restatements of the same
   *  vetoed text merge once; the range keeps the spread auditable. */
  rate_min?: number | null;
  rate_max?: number | null;
  /** The row's signed material set — feeds the "рецепта" expander. */
  materials?: string[];
}

/** Response of GET /v1/boq/positions/{id}/price-evidence/. */
export interface PriceEvidence {
  position_id: string;
  ordinal?: string;
  description?: string;
  unit?: string | null;
  section_context?: string | null;
  unit_rate?: string | null;
  median?: {
    /** Observed middle price, Decimal-as-string; null when unresolved. */
    value?: string | null;
    currency?: string | null;
    n_voters?: number;
    /** All gate-admitted rows (display count); n_voters = the subset
     *  that actually voted when the twin pool is active. */
    n_pool?: number;
    rung?: 'cell_median' | 'single_voter' | 'diverged' | 'unresolved';
    diverged?: boolean;
    disagreeing?: boolean;
    voter_refs?: string[];
    basis_bg?: string;
  } | null;
  /** Median participants — gate-admitted SAME-work rows. */
  voters?: EvidenceRow[];
  /** Closest recalled rows the gates EXCLUDED (veto + veto_bg per row). */
  candidates?: EvidenceRow[];
  precedents?: StoredPrecedent[];
  stored_suggestion_at?: string | null;
  /**
   * Native fuzzy lanes' bests beside the matcher's verdict — the norm
   * book's pick (`norm`) and the precedent library's pick (`precedent`).
   * `same_work` = both resolved to the same шифър → list one row.
   */
  fuzzy?: {
    norm?: {
      jifwr?: string | null;
      name?: string | null;
      unit?: string | null;
      book_name?: string | null;
      score?: number | null;
      /** Exploded recipe preview for the "рецепта" expander. */
      recipe?: RecipeRow[] | null;
      unresolved?: number;
      /** Priced total — only when EVERY recipe row resolved a rate
       *  (map/operator/project rates; unedited Ed_Cena book prices never
       *  count). */
      total?: string | null;
      /** The СЕК analysis total (directs + charge params) — the number
       *  apply actually writes; shown instead of the direct sum when the
       *  two disagree. */
      analysis_total?: string | null;
      analysis_total_declared?: boolean;
      applyable?: boolean;
    } | null;
    precedent?: {
      id?: string | null;
      anchor?: string | null;
      jifwr?: string | null;
      name?: string | null;
      unit?: string | null;
      unit_compatible?: boolean;
      recipe_complete?: boolean;
      total?: string | null;
      /** The recipe's own recomputed sum — when it and `total` (the bill's
       *  declared ОБЩО) diverge beyond 2x the apply gate asks which lands. */
      recipe_total?: string | null;
      divergent?: boolean;
      /** Spec classes where the анализ disagrees with the line (10см vs 5см). */
      spec_conflicts?: string[] | null;
      instance_count?: number | null;
      score?: number | null;
      date?: string | null;
      source_doc?: string | null;
      source_label?: string | null;
      recipe?: RecipeRow[] | null;
      /** recipe_complete && total && unit_compatible — observed analysis
       *  price, never a minted one. */
      applyable?: boolean;
    } | null;
    same_work?: boolean;
  } | null;
}

export interface CandidatesDrawerProps {
  positionId: string;
  positionOrdinal: string;
  positionDescription: string;
  positionUnit: string;
  /** The position's applied rate (priced lines) — shown in the header. */
  positionRate?: number | string | null;
  /** Project currency code for the applied rate chip (EUR, BGN...). */
  positionCurrency?: string;
  onClose: () => void;
  /** Operator clicked Apply on a corpus row — host owns the guarded write. */
  onApply: (match: CwicrMatchResult) => void;
  /** Operator picked a norm / precedent (сек) — the host applies it AS THE
   *  POSITION'S ANALYSIS (norm-analysis/apply), never just a rate. */
  onApplyAnalysis?: (req: { jifwr?: string | null; precedent_id?: string }) => void;
  /** Stored batch-pass suggestion (metadata.price_suggestion), if any. */
  suggestion?: PriceSuggestion | null;
  /** Open the price-analysis (анализ на цена) hub for this position. */
  onOpenPriceAnalysis: () => void;
  /** Open the cost-database hub for this position. */
  onOpenCostDb: () => void;
}

type HubTab = 'candidates' | 'analyses' | 'costdb';

/** Coerce a stored candidate row into the apply contract. */
// ── Echo dedupe (mirror of backend matcher._desc_tokens / echo pass) ─────
// The same price restated with different qualifiers is ONE observation.
const _NONHEAD = new Set([
  'доставка', 'доставяне', 'монтаж', 'монтиране', 'полагане',
  'изработка', 'направа', 'демонтаж', 'подмяна', 'отстраняване',
  'отвеждане', 'поставяне', 'изпълнение', 'ремонт', 'почистване',
  'разрушаване', 'изкоп', 'засипване', 'навиване', 'окабеляване',
  'натоварване', 'транспортиране', 'разтоварване', 'складиране',
  'извозване',
  'за', 'на', 'от', 'и', 'с', 'в', 'по', 'към', 'до', 'без',
  'при', 'включително', 'вкл', 'нова', 'ново', 'нови', 'нов',
  'стара', 'старо', 'стари', 'стар', 'сглобяем', 'несглобяем',
  'вид', 'тип', 'комплект', 'к-т', 'бр', 'под',
]);
const _HOMO: Record<string, string> = {
  a: 'а', e: 'е', o: 'о', p: 'р', c: 'с', x: 'х',
  y: 'у', k: 'к', m: 'м', t: 'т', h: 'н',
};
const _STEM_SUFFIXES = [
  'ята', 'ите', 'ете', 'те', 'та', 'ти', 'ве', 'ви', 'ни',
  'на', 'не', 'ки', 'ка', 'ке', 'ци', 'и', 'а', 'е', 'о', 'я',
];

function _stem(tok: string): string {
  for (const suf of _STEM_SUFFIXES) {
    if (tok.endsWith(suf) && tok.length - suf.length >= 4) {
      let s = tok.slice(0, tok.length - suf.length);
      if (s.endsWith('в') && s.length > 3) s = s.slice(0, -1);
      return s;
    }
  }
  return tok;
}

// Mirrors the backend's wrap-up tail cut: 'натоварване, транспортиране…
// депо за строителни отпадъци' is scope boilerplate, not object evidence
// - the fingerprint stops reading at its first marker once real content
// was emitted (a line ABOUT transport keeps it - marker at index 0).
const _WRAP_TAIL = /^(натоварв|транспортир|разтоварв|складир|извозв|съгласно)/;

function _descTokens(text: string | undefined): Set<string> {
  const out = new Set<string>();
  for (const m of (text ?? '').toLowerCase().matchAll(/[\p{L}\p{N}_]+/gu)) {
    let tok = m[0];
    const mixed = /[a-z]/.test(tok) && /[а-яёіїєґ]/.test(tok);
    if (mixed) tok = [...tok].map((ch) => _HOMO[ch] ?? ch).join('');
    if (out.size > 0 && _WRAP_TAIL.test(tok)) break;
    if (!_NONHEAD.has(tok)) out.add(_stem(tok));
  }
  return out;
}

function _rowRate(c: StoredCandidate): number {
  return typeof c.rate_line_unit === 'number' && c.rate_line_unit > 0
    ? c.rate_line_unit
    : Number(c.rate) || 0;
}

// 1 EUR = 1.95583 BGN — the fixed adoption peg; the backend normalises
// median members to the bill currency, the member chips mirror that.
const _BGN_PER_EUR = 1.95583;

function _inCurrency(rate: number, src: string | undefined, dst: string | undefined): number {
  const s = (src ?? 'EUR').toUpperCase();
  const d = (dst ?? 'EUR').toUpperCase();
  if (s === d) return rate;
  if (s === 'BGN' && d === 'EUR') return (rate / _BGN_PER_EUR) * 1.3;
  if (s === 'EUR' && d === 'BGN') return rate * _BGN_PER_EUR;
  return rate;
}

function _dedupeEchoes(rows: StoredCandidate[]): StoredCandidate[] {
  // Echo-only collapse: identical (normalized_description, normalized_unit, rate)
  // collapses to 1 card; same work at a DIFFERENT rate is a distinct market bid
  // and MUST stay visible as its own row (never averaged into an unexisting price).
  const byDescUnitRate = new Map<string, StoredCandidate[]>();
  const bucketOrder: string[] = [];
  for (const c of rows) {
    const dKey = (c.description ?? '')
      .trim()
      .toLowerCase()
      .replace(/[.,;:\-–—()[\]"'„“/\s]+/g, ' ')
      .trim();
    const uKey = (c.unit ?? '')
      .toLowerCase()
      .replace(/[\s.]/g, '')
      .replace('²', '2')
      .replace('³', '3')
      .replace('квм', 'm2')
      .replace('м2', 'm2')
      .replace('кубм', 'm3')
      .replace('м3', 'm3');
    const eurRate = _inCurrency(_rowRate(c), c.currency, 'EUR');
    const rKey = eurRate > 0 ? (Math.round(eurRate * 100) / 100).toFixed(2) : '0';
    const key = `${dKey}||${uKey}||${rKey}`;
    if (!byDescUnitRate.has(key)) {
      byDescUnitRate.set(key, []);
      bucketOrder.push(key);
    }
    byDescUnitRate.get(key)!.push(c);
  }
  const collapsed: StoredCandidate[] = [];
  for (const key of bucketOrder) {
    const bucket = byDescUnitRate.get(key)!;
    const only = bucket[0]!;
    const eurRate = _inCurrency(_rowRate(only), only.currency, 'EUR');
    collapsed.push({
      ...only,
      canonized: bucket.some((m) => Boolean(m.canonized)),
      rate: eurRate > 0 ? String(Math.round(eurRate * 10000) / 10000) : only.rate,
      rate_line_unit: eurRate > 0 ? Math.round(eurRate * 10000) / 10000 : only.rate_line_unit,
      currency: 'EUR',
    });
  }

  const kept: StoredCandidate[] = [];
  const sigs: { rate: number; unit: string; toks: Set<string> }[] = [];
  for (const c of collapsed) {
    const rate = Math.round(_rowRate(c) * 100) / 100;
    const unit = (c.unit ?? '')
      .toLowerCase()
      .replace(/[\s.]/g, '')
      .replace('²', '2')
      .replace('³', '3');
    const toks = _descTokens(c.description);
    const echo = sigs.some((s) => {
      if (s.rate !== rate || s.unit !== unit) return false;
      const inter = [...toks].filter((t) => s.toks.has(t)).length;
      if (!inter) return false;
      const small = toks.size <= s.toks.size ? toks : s.toks;
      const big = toks.size <= s.toks.size ? s.toks : toks;
      const contained = [...small].every((t) => big.has(t));
      return contained || inter / (toks.size + s.toks.size - inter) >= 0.7;
    });
    if (echo) continue;
    kept.push(c);
    sigs.push({ rate, unit, toks });
  }
  return kept;
}

function _foldUnit(u: string | undefined): string {
  return (u ?? '')
    .toLowerCase()
    .replace(/^(?:евро|eur|лв|bgn)\s*\/\s*/, '')
    .replace(/[\s.'`]/g, '')
    .replace('²', '2')
    .replace('³', '3')
    .replace('квм', 'm2')
    .replace('м2', 'm2')
    .replace('кубм', 'm3')
    .replace('м3', 'm3')
    .replace('лм', 'm')
    .replace('мд', 'm')
    .replace('м', 'm')
    .replace('бр', 'pcs')
    .replace('компл', 'set')
    .replace('кт', 'set');
}

function storedToMatch(c: StoredCandidate): CwicrMatchResult {
  return {
    cost_item_id: c.cost_item_id ?? '',
    code: c.code,
    description: c.description ?? '',
    unit: c.unit ?? '',
    unit_rate:
      typeof c.rate_line_unit === 'number' && c.rate_line_unit > 0
        ? c.rate_line_unit
        : c.rate_line_unit === null
          ? 0 // proven unconvertible — never write the raw foreign-unit rate
          : Number(c.rate) || 0, // legacy rows: unit already fold-verified
    currency: c.currency ?? 'EUR',
    score: Number(c.score) || 0,
    source: 'corpus',
    spec_verdict: c.spec_verdict,
  };
}

/** Rate this precedent may honestly write onto the line, or 0.
 *  New rows carry rate_line_unit (observed x unit_factor). Legacy rows predate
 *  it: only a proven same-unit (or blank-unit, adopted at factor 1) analysis
 *  may carry its raw observed rate forward — a unit_compatible===false row is
 *  a proven non-convertible pair, never applyable. */
function precedentApplyRate(p: StoredPrecedent, positionUnit: string): number {
  if (p.rate_line_unit === null) return 0;
  if (typeof p.rate_line_unit === 'number') {
    return p.rate_line_unit > 0 ? p.rate_line_unit : 0;
  }
  const obs = Number(p.observed_rate) || 0;
  if (obs <= 0 || p.unit_compatible === false) return 0;
  if (!p.unit?.trim()) return obs;
  const pu = _foldUnit(positionUnit);
  const cu = _foldUnit(p.unit);
  return pu && cu && pu === cu ? obs : 0;
}

function precedentToMatch(p: StoredPrecedent, rate: number): CwicrMatchResult {
  const doc = (p.source_label ?? fmtSourceLabel(p.source_doc)).trim();
  return {
    cost_item_id: p.id ?? '',
    code: doc ? `АНАЛИЗ:${doc}` : `АНАЛИЗ:${(p.id ?? '').slice(0, 8)}`,
    description: p.name ?? '',
    unit: p.unit ?? '',
    unit_rate: rate,
    currency: 'EUR',
    score: Number(p.score) || 0,
    source: 'precedent',
  };
}

/* ── Price-evidence fetch (per-position cache for the drawer session) ── */

const _evidenceCache = new Map<string, Promise<PriceEvidence | null>>();

/**
 * One pull per position per session; concurrent mounts share the promise.
 * A failed/odd answer is NOT cached — the next drawer open retries — and
 * resolves to null so the caller falls back to stored-suggestion rendering.
 */
function _fetchEvidence(positionId: string): Promise<PriceEvidence | null> {
  const cached = _evidenceCache.get(positionId);
  if (cached) return cached;
  const p = apiGet<PriceEvidence>(
    `/v1/boq/positions/${encodeURIComponent(positionId)}/price-evidence/`,
  )
    .then((ev) =>
      ev && typeof ev === 'object' && ('voters' in ev || 'median' in ev)
        ? ev
        : null,
    )
    .catch(() => null);
  _evidenceCache.set(positionId, p);
  void p.then((ev) => {
    if (ev === null) _evidenceCache.delete(positionId);
  });
  return p;
}

/**
 * "Оферта: X · Търг: Y · Дата: Z" — null fields skipped; when nothing
 * resolved at all the row honestly says it carries no recorded source.
 * A tender URL rides along on its own tooltip line when present.
 *
 * The tender's PUBLIC ID wins over its legal title: titles are contract
 * boilerplate ("Изпълнение на СМР за обект … клонове № 4,5,17,18,…") that
 * drowns a one-line tooltip; the id + date identify the source. The title
 * only falls in when no id exists, capped so a monster title cannot wall
 * the tooltip either.
 */
function _provenanceTooltip(p: EvidenceProvenance | null | undefined): string {
  const title = p?.tender_title?.trim();
  const tender =
    p?.tender_id ||
    (title ? (title.length > 100 ? `${title.slice(0, 97)}…` : title) : null);
  const parts = [
    p?.bidder ? `Оферта: ${p.bidder}` : null,
    tender ? `Търг: ${tender}` : null,
    p?.date ? `Дата: ${p.date}` : null,
    p?.context ? `Контекст: ${p.context}` : null,
  ].filter((s): s is string => Boolean(s));
  const base = parts.length ? parts.join(' · ') : 'няма записан източник';
  return p?.tender_url ? `${base}\n${p.tender_url}` : base;
}

/** "рецепта" — an active chip that unfolds what the row is made of:
 *  recipe components (norm/precedent rows with qty/rate/amount) or the
 *  signed material set on a corpus row. Rendered only when data exists —
 *  the chip never promises a recipe it cannot show. */
const _KIND_BG: Record<string, string> = {
  labor: 'bg-sky-500/20 text-sky-800 dark:text-sky-300',
  material: 'bg-emerald-500/20 text-emerald-800 dark:text-emerald-300',
  machinery: 'bg-orange-500/20 text-orange-800 dark:text-orange-300',
};

/** rate_source → provenance chip label: where THIS rate came from. */
const _RSRC_BG: Record<string, string> = {
  map: 'карта',
  project_rate: 'проект',
  resource_price: 'ресурс',
};

function RecipeExpander({
  recipe,
  materials,
  accent = 'amber',
}: {
  recipe?: RecipeRow[] | null;
  materials?: string[] | null;
  accent?: 'amber' | 'indigo' | 'emerald';
}) {
  const [open, setOpen] = useState(false);
  const rows = (recipe ?? []).filter(
    (r) => Number(r?.qty ?? 0) > 0 || r?.amount != null,
  );
  const mats = (materials ?? []).filter(Boolean);
  if (!rows.length && !mats.length) return null;
  const chipCls =
    accent === 'indigo'
      ? 'bg-indigo-500/25 text-indigo-800 dark:text-indigo-300 hover:bg-indigo-500/40'
      : accent === 'emerald'
        ? 'bg-emerald-500/25 text-emerald-800 dark:text-emerald-300 hover:bg-emerald-500/40'
        : 'bg-amber-500/25 text-amber-800 dark:text-amber-300 hover:bg-amber-500/40';
  return (
    <span className="inline-flex flex-col items-stretch">
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          setOpen((o) => !o);
        }}
        className={`rounded px-1.5 py-0.5 font-bold transition-colors ${chipCls}`}
        title={open ? undefined : 'Покажи състава на реда'}
        data-testid="recipe-toggle"
      >
        рецепта {open ? '▾' : '▸'}
      </button>
      {open && (
        <span className="mt-1 flex flex-col gap-0.5 rounded-md border border-border bg-surface-primary/90 px-2 py-1.5 font-normal normal-case">
          {rows.map((r, i) => (
            <span key={i} className="flex items-baseline justify-between gap-2 text-[11px] leading-snug">
              <span className="min-w-0 break-words">
                {r.kind && (
                  <span className={`mr-1 rounded px-1 py-px text-[9px] font-bold ${_KIND_BG[r.kind] ?? 'bg-surface-secondary text-content-secondary'}`}>
                    {r.kind === 'labor' ? 'труд' : r.kind === 'material' ? 'мат' : r.kind === 'machinery' ? 'мех' : r.kind}
                  </span>
                )}
                {r.name}
                {r.qty_suspect && (
                  <span className="ml-1 rounded bg-amber-500/25 px-1 py-px text-[9px] font-bold text-amber-800 dark:text-amber-300" title="Количеството е съмнително за единицата — сумата е скрита">
                    ⚠ кол-во
                  </span>
                )}
              </span>
              <span className="shrink-0 tabular-nums text-content-secondary">
                {r.qty != null ? `${Number(r.qty).toFixed(3).replace(/\.?0+$/, '')} ${r.unit ?? ''}` : ''}
                {r.rate != null ? ` × ${Number(r.rate).toFixed(2)}` : ''}
                {r.amount != null ? ` = ${Number(r.amount).toFixed(2)}` : ''}
                {r.rate_source && (
                  <span className="ml-1 rounded bg-surface-secondary px-1 py-px text-[9px] font-bold text-content-secondary">
                    {_RSRC_BG[r.rate_source] ?? r.rate_source}
                  </span>
                )}
                {r.rate == null && r.book_rate != null && (
                  <span className="ml-1 rounded bg-amber-500/20 px-1 py-px text-[9px] font-bold text-amber-800 dark:text-amber-300" title="Каталожна цена от книгата (Ed_Cena) — не е пазарна оферта; попълнете реална цена">
                    книга {Number(r.book_rate).toFixed(2)}
                  </span>
                )}
              </span>
            </span>
          ))}
          {!rows.length && mats.length > 0 && (
            <span className="flex flex-wrap gap-1">
              {mats.map((m, i) => (
                <span key={i} className="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-800 dark:text-emerald-300">
                  {m}
                </span>
              ))}
            </span>
          )}
        </span>
      )}
    </span>
  );
}

/** Coerce an evidence row into the apply contract (raw corpus rate). */
function evidenceToMatch(r: EvidenceRow, rate: number): CwicrMatchResult {
  return {
    cost_item_id: r.cost_item_id ?? '',
    code: r.code,
    description: r.description ?? '',
    unit: r.unit ?? '',
    unit_rate: rate,
    currency: r.currency ?? 'EUR',
    score: Number(r.score) || 0,
    source: 'corpus',
  };
}

export function CandidatesDrawer({
  positionId,
  positionOrdinal,
  positionDescription,
  positionUnit,
  positionRate,
  positionCurrency,
  onClose,
  onApply,
  onApplyAnalysis,
  suggestion,
  onOpenPriceAnalysis,
  onOpenCostDb,
}: CandidatesDrawerProps) {
  const { t } = useTranslation();
  const [tab, setTab] = useState<HubTab>('candidates');
  // Operator may edit a candidate's price before applying it - the edited
  // value is what the host writes (same guarded update path).
  const [editedRates, setEditedRates] = useState<Record<string | number, string>>({});
  const [liveResults, setLiveResults] = useState<CwicrMatchResult[]>([]);
  // Fresh price-evidence payload; null while loading OR on any failure —
  // both fall through to the stored-suggestion rendering below.
  const [evidence, setEvidence] = useState<PriceEvidence | null>(null);

  useEffect(() => {
    let cancelled = false;
    _fetchEvidence(positionId).then((ev) => {
      if (!cancelled) setEvidence(ev);
    });
    return () => {
      cancelled = true;
    };
  }, [positionId]);
  // Unit-compat gate: rate_line_unit === null means the backend TRIED the
  // conversion and refused - folding can never rescue a proven refusal
  // (EUR/м3 must not apply onto an м line). Rows predating the field
  // (undefined) fall back to the fold check; only those may stay.
  const unitOk = (c: { unit?: string; rate_line_unit?: number | null }) => {
    if (!positionUnit?.trim()) return true;
    if (c.rate_line_unit === null) return false;
    if (typeof c.rate_line_unit === 'number') return c.rate_line_unit > 0;
    const cu = _foldUnit(c.unit);
    const pu = _foldUnit(positionUnit);
    return !cu || !pu || cu === pu;
  };
  const storedFromSuggestion = _dedupeEchoes(suggestion?.corpus ?? []).filter(unitOk);
  const liveAsStored: StoredCandidate[] = _dedupeEchoes(
    liveResults
      .filter((r) => unitOk({ unit: r.unit, rate_line_unit: r.rate_line_unit ?? null }))
      .map((r) => ({
      cost_item_id: r.cost_item_id,
      code: r.code,
      description: r.description,
      unit: r.unit,
      rate: r.unit_rate,
      // r.unit_rate is the RAW corpus rate in the row's own unit - it is not
      // a line-unit conversion and may never stand in for rate_line_unit.
      rate_line_unit: r.rate_line_unit ?? null,
      score: r.score,
      currency: r.currency,
      canonized: r.canonized ?? (r.score >= 0.8 && r.spec_verdict !== 'conflict'),
      spec_verdict: r.spec_verdict,
      price_as_of: r.price_as_of ?? undefined,
    })),
  );
  const rawStored = storedFromSuggestion.length > 0 ? storedFromSuggestion : liveAsStored;
  const relatedStored = rawStored.filter((c) => c.canonized || (Number(c.score) || 0) >= 0.35);
  const nonConflictStored = relatedStored.filter((c) => c.spec_verdict !== 'conflict');
  const preStored = nonConflictStored.length > 0 ? nonConflictStored : relatedStored;
  // 30% median coherence gate: canonized members must share the line unit
  // dimension and sit within ±30% of the anchor cluster rate.
  const stored = (() => {
    const foldU = _foldUnit;
    const posU = foldU(positionUnit);
    const unitChecked = preStored.map((c) => {
      if (!c.canonized) return c;
      const candU = foldU(c.unit);
      if (posU && candU && posU !== candU) {
        return { ...c, canonized: false };
      }
      if (_rowRate(c) <= 0.05 && posU === '%') {
        return { ...c, canonized: false };
      }
      return c;
    });
    return unitChecked;
  })();
  // One median law: the number comes only from the backend (book_median
  // over the verbatim-led voter list). The drawer never re-derives its own
  // median from member rows — a second implementation is how the shown
  // median and the applied price drifted apart.
  const median =
    suggestion?.median && typeof suggestion.median.median === 'number'
      ? suggestion.median
      : undefined;
  const medianMembers = stored.filter((c) => c.canonized && _rowRate(c) > 0);
  const memberCurrency = median?.currency ?? 'EUR';
  const medianRate =
    median &&
    (medianMembers.length >= 2 ||
      (median.lone && medianMembers.length >= 1))
      ? median.median
      : null;

  /* ── Evidence vectors (endpoint answered) ── voters = the only median
   * participants; candidates = closest rows the gates excluded. While the
   * endpoint has not answered (loading or failure) every block below keeps
   * the stored-suggestion rendering untouched. */
  const evMedian = evidence?.median ?? null;
  const evMedianValue = (() => {
    const raw = evMedian?.value;
    if (raw == null) return null;
    const v = Number(raw);
    return Number.isFinite(v) && v > 0 ? v : null;
  })();
  const evVoters = evidence?.voters ?? [];
  const evCandidates = evidence?.candidates ?? [];
  const evDiverged =
    Boolean(evMedian?.diverged || evMedian?.disagreeing) ||
    evMedian?.rung === 'diverged';
  // Prefer the endpoint's precedents when it answered (it already embeds the
  // stored suggestion's list), else fall back to the stored blob.
  const precedentRows: StoredPrecedent[] =
    evidence?.precedents ?? suggestion?.precedents ?? [];

  // Escape closes the drawer (same contract as PriceAnalysisPanel — the
  // listener lives on the document because the panel itself never focuses).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);

  const tabs: { id: HubTab; label: string }[] = [
    {
      id: 'candidates',
      label: t('boq.candidates.tab_candidates', { defaultValue: 'Кандидати' }),
    },
    {
      id: 'analyses',
      label: t('boq.candidates.tab_analyses', { defaultValue: 'Добави от анализни норми' }),
    },
    {
      id: 'costdb',
      label: t('boq.candidates.tab_costdb', { defaultValue: 'Избери от база данни' }),
    },
  ];

  return (
    <div className="fixed inset-0 z-50 flex justify-end" onClick={onClose}>
      {/* Backdrop */}
      <div className="absolute inset-0 bg-black/20 backdrop-blur-[2px]" />

      {/* Drawer panel */}
      <div
        role="dialog"
        aria-modal="true"
        aria-label={t('boq.candidates.title', { defaultValue: 'Кандидати за цена' })}
        className="relative w-full max-w-3xl bg-surface-elevated border-l border-border shadow-2xl
                    flex flex-col animate-slide-in-right"
        onClick={(e) => e.stopPropagation()}
      >
        {/* ── Header ─────────────────────────────────────────────────── */}
        <div className="flex items-start gap-3.5 px-5 py-4 border-b border-border shrink-0">
          <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-red-500/15 text-red-500 shrink-0">
            <ListChecks size={20} />
          </div>
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2.5 flex-wrap">
              <h2 className="text-base font-bold text-content-primary">
                {t('boq.candidates.title', { defaultValue: 'Кандидати за цена' })}
              </h2>
              {positionUnit && (
                <span className="inline-flex items-center rounded-md border border-oe-blue bg-oe-blue px-2.5 py-0.5 font-mono text-xs font-bold text-white shadow-sm">
                  {t('boq.unit', { defaultValue: 'Мярка' })}: {positionUnit}
                </span>
              )}
            </div>
            <p className="text-sm font-semibold text-content-primary leading-snug mt-1 break-words">
              <span className="font-mono font-bold text-oe-blue dark:text-blue-400">{positionOrdinal}</span>
              {positionDescription && <> — {positionDescription}</>}
              {positionUnit && (
                <span className="ml-1.5 font-mono font-bold text-oe-blue dark:text-blue-300">
                  [{positionUnit}]
                </span>
              )}
              {positionRate != null && positionRate !== '' && Number(positionRate) !== 0 && (
                <span className="ml-2 font-mono font-bold text-emerald-700 dark:text-emerald-400">
                  {Number(positionRate).toFixed(2)}
                  {positionCurrency ? ` ${positionCurrency}` : ' EUR'}
                  {positionUnit ? `/${positionUnit}` : ''}
                </span>
              )}
            </p>
          </div>
          {positionDescription && (
            <a
              href={buildWebSearchUrl(positionDescription, positionUnit)}
              target="_blank"
              rel="noreferrer"
              title={t('cost_match.websearch_hint', {
                defaultValue: 'Search the web: full line + "цена крайна евро" + unit',
              })}
              className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-sm text-content-tertiary hover:bg-surface-secondary hover:text-content-primary"
            >
              <Globe size={14} />
              {t('cost_match.websearch', { defaultValue: 'Web' })}
            </a>
          )}
          <button
            type="button"
            onClick={onClose}
            className="rounded-md p-1.5 text-content-secondary hover:bg-surface-secondary hover:text-content-primary hover:scale-110 transition-all"
            aria-label={t('common.close', { defaultValue: 'Close' })}
          >
            <X size={18} />
          </button>
        </div>

        {/* ── Tabs ───────────────────────────────────────────────────── */}
        <div className="flex gap-1.5 px-5 pt-3 pb-0 border-b border-border shrink-0" role="tablist">
          {tabs.map((tb) => (
            <button
              key={tb.id}
              type="button"
              role="tab"
              aria-selected={tab === tb.id}
              onClick={() => setTab(tb.id)}
              data-testid={`candidates-tab-${tb.id}`}
              className={`rounded-t-md px-4 py-2 text-sm font-semibold transition-all duration-150 origin-bottom ${
                tab === tb.id
                  ? 'bg-surface-secondary text-content-primary border-b-2 border-oe-blue font-bold'
                  : 'text-content-secondary hover:text-content-primary hover:bg-surface-secondary/80 hover:scale-[1.04] hover:font-bold'
              }`}
            >
              {tb.label}
            </button>
          ))}
        </div>

        {/* ── Body ───────────────────────────────────────────────────── */}
        <div className="flex-1 overflow-y-auto px-5 py-4">
          {tab === 'candidates' && (
            <div className="flex flex-col gap-4">
              {evidence === null && medianRate != null && median != null && (
                <div className="flex items-center justify-between gap-3 rounded-lg border-2 border-emerald-500/50 bg-emerald-500/15 px-4 py-3.5">
                  <div className="flex items-start gap-2.5 min-w-0 flex-1">
                    <Sigma size={20} className="text-emerald-600 dark:text-emerald-400 shrink-0 mt-0.5" />
                    <div className="min-w-0 flex-1">
                      <div className="text-lg font-bold text-emerald-800 dark:text-emerald-300 tabular-nums">
                        {median.lone
                          ? t('boq.candidates.lone_title', {
                              defaultValue: 'Наблюдавана цена {{rate}}',
                              rate: medianRate.toFixed(2),
                            })
                          : t('boq.candidates.median_title', {
                              defaultValue: 'Медиана {{rate}}',
                              rate: medianRate.toFixed(2),
                            })}
                        {positionUnit && (
                          <span className="ml-1.5 text-sm font-mono font-bold">
                            {memberCurrency}/{positionUnit}
                          </span>
                        )}
                      </div>
                      <div className="text-xs font-semibold text-content-primary mt-0.5">
                        {t('boq.candidates.median_hint', {
                          defaultValue: '{{n}} канонизирани кандидата',
                          n: medianMembers.length || (median.n_canonized ?? 0),
                        })}
                        {median.diverged
                          ? ` · ${t('boq.candidates.median_diverged', { defaultValue: 'разнороден пул - слабо доказателство' })}`
                          : ''}
                        {median.stale
                          ? ` · ${t('boq.candidates.median_stale', { defaultValue: 'стари цени' })}`
                          : ''}
                      </div>
                      <div className="mt-0.5 text-xs font-medium text-content-secondary">
                        {t('boq.candidates.median_explain', {
                          defaultValue:
                            'средна цена само на канонизираните (≥80%, спек и единица съвпадат)',
                        })}
                      </div>
                      {medianMembers.length > 0 && (
                        <div className="mt-2 flex flex-col gap-1">
                          {medianMembers.map((m) => {
                            const raw = _rowRate(m);
                            const conv = _inCurrency(raw, m.currency, median.currency);
                            const sameCur = (m.currency ?? 'EUR').toUpperCase()
                              === (median.currency ?? 'EUR').toUpperCase();
                            return (
                              <button
                                type="button"
                                key={m.code}
                                disabled={!(conv > 0)}
                                onClick={() =>
                                  onApply({
                                    ...storedToMatch(m),
                                    unit: positionUnit || m.unit || '',
                                    unit_rate: conv,
                                    currency: memberCurrency,
                                  })
                                }
                                title={`${m.code} — ${m.description ?? ''} — ${raw.toFixed(2)} ${m.currency ?? 'EUR'}\nнатиснете за прилагане на цената`}
                                className="inline-flex w-full items-center justify-between gap-2 rounded-md border border-emerald-500/40 bg-emerald-500/20 px-2.5 py-1 text-xs font-medium text-emerald-950 dark:text-emerald-100 text-left cursor-pointer hover:bg-emerald-500/35 hover:border-emerald-600/60 transition-all disabled:opacity-40 disabled:cursor-not-allowed"
                                data-testid={`candidates-apply-member-${m.code}`}
                              >
                                <span className="leading-snug break-words">{m.description || m.code}</span>
                                <span className="font-bold tabular-nums whitespace-nowrap text-sm shrink-0">
                                  {sameCur
                                    ? conv.toFixed(2)
                                    : `${raw.toFixed(2)} ${m.currency ?? ''} → ${conv.toFixed(2)}`}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() =>
                      onApply({
                        cost_item_id: '',
                        code: `MEDIAN×${median.n_canonized ?? 0}`,
                        description: t('boq.candidates.median_desc', {
                          defaultValue: 'Медиана на канонизираните кандидати',
                        }),
                        unit: positionUnit,
                        unit_rate: medianRate,
                        currency: median.currency ?? stored[0]?.currency ?? 'EUR',
                        score: 1,
                        source: 'market_median',
                      })
                    }
                    data-testid="candidates-apply-median"
                    className="shrink-0 rounded-md bg-emerald-600 px-4 py-2 text-sm font-bold text-white shadow-sm hover:bg-emerald-500 hover:scale-105 transition-all"
                  >
                    {t('boq.candidates.apply_median', { defaultValue: 'Приложи медиана' })}
                  </button>
                </div>
              )}

              {/* ── Evidence voters — every gate-admitted row is one real
                  bid and is ALWAYS listed; the observed median banner and
                  its apply button appear only when a median exists. ── */}
              {evidence !== null && evVoters.length > 0 && (
                <div className="flex items-center justify-between gap-3 rounded-lg border-2 border-emerald-500/50 bg-emerald-500/15 px-4 py-3.5">
                  <div className="flex items-start gap-2.5 min-w-0 flex-1">
                    <Sigma size={20} className="text-emerald-600 dark:text-emerald-400 shrink-0 mt-0.5" />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        {evMedianValue != null ? (
                          <div className="text-lg font-bold text-emerald-800 dark:text-emerald-300 tabular-nums">
                            {t('boq.candidates.median_title', {
                              defaultValue: 'Медиана {{rate}}',
                              rate: evMedianValue.toFixed(2),
                            })}
                            {positionUnit && (
                              <span className="ml-1.5 text-sm font-mono font-bold">
                                {evMedian?.currency ?? 'EUR'}/{positionUnit}
                              </span>
                            )}
                          </div>
                        ) : (
                          <div className="text-sm font-bold text-emerald-800 dark:text-emerald-300">
                            {t('boq.candidates.voters_only_title', {
                              defaultValue: 'Наблюдавани оферти ({{n}})',
                              n: evVoters.length,
                            })}
                          </div>
                        )}
                        <span
                          title={t('boq.candidates.median_info_tip', {
                            defaultValue:
                              'Медианата е средната наблюдавана цена от {{n}} реални оферти за същата дейност, свалени от ЦАИС/ЕОП. Това НЕ е средноаритметична — взима се реално подадена цена. Всеки ред по-долу е една реална оферта — посочете за да видите кой, кога и от кой търг.',
                            n: evMedian?.n_voters ?? evVoters.length,
                          })}
                          className="inline-flex shrink-0 cursor-help text-emerald-700 dark:text-emerald-300"
                        >
                          <Info size={14} />
                        </span>
                      </div>
                      {evMedian?.basis_bg && (
                        <div className="text-xs font-semibold text-content-primary mt-0.5">
                          {evMedian.basis_bg}
                        </div>
                      )}
                      {evDiverged && (
                        <div className="mt-1 inline-flex rounded bg-amber-500/25 px-1.5 py-0.5 text-xs font-bold text-amber-800 dark:text-amber-300">
                          {t('boq.candidates.median_diverged', {
                            defaultValue: '⚠ цените се различават значително — проверете',
                          })}
                        </div>
                      )}
                      {evVoters.length > 0 && (
                        <div className="mt-2 flex flex-col gap-1">
                          {evVoters.map((v, i) => {
                            const vRate = Number(v.rate) || 0;
                            return (
                              <button
                                type="button"
                                key={`${v.code}-${i}`}
                                disabled={!(vRate > 0)}
                                onClick={() => onApply(evidenceToMatch(v, vRate))}
                                title={`${v.code}\n${_provenanceTooltip(v.provenance)}${
                                  (v.echoes ?? 0) > 0
                                    ? `\n×${(v.echoes ?? 0) + 1} идентични реда (${(v.also_codes ?? []).join(', ')})`
                                    : ''
                                }${v.voted === false ? '\nприет от портите · не участва в медианата' : ''}${
                                  vRate > 0 ? '\nнатиснете за прилагане на цената' : ''
                                }`}
                                className={`inline-flex w-full items-center justify-between gap-2 rounded-md border px-2.5 py-1 text-xs font-medium text-left transition-all ${
                                  v.voted === false
                                    ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-950/70 dark:text-emerald-100/70'
                                    : 'border-emerald-500/40 bg-emerald-500/20 text-emerald-950 dark:text-emerald-100'
                                } ${vRate > 0 ? 'cursor-pointer hover:bg-emerald-500/35 hover:border-emerald-600/60' : 'opacity-60 cursor-not-allowed'}`}
                                data-testid={`candidates-apply-voter-${i}`}
                              >
                                <span className="leading-snug break-words">
                                  {v.description || v.code}
                                  {(v.echoes ?? 0) > 0 && (
                                    <span className="ml-1 rounded bg-emerald-600/50 px-1 py-0.5 text-[10px] font-bold text-white">
                                      ×{(v.echoes ?? 0) + 1}
                                    </span>
                                  )}
                                </span>
                                <span className="font-bold tabular-nums whitespace-nowrap text-sm shrink-0">
                                  {vRate > 0 ? vRate.toFixed(2) : '—'}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  </div>
                  {evMedianValue != null && (
                    <button
                      type="button"
                      onClick={() =>
                        onApply({
                          cost_item_id: '',
                          code: `MEDIAN×${evMedian?.n_voters ?? evVoters.length}`,
                          description: t('boq.candidates.median_desc_evidence', {
                            defaultValue: 'Медиана на реалните оферти (ЦАИС/ЕОП)',
                          }),
                          unit: positionUnit,
                          unit_rate: evMedianValue,
                          currency: evMedian?.currency ?? 'EUR',
                          score: 1,
                          source: 'market_median',
                        })
                      }
                      data-testid="candidates-apply-median"
                      className="shrink-0 rounded-md bg-emerald-600 px-4 py-2 text-sm font-bold text-white shadow-sm hover:bg-emerald-500 hover:scale-105 transition-all"
                    >
                      {t('boq.candidates.apply_median', { defaultValue: 'Приложи медиана' })}
                    </button>
                  )}
                </div>
              )}

              {/* ── Native fuzzy bests — the norm-book lane and the
                  precedent lane each pick ONE answer for the same line,
                  listed beside the matcher's median. same_work collapses
                  the two rows when both engines named the same шифър. ── */}
              {evidence?.fuzzy && (evidence.fuzzy.norm || evidence.fuzzy.precedent) && (
                <div className="flex flex-col gap-2 rounded-lg border-2 border-indigo-500/40 bg-indigo-500/10 px-4 py-3" data-testid="candidates-fuzzy-best">
                  <div className="text-xs font-bold uppercase tracking-wide text-indigo-800 dark:text-indigo-300">
                    {t('boq.candidates.fuzzy_title', { defaultValue: 'Намерено от fuzzy търсачката' })}
                  </div>
                  {evidence.fuzzy.same_work && evidence.fuzzy.norm ? (
                    <div className="inline-flex w-full items-center justify-between gap-2 rounded-md border border-indigo-500/40 bg-indigo-500/20 px-2.5 py-1 text-xs font-medium">
                      <span className="leading-snug break-words">
                        <span className="font-mono font-bold">{evidence.fuzzy.norm.jifwr}</span>
                        {' — '}{evidence.fuzzy.norm.name}
                        <span className="ml-1 inline-block align-middle">
                          <RecipeExpander
                            recipe={evidence.fuzzy.norm.recipe ?? evidence.fuzzy.precedent?.recipe}
                            accent="indigo"
                          />
                        </span>
                      </span>
                      <span className="flex shrink-0 items-center gap-1.5 font-bold tabular-nums">
                        {(evidence.fuzzy.norm.analysis_total ?? evidence.fuzzy.norm.total ?? evidence.fuzzy.precedent?.total) != null && (
                          <span>
                            {Number(evidence.fuzzy.norm.analysis_total ?? evidence.fuzzy.norm.total ?? evidence.fuzzy.precedent?.total).toFixed(2)}
                          </span>
                        )}
                        {evidence.fuzzy.norm.score != null ? `${Math.round(evidence.fuzzy.norm.score * 100)}%` : ''}
                        {onApplyAnalysis && (
                          <button
                            type="button"
                            className="rounded bg-indigo-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-indigo-500"
                            onClick={() =>
                              onApplyAnalysis(
                                evidence.fuzzy?.precedent?.applyable && evidence.fuzzy.precedent.id
                                  ? { precedent_id: evidence.fuzzy.precedent.id }
                                  : { jifwr: evidence.fuzzy?.norm?.jifwr },
                              )
                            }
                            data-testid="candidates-apply-fuzzy-samework"
                            title="Приложи като анализ на позицията (състав + цена)"
                          >
                            {t('boq.candidates.apply_analysis', { defaultValue: 'Приложи анализ' })}
                          </button>
                        )}
                      </span>
                    </div>
                  ) : (
                    <>
                      {evidence.fuzzy.norm && (
                        <div
                          className="inline-flex w-full items-center justify-between gap-2 rounded-md border border-indigo-500/40 bg-indigo-500/20 px-2.5 py-1 text-xs font-medium"
                          title={evidence.fuzzy.norm.book_name ?? ''}
                        >
                          <span className="leading-snug break-words">
                            <span className="mr-1 rounded bg-indigo-600/80 px-1 py-0.5 text-[10px] font-bold text-white">
                              {t('boq.candidates.fuzzy_norm_badge', { defaultValue: 'норма' })}
                            </span>
                            <span className="font-mono font-bold">{evidence.fuzzy.norm.jifwr}</span>
                            {' — '}{evidence.fuzzy.norm.name}
                            <span className="ml-1 inline-block align-middle">
                              <RecipeExpander recipe={evidence.fuzzy.norm.recipe} accent="indigo" />
                            </span>
                          </span>
                          <span className="flex shrink-0 items-center gap-1.5 font-bold tabular-nums">
                            {(evidence.fuzzy.norm.analysis_total ?? evidence.fuzzy.norm.total) != null && (
                              <span>{Number(evidence.fuzzy.norm.analysis_total ?? evidence.fuzzy.norm.total).toFixed(2)}</span>
                            )}
                            {evidence.fuzzy.norm.score != null ? `${Math.round(evidence.fuzzy.norm.score * 100)}%` : ''}
                            {onApplyAnalysis && evidence.fuzzy.norm.jifwr && (
                              <button
                                type="button"
                                className="rounded bg-indigo-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-indigo-500"
                                onClick={() =>
                                  onApplyAnalysis({ jifwr: evidence.fuzzy?.norm?.jifwr })
                                }
                                data-testid="candidates-apply-fuzzy-norm"
                                title="Приложи нормата като анализ на позицията (състав + цена)"
                              >
                                {t('boq.candidates.apply_analysis', { defaultValue: 'Приложи анализ' })}
                              </button>
                            )}
                          </span>
                        </div>
                      )}
                      {evidence.fuzzy.precedent && (
                        <div
                          className="inline-flex w-full items-center justify-between gap-2 rounded-md border border-indigo-500/40 bg-indigo-500/20 px-2.5 py-1 text-xs font-medium"
                          title={evidence.fuzzy.precedent.name ?? ''}
                        >
                          <span className="leading-snug break-words">
                            <span className="mr-1 rounded bg-indigo-600/80 px-1 py-0.5 text-[10px] font-bold text-white">
                              {t('boq.candidates.fuzzy_prec_badge', { defaultValue: 'анализ' })}
                            </span>
                            {evidence.fuzzy.precedent.name}
                            {(evidence.fuzzy.precedent.date || evidence.fuzzy.precedent.source_label || evidence.fuzzy.precedent.source_doc) && (
                              <span className="ml-1 text-[10px] font-normal text-content-secondary">
                                {[
                                  evidence.fuzzy.precedent.source_label,
                                  evidence.fuzzy.precedent.date,
                                ]
                                  .filter(Boolean)
                                  .join(' · ')}
                              </span>
                            )}
                            <span className="ml-1 inline-block align-middle">
                              <RecipeExpander recipe={evidence.fuzzy.precedent.recipe} accent="indigo" />
                            </span>
                          </span>
                          <span className="flex shrink-0 items-center gap-1.5 font-bold tabular-nums">
                            {evidence.fuzzy.precedent.divergent &&
                            evidence.fuzzy.precedent.recipe_total != null &&
                            evidence.fuzzy.precedent.total != null ? (
                              /* The анализ carries two honest prices that
                                 disagree >2x: what the bidder charged and
                                 what the recipe sums to. Show both - the
                                 apply gate asks which lands. */
                              <span
                                className="text-amber-700 dark:text-amber-300"
                                title={t('boq.candidates.precedent_divergence_hint', {
                                  defaultValue:
                                    'Анализът носи две цени: оферираната и сумата на рецептата. При прилагане ще бъдете попитани коя да влезе.',
                                })}
                                data-testid="candidates-fuzzy-divergent"
                              >
                                {t('boq.candidates.precedent_bid', { defaultValue: 'оферта' })}{' '}
                                {Number(evidence.fuzzy.precedent.total).toFixed(2)}
                                {' · '}
                                {t('boq.candidates.precedent_recipe', { defaultValue: 'рецепта' })}{' '}
                                {Number(evidence.fuzzy.precedent.recipe_total).toFixed(2)}
                              </span>
                            ) : (
                              evidence.fuzzy.precedent.total != null && (
                                <span>{Number(evidence.fuzzy.precedent.total).toFixed(2)}</span>
                              )
                            )}
                            {(evidence.fuzzy.precedent.spec_conflicts?.length ?? 0) > 0 && (
                              <span
                                className="cursor-help text-amber-600 dark:text-amber-400"
                                title={t('boq.candidates.spec_conflict_hint', {
                                  defaultValue: 'Конфликт на спецификация',
                                }) + ': ' + (evidence.fuzzy.precedent.spec_conflicts ?? []).join(', ')}
                                data-testid="candidates-fuzzy-spec-conflict"
                              >
                                ⚠
                              </span>
                            )}
                            {evidence.fuzzy.precedent.score != null ? `${Math.round(evidence.fuzzy.precedent.score * 100)}%` : ''}
                            {evidence.fuzzy.precedent.applyable &&
                              (onApplyAnalysis && evidence.fuzzy.precedent.id ? (
                                <button
                                  type="button"
                                  className="rounded bg-indigo-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-indigo-500"
                                  onClick={() =>
                                    onApplyAnalysis({
                                      precedent_id: evidence.fuzzy?.precedent?.id ?? undefined,
                                    })
                                  }
                                  data-testid="candidates-apply-fuzzy-precedent"
                                  title="Приложи анализа като състав на позицията (ресурси + цена)"
                                >
                                  {t('boq.candidates.apply_analysis', { defaultValue: 'Приложи анализ' })}
                                </button>
                              ) : (
                                <button
                                  type="button"
                                  className="rounded bg-indigo-600 px-1.5 py-0.5 text-[10px] font-bold text-white hover:bg-indigo-500"
                                  onClick={() =>
                                    onApply(
                                      precedentToMatch(
                                        {
                                          id: evidence.fuzzy?.precedent?.id,
                                          name: evidence.fuzzy?.precedent?.name,
                                          unit: evidence.fuzzy?.precedent?.unit,
                                          score: evidence.fuzzy?.precedent?.score,
                                          source_doc: evidence.fuzzy?.precedent?.source_doc,
                                        } as StoredPrecedent,
                                        Number(evidence.fuzzy?.precedent?.total),
                                      ),
                                    )
                                  }
                                  data-testid="candidates-apply-fuzzy-precedent"
                                >
                                  {t('boq.candidates.apply', { defaultValue: 'Приложи' })}
                                </button>
                              ))}
                          </span>
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}

              {precedentRows.length > 0 && (
                <div className="flex flex-col gap-2">
                  <div className="text-xs font-bold uppercase tracking-wide text-content-primary">
                    {t('boq.candidates.precedents_title', {
                      defaultValue: 'Прецеденти — анализи от спечелени търгове ({{n}})',
                      n: precedentRows.length,
                    })}
                  </div>
                  {precedentRows.map((p, i) => {
                    const pRate = precedentApplyRate(p, positionUnit);
                    const applyable = pRate > 0;
                    return (
                    <div
                      key={p.id ?? `prec-${i}`}
                      className={
                        applyable
                          ? "flex items-center gap-3 rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3.5 py-2.5 hover:border-emerald-500 transition-all"
                          : "flex items-center gap-3 rounded-lg border border-border bg-surface-secondary/40 px-3.5 py-2.5 opacity-70"
                      }
                    >
                      <div className="flex-1 min-w-0">
                        <div
                          className="text-sm font-semibold text-content-primary leading-snug break-words"
                          title={`${p.name ?? ''}${p.source_doc ? `\n${p.source_doc}` : ''}`}
                        >
                          {p.name}
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-2 text-xs font-medium text-content-secondary">
                          <span className="font-bold tabular-nums text-content-primary">
                            {Number(p.score ?? 0) > 0
                              ? `${Math.round(Number(p.score) * 100)}%`
                              : ''}
                          </span>
                          <span className="rounded bg-emerald-500/25 px-1.5 py-0.5 font-bold text-emerald-800 dark:text-emerald-300">
                            {t('boq.candidates.precedent_badge', { defaultValue: 'прецедент' })}
                          </span>
                          {p.unit_compatible === false && (
                            <span className="rounded bg-amber-500/25 px-1.5 py-0.5 font-bold text-amber-800 dark:text-amber-300">
                              {t('boq.candidates.unit_mismatch', { defaultValue: '⚠ единица' })}
                            </span>
                          )}
                          {!applyable && (
                            <span className="rounded bg-red-500/20 px-1.5 py-0.5 font-bold text-red-700 dark:text-red-300">
                              {t('boq.candidates.no_applyable_rate', {
                                defaultValue: 'без приложима цена',
                              })}
                            </span>
                          )}
                          <RecipeExpander recipe={p.recipe} accent="emerald" />
                          {(p.source_label || p.date) && (
                            <span className="truncate max-w-56 font-medium">
                              {[p.source_label, p.date].filter(Boolean).join(' · ')}
                            </span>
                          )}
                        </div>
                      </div>
                      {applyable && (
                        <>
                          <div className="text-right shrink-0">
                            {onApplyAnalysis && p.id ? (
                              /* Analysis apply recomputes rates server-side -
                                 the editable box would lie about what writes. */
                              <div className="text-base font-bold tabular-nums text-content-primary">
                                {pRate.toFixed(2)}
                                <div className="text-xs font-semibold text-content-secondary mt-0.5">
                                  EUR/{positionUnit || p.unit}
                                </div>
                              </div>
                            ) : (
                              <input
                                type="number"
                                step="0.01"
                                min="0"
                                value={editedRates[`p${i}`] ?? pRate.toFixed(2)}
                                onChange={(e) =>
                                  setEditedRates((m) => ({ ...m, [`p${i}`]: e.target.value }))
                                }
                                className="w-28 rounded border border-border bg-surface-primary px-2 py-1 text-right text-base font-bold tabular-nums text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue"
                                data-testid={`candidates-precedent-rate-${i}`}
                              />
                            )}
                            {!(onApplyAnalysis && p.id) && (
                              <div className="text-xs font-semibold text-content-secondary mt-0.5">
                                EUR/{positionUnit || p.unit}
                              </div>
                            )}
                          </div>
                          {onApplyAnalysis && p.id ? (
                            <button
                              type="button"
                              onClick={() => onApplyAnalysis({ precedent_id: p.id })}
                              data-testid={`candidates-apply-precedent-${i}`}
                              title="Приложи анализа като състав на позицията (ресурси + цена)"
                              className="shrink-0 rounded-md bg-oe-blue px-3.5 py-1.5 text-xs font-bold text-white hover:bg-oe-blue-hover hover:scale-105 transition-all"
                            >
                              {t('boq.candidates.apply_analysis', { defaultValue: 'Приложи анализ' })}
                            </button>
                          ) : (
                            <button
                              type="button"
                              onClick={() => {
                                const v = Number(editedRates[`p${i}`]);
                                onApply(
                                  Number.isFinite(v) && v > 0
                                    ? { ...precedentToMatch(p, v), unit_rate: v }
                                    : precedentToMatch(p, pRate),
                                );
                              }}
                              data-testid={`candidates-apply-precedent-${i}`}
                              className="shrink-0 rounded-md bg-oe-blue px-3.5 py-1.5 text-xs font-bold text-white hover:bg-oe-blue-hover hover:scale-105 transition-all"
                            >
                              {t('common.apply', { defaultValue: 'Приложи' })}
                            </button>
                          )}
                        </>
                      )}
                    </div>
                    );
                  })}
                </div>
              )}

              {evidence === null && stored.length > 0 && (
                <div className="flex flex-col gap-2">
                  <div className="text-xs font-bold uppercase tracking-wide text-content-primary">
                    {t('boq.candidates.stored_title', {
                      defaultValue: 'Намерени кандидати ({{n}})',
                      n: stored.length,
                    })}
                  </div>
                  {stored.map((c, i) => (
                    <div
                      key={`${c.code}-${i}`}
                      className="flex items-center gap-3 rounded-lg border border-border bg-surface-secondary/70 px-3.5 py-2.5 hover:border-oe-blue hover:bg-surface-secondary transition-all"
                    >
                      <div className="flex-1 min-w-0">
                        <div className="text-sm font-semibold text-content-primary leading-snug break-words" title={`${c.code}\n${c.description}${c.unit ? `\n[${c.unit}]` : ''}`}>
                          {c.description || c.code}
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-2 text-xs font-medium text-content-secondary">
                          <span className="font-bold tabular-nums text-content-primary">
                            {Number(c.score ?? 0) > 0
                              ? `${Math.round(Number(c.score) * 100)}%`
                              : ''}
                          </span>
                          {c.canonized && (
                            <span className="rounded bg-emerald-500/25 px-1.5 py-0.5 font-bold text-emerald-800 dark:text-emerald-300">
                              {t('boq.candidates.canon_badge', { defaultValue: 'канон' })}
                            </span>
                          )}
                          {c.spec_verdict === 'conflict' && (
                            <span className="rounded bg-amber-500/25 px-1.5 py-0.5 font-bold text-amber-800 dark:text-amber-300">
                              {t('boq.candidates.spec_conflict', { defaultValue: '⚠ спец' })}
                            </span>
                          )}
                          {c.price_as_of && (
                            <span className="font-medium">{String(c.price_as_of).slice(0, 10)}</span>
                          )}
                        </div>
                      </div>
                      <div className="text-right shrink-0">
                        <input
                          type="number"
                          step="0.01"
                          min="0"
                          value={editedRates[i] ?? _rowRate(c).toFixed(2)}
                          onChange={(e) =>
                            setEditedRates((m) => ({ ...m, [i]: e.target.value }))
                          }
                          className="w-28 rounded border border-border bg-surface-primary px-2 py-1 text-right text-base font-bold tabular-nums text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue"
                          title={t('boq.candidates.edit_rate', {
                            defaultValue: 'Коригирай цената преди прилагане',
                          })}
                          data-testid={`candidates-rate-${i}`}
                        />
                        <div className="text-xs font-semibold text-content-secondary mt-0.5">
                          {c.currency ?? 'EUR'}/{positionUnit || c.unit}
                        </div>
                      </div>
                      <button
                        type="button"
                        disabled={!(_rowRate(c) > 0)}
                        onClick={() => {
                          const v = Number(editedRates[i]);
                          onApply(
                            Number.isFinite(v) && v > 0
                              ? { ...storedToMatch(c), unit_rate: v }
                              : storedToMatch(c),
                          );
                        }}
                        data-testid={`candidates-apply-stored-${i}`}
                        className="shrink-0 rounded-md bg-oe-blue px-3.5 py-1.5 text-xs font-bold text-white hover:bg-oe-blue-hover hover:scale-105 transition-all disabled:opacity-40 disabled:hover:scale-100 disabled:cursor-not-allowed"
                      >
                        {t('common.apply', { defaultValue: 'Приложи' })}
                      </button>
                    </div>
                  ))}
                </div>
              )}

              {/* ── Evidence candidates — closest rows the gates EXCLUDED.
                  The veto chip is the point: it names WHY the row does not
                  vote. Applying one is the operator's hand-pick. ── */}
              {evidence !== null && evCandidates.length > 0 && (
                <div className="flex flex-col gap-2">
                  <div className="flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-content-primary">
                    <span>
                      {t('boq.candidates.stored_title', {
                        defaultValue: 'Намерени кандидати ({{n}})',
                        n: evCandidates.length,
                      })}
                    </span>
                    <span
                      title={t('boq.candidates.evidence_candidates_tip', {
                        defaultValue:
                          'Това са най-близките неидентични цени — подобна, но различна работа. Не участват в медианата. Приложете ръчно само ако съвпадението е коректно.',
                      })}
                      className="inline-flex shrink-0 cursor-help normal-case text-content-secondary"
                    >
                      <Info size={13} />
                    </span>
                  </div>
                  {evCandidates.map((c, i) => {
                    const cRate = Number(c.rate) || 0;
                    return (
                      <div
                        key={`${c.code}-${i}`}
                        className="flex items-center gap-3 rounded-lg border border-border bg-surface-secondary/70 px-3.5 py-2.5 hover:border-oe-blue hover:bg-surface-secondary transition-all"
                      >
                        <div className="flex-1 min-w-0">
                          <div
                            className="text-sm font-semibold text-content-primary leading-snug break-words"
                            title={`${c.code}\n${c.description ?? ''}${c.unit ? `\n[${c.unit}]` : ''}\n${_provenanceTooltip(c.provenance)}`}
                          >
                            {c.description || c.code}
                          </div>
                          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs font-medium text-content-secondary">
                            <span className="font-bold tabular-nums text-content-primary">
                              {Number(c.score ?? 0) > 0
                                ? `${Math.round(Number(c.score) * 100)}%`
                                : ''}
                            </span>
                            {c.veto_bg && (
                              <span
                                className="rounded bg-amber-500/25 px-1.5 py-0.5 font-bold text-amber-800 dark:text-amber-300"
                                title={c.veto ?? undefined}
                              >
                                {c.veto_bg}
                              </span>
                            )}
                            {(c.echoes ?? 0) > 0 && (
                              <span
                                className="rounded bg-surface-secondary px-1.5 py-0.5 font-bold text-content-secondary"
                                title={`${(c.also_codes ?? []).join(', ')}${c.rate_min != null && c.rate_max != null ? `\nприети оферти: ${c.rate_min.toFixed(2)}–${c.rate_max.toFixed(2)} EUR` : ''}`}
                              >
                                ×{(c.echoes ?? 0) + 1}
                              </span>
                            )}
                            {c.rate_min != null && c.rate_max != null && (
                              <span className="font-medium tabular-nums">
                                {c.rate_min.toFixed(2)}–{c.rate_max.toFixed(2)}
                              </span>
                            )}
                            <RecipeExpander materials={c.materials} />
                            {c.provenance?.source_label && (
                              <span className="truncate max-w-48 font-medium" title={c.provenance.source_label}>
                                {c.provenance.source_label}
                              </span>
                            )}
                            {c.provenance?.date && (
                              <span className="font-medium">{c.provenance.date.slice(0, 10)}</span>
                            )}
                          </div>
                        </div>
                        <div className="text-right shrink-0">
                          <input
                            type="number"
                            step="0.01"
                            min="0"
                            value={editedRates[`ev${i}`] ?? (cRate > 0 ? cRate.toFixed(2) : '')}
                            onChange={(e) =>
                              setEditedRates((m) => ({ ...m, [`ev${i}`]: e.target.value }))
                            }
                            className="w-28 rounded border border-border bg-surface-primary px-2 py-1 text-right text-base font-bold tabular-nums text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue"
                            title={t('boq.candidates.edit_rate', {
                              defaultValue: 'Коригирай цената преди прилагане',
                            })}
                            data-testid={`candidates-rate-ev-${i}`}
                          />
                          <div className="text-xs font-semibold text-content-secondary mt-0.5">
                            {c.currency ?? 'EUR'}/{c.unit || positionUnit}
                          </div>
                        </div>
                        <button
                          type="button"
                          disabled={!(cRate > 0)}
                          onClick={() => {
                            const v = Number(editedRates[`ev${i}`]);
                            onApply(
                              Number.isFinite(v) && v > 0
                                ? { ...evidenceToMatch(c, cRate), unit_rate: v }
                                : evidenceToMatch(c, cRate),
                            );
                          }}
                          data-testid={`candidates-apply-ev-${i}`}
                          className="shrink-0 rounded-md bg-oe-blue px-3.5 py-1.5 text-xs font-bold text-white hover:bg-oe-blue-hover hover:scale-105 transition-all disabled:opacity-40 disabled:hover:scale-100 disabled:cursor-not-allowed"
                        >
                          {t('common.apply', { defaultValue: 'Приложи' })}
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}

              <div>
                <div className="text-xs font-bold uppercase tracking-wide text-content-primary mb-2">
                  {t('boq.candidates.live_title', { defaultValue: 'Ново търсене' })}
                </div>
                <CwicrMatchPanel
                  key={positionId}
                  initialQuery={positionDescription}
                  unitHint={positionUnit}
                  initialTopK={10}
                  onApply={onApply}
                  onResults={setLiveResults}
                  autoRun={storedFromSuggestion.length === 0}
                  className="candidates-hub-panel"
                />
              </div>
            </div>
          )}

          {tab === 'analyses' && (
            <div className="flex flex-col items-center gap-4 py-10 text-center">
              <div className="flex h-11 w-11 items-center justify-center rounded-lg bg-amber-500/10 text-amber-600">
                <Calculator size={20} />
              </div>
              <div className="max-w-sm">
                <h3 className="text-sm font-semibold text-content-primary">
                  {t('boq.candidates.analyses_title', { defaultValue: 'Анализ на цена' })}
                </h3>
                <p className="mt-1 text-xs text-content-tertiary">
                  {t('boq.candidates.analyses_hint', {
                    defaultValue:
                      'Build the rate from analytical norms (себестойност): recipe resources priced from the corpus.',
                  })}
                </p>
              </div>
              <button
                type="button"
                onClick={onOpenPriceAnalysis}
                data-testid="candidates-open-price-analysis"
                className="rounded-md bg-oe-blue px-4 py-2 text-xs font-semibold text-white hover:bg-oe-blue/90 transition-colors"
              >
                {t('boq.candidates.open_analyses', { defaultValue: 'Отвори анализ на цена' })}
              </button>
            </div>
          )}

          {tab === 'costdb' && (
            <div className="flex flex-col items-center gap-4 py-10 text-center">
              <div className="flex h-11 w-11 items-center justify-center rounded-lg bg-oe-blue/10 text-oe-blue">
                <Database size={20} />
              </div>
              <div className="max-w-sm">
                <h3 className="text-sm font-semibold text-content-primary">
                  {t('boq.candidates.costdb_title', { defaultValue: 'База данни' })}
                </h3>
                <p className="mt-1 text-xs text-content-tertiary">
                  {t('boq.candidates.costdb_hint', {
                    defaultValue:
                      'Search the cost database directly and add catalog resources to this line.',
                  })}
                </p>
              </div>
              <button
                type="button"
                onClick={onOpenCostDb}
                data-testid="candidates-open-costdb"
                className="rounded-md bg-oe-blue px-4 py-2 text-xs font-semibold text-white hover:bg-oe-blue/90 transition-colors"
              >
                {t('boq.candidates.open_costdb', { defaultValue: 'Отвори база данни' })}
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
