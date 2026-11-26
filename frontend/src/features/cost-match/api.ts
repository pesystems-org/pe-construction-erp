// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * API helpers for the Cost Match module.
 *
 * Backed by /api/v1/cost-match/ — see
 * backend/app/modules/cost_match/router.py
 *
 * Money, quantities and confidence arrive as plain-decimal **strings**. The
 * backend is explicit about why (schemas.py): a unit rate crossing the wire as
 * a JSON number loses precision in every JavaScript client, and a confidence
 * that becomes a float turns a "0.75" boundary into 0.7499999999999999 in a
 * client-side comparison. They stay strings here and are parsed only where one
 * is compared, in costMatchStatus.ts.
 *
 * Enum-shaped response fields are typed `string`, not a union. The backend
 * declares them as bare `str` so a reader never crashes on a value a later
 * version writes; the unions below type what may be *sent*. Narrowing an
 * arriving value is `resultTier` / `decisionStateOf`'s job.
 *
 * The last two calls read the *costs* module rather than this one. They are
 * here rather than imported from `features/costs` because an override target
 * has to be scoped to the exact base the run is pinned to — cost_source plus
 * region plus catalog_id — and `GET /v1/costs/` is the only endpoint that
 * accepts all three together.
 */

import { apiDelete, apiGet, apiPatch, apiPost } from '@/shared/lib/api';

/* ── Types ─────────────────────────────────────────────────────────────── */

/** Tier filter accepted by the results endpoint. Mirrors models.TIERS. */
export type TierFilter = 'exact' | 'high_confidence' | 'needs_review' | 'unmatched';

/** Decision-state filter accepted by the results endpoint. */
export type DecisionStateFilter = 'pending' | 'confirmed' | 'overridden' | 'rejected' | 'manual';

/** What a person may rule. `pending` is a state, never a ruling. */
export type DecisionKind = 'confirmed' | 'overridden' | 'rejected' | 'manual';

/** Run status. `closed` refuses further rulings until it is re-opened. */
export type RunStatus = 'matched' | 'closed';

/**
 * The cap the backend puts on one submission (schemas.MAX_BATCH_LINES).
 *
 * Past it a paste stops being a review queue and becomes a data migration. A
 * request carrying more is rejected whole, so the composer caps and says so
 * rather than letting 501 lines fail as one 422.
 */
export const MAX_BATCH_LINES = 500;

/**
 * One free-text line from the foreign bill.
 *
 * `description` may be blank on purpose: a pasted bill really does contain
 * header-only and empty rows, and dropping them here would hide them from both
 * the reviewer and the `cost_match.source_description_present` rule that exists
 * to report them.
 */
export interface MatchLineInput {
  description: string;
  unit?: string;
  /** Decimal string, or null when the bill carried no readable quantity. */
  quantity?: string | null;
  /** The subcontractor's own item code, when their bill carried one. */
  source_ref?: string;
}

export interface MatchRunCreateBody {
  project_id: string;
  name?: string;
  source_label?: string;
  /** Language the descriptions are scored in. Not the reader's language. */
  source_locale?: string;
  cost_source?: string;
  region?: string | null;
  catalog_id?: string | null;
  candidate_limit?: number;
  notes?: string | null;
  lines: MatchLineInput[];
}

/** Only the reviewer-editable metadata. The pinned base is not patchable. */
export interface MatchRunUpdateBody {
  name?: string;
  source_label?: string;
  status?: RunStatus;
  notes?: string | null;
}

/**
 * Aggregated state of one run.
 *
 * Computed from the results in SQL on every read and never stored, so a badge
 * here cannot disagree with the queue it describes. `queue_length` is the
 * pending half of the two tiers where the machine is explicitly not claiming an
 * answer.
 */
export interface MatchRunCounts {
  total: number;
  exact: number;
  high_confidence: number;
  needs_review: number;
  unmatched: number;
  pending: number;
  confirmed: number;
  overridden: number;
  rejected: number;
  manual: number;
  queue_length: number;
}

export interface MatchRun {
  id: string;
  project_id: string;
  name: string;
  source_label: string;
  source_locale: string;
  cost_source: string;
  region: string | null;
  catalog_id: string | null;
  status: string;
  /** How many lines were submitted. Immutable, unlike every count above. */
  item_count: number;
  candidate_limit: number;
  created_by: string | null;
  tenant_id: string | null;
  notes: string | null;
  counts: MatchRunCounts;
  created_at: string;
  updated_at: string;
}

/**
 * A runner-up cost item kept on the result so an override is a pick.
 *
 * `band` is the matcher's own traffic light for this candidate, already
 * resolved server-side. Render it; do not re-threshold `confidence`.
 */
export interface MatchCandidate {
  cost_item_id: string | null;
  code: string;
  description: string;
  unit: string;
  rate: string | null;
  currency: string;
  confidence: string;
  band: string;
  reason_codes: string[];
  /**
   * Canonical tokens that bridged the line and this candidate — the
   * evidence the reviewer's ruling teaches from. Optional because results
   * stored before token evidence was persisted carry no overlay.
   */
  matched_tokens?: string[];
  /** Line tokens this candidate never answered. */
  unmatched_tokens?: string[];
  /** True when this row contributed its rate to a pooled median. */
  in_pool?: boolean;
  /**
   * The candidate's text up to its first clause comma equals the line's
   * own head — the same work phrase, tail inclusions stripped. Surfaced
   * first in the review list; ordering signal only, not extra confidence.
   */
  head_match?: boolean;
  /** Role-by-role word bridges the reviewer judges before confirming. */
  semantic_links?: SemanticLink[];
}

/** One role-paired word bridge between the line and a quotation. */
export interface SemanticLink {
  id: string;
  role: string;
  label: string;
  query: string;
  candidate: string;
}

/** The reviewer's verdict on one link, sent with the decision. */
export interface SemanticChoice {
  link_id: string;
  verdict: 'same' | 'different';
  cost_item_id?: string | null;
}

/** One ruling from the append-only history of a result. */
export interface MatchDecision {
  id: string;
  result_id: string;
  run_id: string;
  /** Per-result counter assigned by the service. The ordering to trust. */
  seq: number;
  decision: string;
  /** What the machine was showing when the person ruled, frozen here. */
  tier_at_decision: string;
  confidence_at_decision: string;
  decided_cost_item_id: string | null;
  decided_code: string;
  decided_description: string;
  decided_unit: string;
  decided_rate: string | null;
  decided_currency: string;
  decided_by: string | null;
  note: string | null;
  created_at: string;
}

export interface MatchResult {
  id: string;
  run_id: string;
  project_id: string;
  line_no: number;
  /** Which bill line the result rules on, when the run carried one — the
   *  reviewer maps a queue row back to the grid through the ordinal. */
  position_id?: string | null;
  position_ordinal?: string | null;
  source_ref: string;
  source_description: string;
  source_unit: string;
  source_quantity: string | null;
  /** The automatic pass. Never moves after the run. */
  tier: string;
  confidence: string;
  /** A second candidate scored identically; the winner was picked by input
   *  order, which is not a judgement, so the screen has to say so. */
  tie: boolean;
  hint_code: string;
  /** Matcher vocabulary (`exact_match`, `unit_mismatch`). Never rendered raw —
   *  `explanation` is the same thing as a sentence in the reader's language. */
  reason_codes: string[];
  factors: Record<string, number>;
  alternatives: MatchCandidate[];
  suggested_cost_item_id: string | null;
  suggested_code: string;
  suggested_description: string;
  suggested_unit: string;
  suggested_rate: string | null;
  suggested_currency: string;
  /** The human pass. The only field a review moves. */
  decision_state: string;
  decisions: MatchDecision[];
  /** The AI web-verify record for this line's signature, when one exists.
   *  A lead to rule on — never a price that was applied. */
  web_estimate?: WebEstimate | null;
  /** Rendered from `reason_codes` in the locale the read asked for. */
  explanation: string;
  /** Why there is nothing to offer, rendered the same way. */
  hint: string | null;
  created_at: string;
  updated_at: string;
}

export interface MatchResultPage {
  run_id: string;
  total: number;
  offset: number;
  limit: number;
  items: MatchResult[];
}

/**
 * One AI-extracted market estimate for a line's signature.
 *
 * Advisory by construction — `source` is always `ai_estimate` (generated,
 * not observed). `price_median` only becomes money on the bill through a
 * `manual` ruling a person records. `eligible: false` means the line was
 * too project-specific for a market figure and stays unresolved.
 */
export interface WebEstimate {
  id: string;
  signature: string;
  result_id: string | null;
  description: string;
  unit: string;
  eligible: boolean;
  family_words: string[];
  price_min: string | null;
  price_max: string | null;
  price_median: string | null;
  currency: string;
  breakdown: { component?: string; label?: string; min?: number; max?: number }[];
  variants: { modifier?: string[]; price_delta?: number[]; note?: string }[];
  ai_confidence: string;
  reason: string;
  model: string;
  status: string;
  sources: { title?: string; url?: string; snippet?: string }[];
  source: string;
  created_at: string;
}

/**
 * A person's ruling.
 *
 * `confirmed` adopts the suggestion as it stands and must not name an item.
 * `overridden` must name one. `rejected` records that nothing in this base
 * fits, which is a real answer, and must not name one either. `manual` is
 * the same human pass with a price the reviewer supplies — `rate` (and
 * optionally `currency`) instead of a corpus item.
 */
export interface MatchDecisionBody {
  decision: DecisionKind;
  cost_item_id?: string | null;
  note?: string | null;
  rate?: string | null;
  currency?: string | null;
  semantic_choices?: SemanticChoice[];
}

export interface CostMatchFinding {
  rule_id: string;
  severity: string;
  category: string;
  message: string;
  key: string;
  element_ref: string | null;
  suggestion: string | null;
  context: Record<string, unknown>;
}

export interface CostMatchValidationReport {
  target_type: string;
  target_id: string | null;
  status: string;
  error_count: number;
  warning_count: number;
  info_count: number;
  passed_count: number;
  findings: CostMatchFinding[];
  unsupported_rule_sets: string[];
}

/** One row of the cost base, as the costs module's search returns it. */
export interface CostBaseItem {
  id: string;
  code: string;
  description: string;
  unit: string;
  /** Declared `number` by the costs schema, delivered as a decimal string. */
  rate: string | number | null;
  currency?: string;
}

/* ── Calls ─────────────────────────────────────────────────────────────── */

const BASE = '/v1/cost-match';

function qs(params: Record<string, string | number | boolean | undefined | null>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue;
    search.set(key, String(value));
  }
  const rendered = search.toString();
  return rendered ? `?${rendered}` : '';
}

/**
 * Match a pasted batch against one cost base.
 *
 * Scored in the same round trip. Nothing is applied: every line comes back
 * pending and waits for a person, whatever tier it landed in.
 */
export function createRun(body: MatchRunCreateBody): Promise<MatchRun> {
  return apiPost<MatchRun, MatchRunCreateBody>(`${BASE}/runs/`, body);
}

export interface BoqMatchRunBody {
  source_locale?: string;
  cost_source?: string;
  /** Ordered base cascade - each base only receives positions the earlier
   * bases left unpriced. Overrides cost_source when present. */
  bases?: string[];
  region?: string | null;
  catalog_id?: string | null;
  candidate_limit?: number;
  /** When true only positions with no rate run - a gap-fill re-match that
   *  leaves already-priced lines untouched instead of re-evaluating them. */
  unpriced_only?: boolean;
  /** Company pin - a `key` from `fetchBidders()`. Only that company's own
   *  tender offers may price a line; a line it never priced stays unpriced. */
  bidder?: string;
}

/** One company a match can be pinned to, with the offers it has on record. */
export interface BidderOption {
  key: string;
  name: string;
  rows: number;
}

/** Companies whose own tender offers are on record, largest first. */
export function fetchBidders(): Promise<BidderOption[]> {
  return apiGet<BidderOption[]>(`${BASE}/bidders/`);
}

export interface BoqMatchRunResponse {
  boq_id: string;
  run_ids: string[];
  lines: number;
  counts: MatchRunCounts;
  positions_priced: number;
  positions_unpriced: number;
}

/**
 * The one-click path: match a whole BOQ against the cost base and write every
 * suggestion back onto its position with the evidence tier as `price_basis`.
 * Lines with no offer stay unresolved. Reviewer rulings re-sync the position.
 */
export function runBoqMatch(boqId: string, body: BoqMatchRunBody = {}): Promise<BoqMatchRunResponse> {
  return apiPost<BoqMatchRunResponse, BoqMatchRunBody>(`${BASE}/boq/${boqId}/run`, body);
}

export interface BoqMatchJob {
  job_id: string;
  boq_id: string;
  status: 'running' | 'done' | 'failed';
  started_at: string;
  finished_at?: string | null;
  lines_done?: number | null;
  lines_total?: number | null;
  result?: BoqMatchRunResponse | null;
  error?: string | null;
}

export function startBoqMatchJob(boqId: string, body: BoqMatchRunBody = {}): Promise<BoqMatchJob> {
  return apiPost<BoqMatchJob, BoqMatchRunBody>(`${BASE}/boq/${boqId}/run-async`, body);
}

export function getBoqMatchJob(boqId: string, jobId: string): Promise<BoqMatchJob> {
  return apiGet<BoqMatchJob>(`${BASE}/boq/${boqId}/run-jobs/${jobId}`);
}

/** The running job for this BOQ, or null - 404 means nothing is running. */
export async function getActiveBoqMatchJob(boqId: string): Promise<BoqMatchJob | null> {
  try {
    return await apiGet<BoqMatchJob>(`${BASE}/boq/${boqId}/run-jobs/active`, { expectedStatuses: [404] });
  } catch {
    return null;
  }
}


/** Sleep that ends early on abort, and waits while the tab is hidden (hunt 2026-11-23: job
 * polls kept running after the user left the page and stacked up on every return). */
export async function pollSleep(ms: number, signal?: AbortSignal): Promise<void> {
  const abortErr = () => new DOMException('Polling stopped', 'AbortError');
  if (signal?.aborted) throw abortErr();
  await new Promise<void>((resolve, reject) => {
    const t = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(t);
      reject(abortErr());
    };
    signal?.addEventListener('abort', onAbort, { once: true });
  });
  while (typeof document !== 'undefined' && document.hidden) {
    if (signal?.aborted) throw abortErr();
    await new Promise<void>((resolve) => {
      const onVis = () => {
        document.removeEventListener('visibilitychange', onVis);
        signal?.removeEventListener('abort', onVis);
        resolve();
      };
      document.addEventListener('visibilitychange', onVis);
      signal?.addEventListener('abort', onVis, { once: true });
    });
  }
  if (signal?.aborted) throw abortErr();
}
/**
 * Poll one match job to completion. `onProgress` fires on every poll with the
 * latest job state so callers can render `lines_done / lines_total`.
 */
export async function pollBoqMatchJob(
  boqId: string,
  jobId: string,
  {
    pollMs = 3000,
    timeoutMs = 45 * 60 * 1000,
    onProgress,
    signal,
  }: { pollMs?: number; timeoutMs?: number; onProgress?: (job: BoqMatchJob) => void; signal?: AbortSignal } = {},
): Promise<BoqMatchRunResponse> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    await pollSleep(pollMs, signal);
    const state = await getBoqMatchJob(boqId, jobId);
    if (signal?.aborted) throw new DOMException('Polling stopped', 'AbortError');
    onProgress?.(state);
    if (state.status === 'done' && state.result) return state.result;
    if (state.status === 'failed') throw new Error(state.error || 'Corpus match failed');
    if (Date.now() > deadline) throw new Error('Corpus match is still running - check the review queue');
  }
}

/**
 * The one-click path off the request clock: a large bill takes minutes to
 * match, longer than any proxy/browser timeout, so the server runs it as a
 * job and this resolves with the same payload the sync endpoint returned.
 * A repeat start while a job for the BOQ is running returns that same job,
 * so a retry after a dead request re-attaches instead of duplicating work.
 */
export async function runBoqMatchAsync(
  boqId: string,
  body: BoqMatchRunBody = {},
  opts: { pollMs?: number; timeoutMs?: number; onProgress?: (job: BoqMatchJob) => void } = {},
): Promise<BoqMatchRunResponse> {
  const job = await startBoqMatchJob(boqId, body);
  return pollBoqMatchJob(boqId, job.job_id, opts);
}

export interface BoqConfirmResponse {
  boq_id: string;
  confirmed: number;
  skipped: number;
  learned: number;
  /**
   * Lines still flagged `corpus_*` whose match run no longer exists
   * (archival deletes run trees) - their dead flags were cleared, the
   * machine-written rate is untouched.
   */
  orphaned?: number;
}

/**
 * Bulk-confirm the machine's priced suggestions on a bill.
 *
 * `positionIds` undefined confirms every still-pending result across the
 * bill's match runs ("confirm all"); a list scopes it to the selected rows.
 * Each row goes through the same decision flow the review queue uses, so
 * rulings land in the append-only history and positions flip to
 * `corpus_confirmed`. Bulk rulings mint no learned corpus rows - one click
 * cannot stand behind hundreds of suggestions; the corpus's learned layer
 * grows only from deliberate per-line rulings in the review queue.
 *
 * A confirm-all on a large bill writes hundreds of rulings serially -
 * minutes of server work. Callers doing a whole-bill confirm
 * belong on {@link confirmBoqPositionsAsync} instead: this sync path is for
 * small selected-row scopes that fit the long-running budget.
 */
/* ── Web-verify (AI-extracted estimates) ───────────────────────────────── */

export interface WebVerifyJob {
  job_id: string;
  run_id: string;
  status: 'running' | 'done' | 'failed';
  started_at: string;
  finished_at?: string | null;
  lines_done?: number | null;
  lines_total?: number | null;
  result?: {
    run_id: string;
    lines_seen: number;
    unique_lines: number;
    estimates_written: number;
    estimates_reused: number;
    failed: number;
  } | null;
  error?: string | null;
}

/**
 * Extract AI market estimates for a run's lines, as a background job.
 *
 * `scope: 'queue'` covers the review queue; `'all'` re-checks priced lines
 * too — the same estimate doubles as a discrepancy flag against their
 * current rate. One call per unique line; the job handle is what the caller
 * polls for progress. A repeat start while a job is running returns it.
 */
export function startWebVerifyJob(
  runId: string,
  scope: 'queue' | 'all' = 'queue',
): Promise<WebVerifyJob> {
  return apiPost<WebVerifyJob, { scope: string }>(
    `${BASE}/runs/${runId}/web-verify`,
    { scope },
  );
}

export function getWebVerifyJob(runId: string, jobId: string): Promise<WebVerifyJob> {
  return apiGet<WebVerifyJob>(`${BASE}/runs/${runId}/web-verify-jobs/${jobId}`);
}

/** The running verify job for this run, or null - 404 means nothing running. */
export async function getActiveWebVerifyJob(runId: string): Promise<WebVerifyJob | null> {
  try {
    return await apiGet<WebVerifyJob>(`${BASE}/runs/${runId}/web-verify-jobs/active`);
  } catch {
    return null;
  }
}

/**
 * Poll one verify job to completion. `onProgress` fires on every poll with
 * the latest job state so callers can render `lines_done / lines_total`.
 * Long timeout: one LLM call per unique line is slow by nature.
 */
export async function pollWebVerifyJob(
  runId: string,
  jobId: string,
  {
    pollMs = 3000,
    timeoutMs = 90 * 60 * 1000,
    onProgress,
    signal,
  }: { pollMs?: number; timeoutMs?: number; onProgress?: (job: WebVerifyJob) => void; signal?: AbortSignal } = {},
): Promise<WebVerifyJob['result']> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    await pollSleep(pollMs, signal);
    const state = await getWebVerifyJob(runId, jobId);
    if (signal?.aborted) throw new DOMException('Polling stopped', 'AbortError');
    onProgress?.(state);
    if (state.status === 'done') return state.result;
    if (state.status === 'failed') throw new Error(state.error || 'Web verify failed');
    if (Date.now() > deadline) throw new Error('Web verify is still running - check back shortly');
  }
}

export function confirmBoqPositions(
  boqId: string,
  positionIds?: string[],
  learnToCorpus = false,
): Promise<BoqConfirmResponse> {
  return apiPost<BoqConfirmResponse, { position_ids: string[] | null; learn_to_corpus: boolean }>(
    `${BASE}/boq/${boqId}/confirm`,
    { position_ids: positionIds ?? null, learn_to_corpus: learnToCorpus },
    { longRunning: true },
  );
}

export interface BoqConfirmJob {
  job_id: string;
  boq_id: string;
  status: 'running' | 'done' | 'failed';
  started_at: string;
  finished_at?: string | null;
  result?: BoqConfirmResponse | null;
  error?: string | null;
}

/**
 * The bulk-confirm path off the request clock: hundreds of rulings is
 * minutes of work, longer than any request budget, so the
 * server runs it as a job and the caller polls the handle. A repeat start
 * while a confirm job for the BOQ is running returns that same job, so a
 * retry after a dead request re-attaches instead of stacking a second pass.
 */
export function startBoqConfirmJob(
  boqId: string,
  positionIds?: string[],
  learnToCorpus = false,
): Promise<BoqConfirmJob> {
  return apiPost<BoqConfirmJob, { position_ids: string[] | null; learn_to_corpus: boolean }>(
    `${BASE}/boq/${boqId}/confirm-async`,
    { position_ids: positionIds ?? null, learn_to_corpus: learnToCorpus },
  );
}

export function getBoqConfirmJob(boqId: string, jobId: string): Promise<BoqConfirmJob> {
  return apiGet<BoqConfirmJob>(`${BASE}/boq/${boqId}/confirm-jobs/${jobId}`);
}

/** The running confirm job for this BOQ, or null - 404 means nothing is running. */
export async function getActiveBoqConfirmJob(boqId: string): Promise<BoqConfirmJob | null> {
  try {
    return await apiGet<BoqConfirmJob>(`${BASE}/boq/${boqId}/confirm-jobs/active`, { expectedStatuses: [404] });
  } catch {
    return null;
  }
}

/**
 * Poll one confirm job to completion and resolve with the same counts the
 * sync endpoint would have returned. Long budget: a ruling plus a learned
 * row per pending line is slow by nature on a large bill.
 */
export async function pollBoqConfirmJob(
  boqId: string,
  jobId: string,
  { pollMs = 3000, timeoutMs = 30 * 60 * 1000 }: { pollMs?: number; timeoutMs?: number } = {},
): Promise<BoqConfirmResponse> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    await new Promise((r) => setTimeout(r, pollMs));
    const state = await getBoqConfirmJob(boqId, jobId);
    if (state.status === 'done' && state.result) return state.result;
    if (state.status === 'failed') throw new Error(state.error || 'Bulk confirm failed');
    if (Date.now() > deadline)
      throw new Error('Bulk confirm is still running - refresh in a moment');
  }
}

/**
 * One call for the whole flow: start the confirm job and poll it to the
 * counts. Resolves identical to {@link confirmBoqPositions} but cannot die
 * inside a request timeout.
 */
export async function confirmBoqPositionsAsync(
  boqId: string,
  positionIds?: string[],
  opts: { pollMs?: number; timeoutMs?: number } = {},
): Promise<BoqConfirmResponse> {
  const job = await startBoqConfirmJob(boqId, positionIds);
  return pollBoqConfirmJob(boqId, job.job_id, opts);
}

/** Active cost items in the corpus - the banner's "what you're matching against" line. */
export async function fetchCorpusItemCount(): Promise<number | null> {
  try {
    const res = await apiGet<{ total?: number | null }>('/v1/costs/?limit=1');
    return typeof res.total === 'number' ? res.total : null;
  } catch {
    return null;
  }
}

/** Identity of the data directory + DB cluster this backend serves -
 * the "which corpus am I actually looking at" tag. Two valid clusters
 * coexist on this box (``erp-data`` stale vs ``erp-data-fresh`` live);
 * ``workspace_id`` answers cryptographically, ``data_dir_name`` legibly.
 * Unauthenticated endpoint, so a missing token degrades to null, not 401. */
export async function fetchHealthIdentity(): Promise<{
  workspace_id?: string;
  data_dir_name?: string;
  db_port?: number;
} | null> {
  try {
    return await apiGet<{
      workspace_id?: string;
      data_dir_name?: string;
      db_port?: number;
    }>('/health');
  } catch {
    return null;
  }
}

/** Runs on one project, newest first, each with its live counts. */
export function listRuns(params: {
  projectId: string;
  status?: RunStatus;
  offset?: number;
  limit?: number;
}): Promise<MatchRun[]> {
  return apiGet<MatchRun[]>(
    `${BASE}/runs/${qs({
      project_id: params.projectId,
      status: params.status,
      offset: params.offset,
      limit: params.limit,
    })}`,
  );
}

export function getRun(runId: string): Promise<MatchRun> {
  return apiGet<MatchRun>(`${BASE}/runs/${runId}`);
}

/** Rename a run, re-label its source, or open and close its review. */
export function updateRun(runId: string, body: MatchRunUpdateBody): Promise<MatchRun> {
  return apiPatch<MatchRun, MatchRunUpdateBody>(`${BASE}/runs/${runId}`, body);
}

/** Delete a run with its results and their whole ruling history. */
export function deleteRun(runId: string): Promise<void> {
  return apiDelete<void>(`${BASE}/runs/${runId}`);
}

/**
 * One page of a run's results in submission order.
 *
 * `locale` is the *reader's* language: it decides what language `explanation`
 * and `hint` come back in, and defaults to English server-side. It is not
 * `run.source_locale`, which is the language the descriptions were scored in.
 */
export function listRunResults(
  runId: string,
  params: {
    tier?: TierFilter;
    decisionState?: DecisionStateFilter;
    locale?: string;
    offset?: number;
    limit?: number;
  } = {},
): Promise<MatchResultPage> {
  return apiGet<MatchResultPage>(
    `${BASE}/runs/${runId}/results${qs({
      tier: params.tier,
      decision_state: params.decisionState,
      locale: params.locale,
      offset: params.offset,
      limit: params.limit,
    })}`,
  );
}

/**
 * The lines that still need a person before anything can be priced.
 *
 * Narrower than "everything pending": the two tiers where the machine is
 * explicitly not claiming an answer. Exact and confident lines still need
 * confirming, and are asked for with `decisionState: 'pending'` instead.
 */
export function listReviewQueue(
  runId: string,
  params: { locale?: string; offset?: number; limit?: number } = {},
): Promise<MatchResultPage> {
  return apiGet<MatchResultPage>(
    `${BASE}/runs/${runId}/review-queue${qs({
      locale: params.locale,
      offset: params.offset,
      limit: params.limit,
    })}`,
  );
}

/**
 * Confirm, override or reject one suggested match.
 *
 * The only way a suggestion becomes something the project uses. Appended to the
 * line's history rather than replacing it, so a change of mind stays visible.
 */
export function decideResult(resultId: string, body: MatchDecisionBody): Promise<MatchDecision> {
  return apiPost<MatchDecision, MatchDecisionBody>(`${BASE}/results/${resultId}/decision`, body);
}

export interface PromoteOperatorPriceResult {
  promoted: boolean;
  already_promoted?: boolean;
  already_evidence?: boolean;
  cost_item_id?: string;
  code?: string;
  rate?: string;
  currency?: string;
  pool_peers?: { count: number; rates: number[] };
  matcher_note?: string;
}

/**
 * Admin-only: declare a line's manual ruling price as corpus evidence.
 *
 * The explicit counterpart of the matcher write-freeze — nothing enters the
 * corpus unless a person says so. Deterministic row (OPR-M-{result_id}), so a
 * second click reports the existing claim instead of forking it.
 */
export function promoteOperatorPrice(resultId: string): Promise<PromoteOperatorPriceResult> {
  return apiPost<PromoteOperatorPriceResult>(`${BASE}/results/${resultId}/promote-operator-price`);
}

/** Role-by-role word bridges for one result↔quotation pair, for review. */
export function previewSemanticLinks(resultId: string, costItemId: string): Promise<SemanticLink[]> {
  return apiGet<SemanticLink[]>(`${BASE}/results/${resultId}/semantic-links${qs({ cost_item_id: costItemId })}`);
}

/** The `cost_match` rule set over a whole run, both scopes merged. */
export function validateRun(runId: string, locale?: string): Promise<CostMatchValidationReport> {
  return apiPost<CostMatchValidationReport>(`${BASE}/runs/${runId}/validate${qs({ locale })}`);
}

/* ── Cost base reads (costs module) ────────────────────────────────────── */

/** Regions that actually have cost items loaded, for pinning a run's base. */
export function listCostBaseRegions(): Promise<string[]> {
  return apiGet<string[]>('/v1/costs/regions/');
}

/**
 * Search the cost base a run is pinned to, for an override target.
 *
 * Scoped by all three of the run's pinning fields, because the decision
 * endpoint accepts only an active item of that exact base and answers 404 for
 * anything else. `lite` strips the per-row component array, which on a CWICR
 * row is tens of kilobytes this picker never reads.
 */
export function searchCostBase(params: {
  q: string;
  costSource?: string;
  region?: string | null;
  catalogId?: string | null;
  locale?: string;
  limit?: number;
}): Promise<{ items: CostBaseItem[] }> {
  return apiGet<{ items: CostBaseItem[] }>(
    `/v1/costs/${qs({
      q: params.q,
      source: params.costSource,
      region: params.region,
      catalog_id: params.catalogId,
      locale: params.locale,
      limit: params.limit ?? 20,
      lite: true,
    })}`,
  );
}

/* ── The bill-level review hub ───────────────────────────────────────── */

/** One bill seen as a single review card, however many runs priced it. */
export interface BillSummary {
  boq_id: string;
  name: string;
  run_ids: string[];
  positions_total: number;
  /** Positions whose rate cell is still empty - the card's real content. */
  unpriced: number;
  pending_results: number;
}

/** One unpriced position and the strongest open offer across all bases. */
export interface BillQueueItem {
  position_id: string;
  source_ref: string;
  description: string;
  unit: string;
  quantity: string | null;
  unit_rate: string;
  price_basis: string | null;
  result: MatchResult | null;
  /** Every (run, base, tier, state) that scored this line, for provenance. */
  coverage: { run_id: string; base: string; tier: string; decision_state: string }[];
  /** A duplicate-group sibling the reviewer already priced - first candidate. */
  sibling?: {
    position_id: string;
    source_ref: string;
    description: string;
    unit_rate: string;
    kind: 'identical' | 'similar' | 'variant';
  } | null;
}

/** One line inside a repeat cluster, with its current pricing state. */
export interface DuplicateGroupMember {
  position_id: string;
  source_ref: string;
  description: string;
  unit: string;
  quantity: string | null;
  unit_rate: string;
  price_basis: string | null;
  priced: boolean;
}

/** identical = same normalized ask; similar = same signature, different
 * wording; variant = same family, different spec. */
export interface DuplicateGroup {
  kind: 'identical' | 'similar' | 'variant';
  members: DuplicateGroupMember[];
}

/** The bill's repeated lines clustered by how safely they share a price. */
export function getDuplicateGroups(boqId: string): Promise<DuplicateGroup[]> {
  return apiGet<DuplicateGroup[]>(`${BASE}/bills/${boqId}/duplicate-groups`);
}

/** Write one unit_rate to every selected position - the duplicate-line
 * pricing path (per-row update, so each line earns its own audit entry). */
export function bulkRatePositions(
  boqId: string,
  positionIds: string[],
  rate: string,
): Promise<{ updated: number; skipped: number; unchanged: number; failed_ids: string[] }> {
  return apiPatch(`/v1/boq/boqs/${boqId}/positions/bulk-update/`, {
    ids: positionIds,
    direct_rate: rate,
  });
}

export interface BillQueuePage {
  boq_id: string;
  name: string;
  total: number;
  offset: number;
  limit: number;
  items: BillQueueItem[];
}

/** Bills on one project, each with the count of lines still without a rate. */
export function listBills(projectId: string): Promise<BillSummary[]> {
  return apiGet<BillSummary[]>(`${BASE}/bills/${qs({ project_id: projectId })}`);
}

/** The unified pending queue for one bill - every unpriced line, bases merged. */
export function getBillQueue(
  boqId: string,
  params: { locale?: string; offset?: number; limit?: number } = {},
): Promise<BillQueuePage> {
  return apiGet<BillQueuePage>(
    `${BASE}/bills/${boqId}/queue${qs({
      locale: params.locale,
      offset: params.offset,
      limit: params.limit,
    })}`,
  );
}

/** One corpus row that satisfied the criteria the reviewer marked. */
export interface CriteriaSearchHit {
  cost_item_id: string;
  code: string;
  description: string;
  unit: string;
  rate: string | null;
  currency: string;
  cost_source: string;
  confidence: string;
  band: string;
  /** false when a hard constraint failed - e.g. the row's unit cannot
   *  measure the line (бр/kg offered against an м² ask). Kept visible for
   *  transparency but sorted below rows that can carry the measurement. */
  matched: boolean;
  reason_codes: string[];
}

export interface CriteriaSearchResponse {
  result_id: string;
  roles: string[];
  constraints: Record<string, string[]>;
  scanned: number;
  items: CriteriaSearchHit[];
}

/** One confirmed link with its displayed pair - the `—` sides steer the
 * constraint direction, so the raw texts go to the server, not just roles. */
export interface CriteriaLinkInput {
  role: string;
  query: string;
  candidate: string;
}

/**
 * Re-search the whole corpus constrained to the role pairs the reviewer ruled
 * "same" plus any line words they clicked. The server logs the search as a
 * review event - which constraints ran and what came back - so the pass can
 * be replayed afterwards.
 */
export function criteriaSearch(
  resultId: string,
  body: {
    roles?: string[];
    links?: CriteriaLinkInput[];
    terms?: string[];
    limit?: number;
    /** The line's measurement + final-price axes — "цена крайна евро" + unit. */
    unit?: string;
    target_rate_eur?: number;
    rate_window?: number;
  },
): Promise<CriteriaSearchResponse> {
  return apiPost<CriteriaSearchResponse, typeof body>(
    `${BASE}/results/${resultId}/criteria-search`,
    body,
  );
}

/**
 * Persist one review-hub interaction. Fire-and-forget by design: the telemetry
 * must never hold up or break the review it is recording.
 */
export function postReviewEvent(
  resultId: string,
  body: { event_type: 'verdict'; payload: Record<string, unknown> },
): Promise<unknown> {
  return apiPost<unknown, typeof body>(`${BASE}/results/${resultId}/events`, body);
}
