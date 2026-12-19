// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { apiGet, apiPost, apiPut, apiPatch, apiDelete, apiErrorDetail, downloadWithAuth, API_BASE } from '@/shared/lib/api';
import type { CostVariant, VariantStats } from '@/features/costs/api';
import { resourceAwareTotalInBase } from './boqHelpers';
import { toNum } from '@/shared/lib/money';

/* ── Core BOQ types ──────────────────────────────────────────────────── */

export interface BOQ {
  id: string;
  project_id: string;
  name: string;
  description: string;
  status: string;
  estimate_type: string | null;
  is_locked: boolean;
  /** Set when this BOQ was created via "Create revision" — points at the
   *  BOQ it was cloned from. Drives the baseline pick in the compare UI. */
  parent_estimate_id?: string | null;
  /**
   * Issue #435 - the variation request this bill was raised for, when it is a
   * variation's own bill rather than a bill of the project at large. The
   * editor reads it to offer the per-line trace control, which makes no
   * sense on an estimating bill and is not shown there. Null for every bill
   * that existed before variation bills did.
   */
  variation_request_id?: string | null;
  created_at: string;
  updated_at: string;
}

/** One bill as the bill register lists it, with its money and line count. */
export interface BOQListRow {
  id: string;
  project_id: string;
  name: string;
  description: string;
  status: string;
  created_at: string;
  updated_at: string;
  /** Money arrives as a Decimal string (v3 §10); coerce before arithmetic. */
  direct_cost_total: number | string;
  markups_total: number | string;
  grand_total: number | string | null;
  position_count: number;
}

/**
 * The projects a refused `boqApi.listForProjects` call named, in request order:
 * ids that name no project at all. Empty for any other error, such as a network
 * failure or a missing permission, which name no project.
 */
export function failedBoqListProjectIds(error: unknown): string[] {
  const detail = (error as { body?: { detail?: { project_ids?: unknown } } } | null)?.body?.detail;
  const ids = detail && typeof detail === 'object' ? detail.project_ids : undefined;
  return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === 'string') : [];
}

/**
 * The projects a `boqApi.listForProjects` answer left out, in request order.
 * The server leaves out a project that is archived or no longer readable by
 * this user, and answers every other one as a key, with an empty list when it
 * has no bills, so a missing key is the only sign of a skipped project.
 */
export function skippedBoqListProjectIds(
  requested: readonly string[],
  register: Record<string, unknown>,
): string[] {
  return requested.filter((id) => !Object.prototype.hasOwnProperty.call(register, id));
}

/**
 * Linked-position role (Issue #127 — reuse the same code across a project).
 *  - `master`   — the definition-of-record for a shared `reference_code`.
 *  - `instance` — a linked copy that follows the master's definition
 *                 (description/unit/unit_rate/classification/subtree) but
 *                 keeps its OWN ordinal and OWN editable quantity.
 *  - `null`     — a plain standalone position (not part of any link group).
 */
export type LinkRole = 'master' | 'instance' | null;

export interface Position {
  id: string;
  boq_id: string;
  parent_id: string | null;
  ordinal: string;
  description: string;
  unit: string;
  quantity: number;
  unit_rate: number;
  total: number;
  net_cost_rate?: string | null;
  target_rate?: string | null;
  sale_rate?: string | null;
  classification: Record<string, string>;
  source: string;
  confidence: number | null;
  /**
   * Issue #453 - the estimating standard deviation for this line, as a
   * fraction of its own amount. `confidence` says how sure the estimator is;
   * this says how wrong the line could be, which is the number an offer is
   * tested against. Null means nobody has judged it, which is not zero: a
   * zero here is a claim of certainty.
   */
  risk_dispersion?: number | null;
  /**
   * Issue #453 - what the price stands on, not how the row was entered.
   * `source` answers the second question, defaults to `manual` and is written
   * literally by every ordinary create path, so grouping money by it looks
   * like a price-evidence report and is a provenance report with one bar.
   * One of invoice, quotation, price_list, contract_rate, norm, historic,
   * judgement. Null means nobody has said, which is not `judgement`.
   */
  price_basis?: string | null;
  sort_order: number;
  validation_status: string;
  /**
   * Row version for optimistic concurrency (BUG-CONCURRENCY01). The server
   * bumps it on every write; a PATCH that carries a stale value is refused
   * with 409 instead of silently clobbering the newer write.
   */
  version?: number;
  /** BIM element IDs linked to this position (cross-highlight source). */
  cad_element_ids?: string[];
  /**
   * Issue #347 - the BIM model that owns the elements in `cad_element_ids`.
   * Threaded to the grid so the "pick quantity from BIM" picker and mini 3D
   * preview resolve each row against its own model in a multi-model project.
   * null/undefined for legacy or manual rows: callers fall back to the
   * project-level "first ready" model (safe for single-model projects).
   */
  cad_model_id?: string | null;
  /**
   * Issue #127 — reusable code, distinct from `ordinal`. When two positions
   * in the SAME project share a `reference_code` they form a link group: one
   * `master` plus N `instance`s that inherit its definition.
   */
  reference_code?: string | null;
  /** Role within the link group (see {@link LinkRole}). */
  link_role?: LinkRole;
  /** Stable id shared by every member of the link group. */
  link_group_id?: string | null;
  /** Number of linked instances — populated for masters on single-position
   *  GET/PATCH/create/unlink responses (absent on the bulk BOQ fetch). */
  linked_instance_count?: number | null;
  /** Backend returns `metadata_` (aliased) — normalize to `metadata` in fetch layer */
  metadata: Record<string, unknown>;
  metadata_?: Record<string, unknown>;
}

/**
 * Stamped onto `metadata.link_propagation` by the backend AFTER a master
 * definition edit (Issue #127). `propagated_to` counts the linked instances
 * the change was fanned out to; `unlinked` is true when the edited row was an
 * instance whose definition diverged → the backend auto-detached it.
 */
export interface LinkPropagationMeta {
  propagated_to: number;
  unlinked: boolean;
  /** Issue #133 — count of linked RESOURCE instances a master resource
   *  definition edit was fanned out to (separate from position links). */
  resource_propagated_to?: number;
  /** Linked lines (positions or resources) that live in LOCKED bills and so
   *  kept the old definition. Absent when nothing was skipped. */
  locked_skipped?: number;
  /** The locked bills those lines are in, sorted by name. */
  locked_boqs?: { id: string; name: string }[];
}

/** One member of a reference-code link group. */
export interface PositionLinkMember {
  id: string;
  boq_id: string;
  ordinal: string;
  description: string;
  quantity: number;
  total: number;
  link_role: LinkRole;
  is_master: boolean;
}

/** Response of `GET /v1/boq/positions/{id}/links/`. */
export interface PositionLinksResponse {
  reference_code: string | null;
  link_group_id: string | null;
  linked: boolean;
  master_id: string | null;
  total_count: number;
  instance_count: number;
  members: PositionLinkMember[];
}

/**
 * Issue #136 — server-enforced BOQ structural limits. The editor reads
 * `max_nesting_depth` so it can disable "add child" / "add sub-section"
 * once the configurable cap is reached and surface an i18n tooltip,
 * keeping the UI in lock-step with the backend validation.
 */
export interface BOQLimits {
  max_nesting_depth: number;
}

/**
 * Conservative client-side fallback for {@link BOQLimits.max_nesting_depth}
 * — mirrors `service.MAX_NESTING_DEPTH`. Used only until the `/limits/`
 * fetch resolves (or if it fails) so the UI never blocks nesting that the
 * backend would actually accept.
 */
export const DEFAULT_MAX_NESTING_DEPTH = 8;

/** Issue #133 — one existing resource that already uses a given code. */
export interface ResourceCodeMatch {
  code: string;
  name: string;
  type: string;
  unit: string;
  unit_rate: number;
  currency: string;
  position_id: string;
  position_ordinal: string;
  position_description: string;
}

/** Response of `GET /v1/boq/projects/{id}/resource-by-code/`. */
export interface ResourceCodeLookupResponse {
  found: boolean;
  code: string;
  match: ResourceCodeMatch | null;
}

export interface BOQWithPositions extends BOQ {
  positions: Position[];
  /**
   * v3 §10 contract: money fields serialise as Decimal-as-string
   * (e.g. ``"634204086.52"``). Keep the type honest so call-sites coerce
   * with ``Number()`` at the boundary instead of string-concatenating
   * ("123" + "456" → "123456") or comparing strings.
   */
  grand_total: number | string;
}

/* ── Markup types ────────────────────────────────────────────────────── */

export interface Markup {
  id: string;
  boq_id: string;
  name: string;
  /**
   * ``banded`` charges each tranche of its base at its own rate off a card in
   * ``metadata.bands`` (a surety's quote for a bond). ``escalation`` indexes
   * its base from one month to another and carries no percentage of its own;
   * the ratio arrives as ``escalation_factor``.
   */
  markup_type: 'percentage' | 'fixed' | 'banded' | 'escalation';
  category: 'overhead' | 'profit' | 'tax' | 'contingency' | 'insurance' | 'bond' | 'other';
  percentage: number;
  /**
   * v3 §10 contract: the backend serialises this Decimal money field as a
   * JSON *string* (e.g. ``"500.00"``), so keep the type honest and coerce
   * with ``toNum`` from ``@/shared/lib/money`` before any arithmetic — a bare
   * ``+`` string-concatenates ("1000" + "500.00" → "1000500.00").
   */
  fixed_amount: number | string;
  apply_to: 'direct_cost' | 'subtotal' | 'cumulative';
  sort_order: number;
  is_active: boolean;
  /**
   * Null means bill-wide: the company standard, inherited by everything. A
   * position id confines the line to that position and its descendants, and
   * ``overrides_id`` names the bill-wide line it stands in for there. The two
   * together are what separates an exception from an ordinary extra row on
   * screen.
   */
  scope_position_id?: string | null;
  overrides_id?: string | null;
  /**
   * Only ever set on an ``escalation`` line, resolved server-side against the
   * stored cost-index series and serialised as a Decimal string. The browser
   * holds no index series, so it multiplies by this rather than working out a
   * factor of its own. Null when the series or periods could not be resolved,
   * in which case the line is worth nothing and says so.
   */
  escalation_factor?: number | string | null;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface MarkupsResponse {
  markups: Markup[];
}

export interface CreateMarkupData {
  name: string;
  markup_type?: string;
  category?: string;
  percentage?: number;
  fixed_amount?: number;
  apply_to?: string;
  sort_order?: number;
  is_active?: boolean;
  /** Confines the line to one position and its descendants. Omit for bill-wide. */
  scope_position_id?: string | null;
  /** The bill-wide line this scoped line stands in for. Needs a scope as well. */
  overrides_id?: string | null;
  /**
   * Carries the configuration the type needs: `bands` for a banded line,
   * `escalation` (series_id, base_period, target_period) for an escalation
   * one. The server refuses either type without it rather than storing a line
   * that would price at zero.
   */
  metadata?: Record<string, unknown>;
}

export interface UpdateMarkupData {
  name?: string;
  markup_type?: string;
  category?: string;
  percentage?: number;
  fixed_amount?: number;
  apply_to?: string;
  sort_order?: number;
  is_active?: boolean;
  /** Send explicitly null to clear, i.e. to promote an exception to bill-wide. */
  scope_position_id?: string | null;
  overrides_id?: string | null;
  metadata?: Record<string, unknown>;
}

/* ── Create / Update payloads ────────────────────────────────────────── */

export interface CreateBOQData {
  project_id: string;
  name: string;
  description?: string;
}

/**
 * What-if scenario request. A scenario is a cloned BOQ linked back to its
 * baseline via `parent_estimate_id`. When `rate_factor` is supplied (and not
 * 1.0) the server multiplies every position's unit_rate by it on the clone,
 * leaving the baseline untouched. `region` and `note` are recorded in the new
 * BOQ's scenario metadata for provenance.
 */
export interface ScenarioCreateData {
  name: string;
  rate_factor?: number | null;
  region?: string | null;
  note?: string | null;
}

/** Minimal tender-package shape returned by the create-from-BOQ endpoint. */
export interface TenderPackageRef {
  id: string;
  name: string;
  status: string;
}

/** Payload for creating a tender package straight from BOQ sections. */
export interface CreateTenderFromBoqData {
  project_id: string;
  boq_id: string;
  section_ids: string[];
  package_name: string;
  package_description?: string;
  deadline?: string | null;
}

/**
 * Issue #127 — how a create/update should resolve when its `reference_code`
 * collides with an existing code in the project:
 *  - `link`       — (default) attach as a linked instance of the master.
 *  - `copy`       — one-time unlinked clone (snapshot, does not follow master).
 *  - `standalone` — force a plain new position, bypass reuse entirely.
 */
export type LinkMode = 'link' | 'copy' | 'standalone';

export interface CreatePositionData {
  boq_id: string;
  ordinal: string;
  description: string;
  unit: string;
  quantity: number;
  unit_rate: number;
  classification?: Record<string, string>;
  parent_id?: string;
  /** Issue #127 — reusable code. When it collides with an existing project
   *  code AND `link_mode` != "standalone", the backend returns 201 with a
   *  linked instance (own ordinal + own quantity) instead of a 409. */
  reference_code?: string | null;
  link_mode?: LinkMode | null;
  /** Issue #139 — UUID of the row the user had selected when they hit
   *  "Add position". The new partida slots in directly *after* that
   *  sibling (sort_order = anchor + 1, later rows shift down) instead of
   *  at the end of the section. Ignored on the reuse/linked-instance path. */
  after_position_id?: string | null;
}

/**
 * One take-off line: a signed, repeatable partial quantity with its arithmetic
 * left visible.
 *
 * `formula` is what makes a measurement sheet a document rather than a number.
 * REB 23.003 and OENORM A 2063 both exist because a checker has to be able to
 * see how a quantity was arrived at, so the expression and the dimensions that
 * fed it are stored beside the result instead of being collapsed into it.
 *
 * The panel writes `L`, `B` and `H` into `variables` and a product of exactly
 * the ones the user filled in into `formula`, so a line measured by length
 * alone reads `L` rather than `L * 1 * 1`. The server evaluates the expression
 * itself, case-insensitively, and accepts anything its safe evaluator accepts,
 * which is why a sheet written through the API with a formula of its own reads
 * back here unchanged.
 */
export interface MeasurementLineInput {
  description?: string;
  formula: string;
  variables?: Record<string, string | number>;
  /** How many times this line repeats. The "units" column. */
  factor?: string | number;
  /** '+' adds, '-' deducts. Deductions are how openings and voids are measured. */
  sign?: '+' | '-';
  ref?: string;
  unit?: string;
  /** Dimension-based measurement fields (NRM/SMM style). */
  nos?: number | null;
  length?: number | null;
  breadth?: number | null;
  depth?: number | null;
}

/** One line as the server hands it back, with its own quantity worked out. */
export interface MeasurementLineResult extends MeasurementLineInput {
  variables: Record<string, string>;
  factor: string;
  sign: '+' | '-';
  unit: string;
  /** The signed contribution of this line, already rounded by the preset. */
  quantity: string;
  /** Non-empty when this line's formula could not be evaluated. */
  error: string;
}

/**
 * A whole sheet: the lines, their total, and how that total compares with the
 * quantity the position currently carries.
 *
 * Quantities arrive as strings because the server works in decimals and a
 * round trip through a JavaScript number is exactly where a measured 0.1 + 0.2
 * stops being 0.3. They are formatted for display and parsed only when one is
 * about to be written back as the position's quantity.
 */
export interface MeasurementSheet {
  item_ref: string;
  description: string;
  unit: string;
  lines: MeasurementLineResult[];
  total_quantity: string;
  line_count: number;
  has_errors: boolean;
  /** Only on a read: false when the position has no saved sheet yet. */
  stored?: boolean;
  /**
   * Only on a compute: how the measured total compares with the quantity the
   * position carries right now. `matches` is true when they agree within
   * `tolerance`, which the server sets and does not take from the caller.
   */
  reconciliation?: {
    measured_quantity: string;
    target_quantity: string;
    difference: string;
    tolerance: string;
    matches: boolean;
  };
}

export interface UpdatePositionData {
  ordinal?: string;
  description?: string;
  unit?: string;
  quantity?: number;
  unit_rate?: number;
  classification?: Record<string, string>;
  parent_id?: string | null;
  source?: string;
  metadata?: Record<string, unknown>;
  sort_order?: number;
  /** Issue #127 — set/change the reusable code on an existing position. */
  reference_code?: string | null;
  link_mode?: LinkMode | null;
  /**
   * Optimistic-concurrency guard: the row version the writer last read.
   * Omitting it skips the check (machine paths); carrying a stale value
   * makes the server reject the write with 409 (lost-update protection).
   */
  version?: number;
}

/**
 * Find-and-replace mutation for the bulk endpoint. Currently scoped to the
 * `description` field. The server rewrites each selected row's description,
 * counting only the rows whose text actually changed (no-match rows skip).
 */
export interface FindReplaceSpec {
  field: 'description';
  find: string;
  replace: string;
  case_sensitive: boolean;
}

/**
 * v3.12.0 Stream A — bulk update payload.
 * Exactly one of `updates` / `rate_factor` / `quantity_factor` / `find_replace`
 * must be supplied; the server rejects mixed payloads with 422.
 */
export interface BulkPositionUpdateData {
  ids: string[];
  /** Allow-listed keys only: 'unit' | 'classification' | 'validation_status' | 'source'. */
  updates?: Record<string, unknown>;
  rate_factor?: number;
  quantity_factor?: number;
  /** Rewrite the description text across every selected row. */
  find_replace?: FindReplaceSpec;
  /** One verbatim unit_rate on every selected row - the duplicate-line pricing path. */
  direct_rate?: number;
}

export interface BulkUpdateResult {
  updated: number;
  /** Rows that could not be updated (errors); same rows as `failed_ids`. */
  skipped: number;
  /** Rows left untouched on purpose, e.g. find-and-replace with no match. */
  unchanged: number;
  failed_ids: string[];
  log_id: string | null;
}

/**
 * One same-BOQ sibling a committed rate could be copied onto.
 * `identical` rows fold-equal under the learned-echo key and the dialog
 * pre-checks them; `similar` rows only pass a character-ratio gate (the
 * `d=8см` vs `d=12см` twin) and carry the differing tokens in `diff_hint`.
 */
export interface PropagationCandidate {
  position_id: string;
  ordinal: string;
  description: string;
  unit: string;
  quantity: number | null;
  kind: 'identical' | 'similar' | 'unit_mismatch';
  diff_hint: string | null;
}

export interface PropagationCandidatesResponse {
  position_id: string;
  boq_id: string;
  /** The rate the source position currently carries - the figure the dialog applies. */
  unit_rate: number | null;
  source_ordinal: string;
  source_description: string;
  source_unit: string;
  candidates: PropagationCandidate[];
}

export interface RestoreFieldData {
  field: string;
  value: unknown;
  log_id: string;
}

export interface RestoreFieldResponse {
  position_id: string;
  field: string;
  restored_value: unknown;
  source_log_id: string;
  new_log_id: string | null;
}

/* ── Normalize backend metadata_ → metadata ─────────────────────── */

/**
 * Coerce a backend numeric value into a finite JS number.
 *
 * Money / quantity columns are SQLAlchemy ``Numeric`` and the API
 * serialises them as exact decimal *strings* (e.g. ``"1234.5600"``) so
 * large totals round-trip without float drift. Untouched, those strings
 * poison the grid: ``0 + "1234.56"`` string-concatenates into a section
 * subtotal that renders as ``NaN``, and ``Number.isFinite("1234.56")``
 * is ``false`` so ``convertToBase`` zeroes resource-driven position
 * totals (Issue #131 — "total shows for <1s then drops to 0"). Coercing
 * at the fetch boundary makes the runtime match the ``number`` contract
 * the rest of the editor already assumes.
 */
function toFiniteNumber(v: unknown, fallback = 0): number {
  if (typeof v === 'number') return Number.isFinite(v) ? v : fallback;
  if (typeof v === 'string') {
    const trimmed = v.trim();
    if (trimmed === '') return fallback;
    const n = Number(trimmed);
    return Number.isFinite(n) ? n : fallback;
  }
  return fallback;
}

/**
 * Backend returns `metadata_` (SQLAlchemy alias) and serialises Decimal
 * money/qty fields as strings. Normalize to `metadata` AND coerce every
 * numeric field — position-level and per-resource — to a real number so
 * totals/subtotals never string-concatenate or zero out (Issue #131).
 */
export function normalizePosition(p: Position): Position {
  // Preserve the original metadata-resolution semantics exactly:
  //   metadata missing + metadata_ present → metadata_
  //   metadata missing (no metadata_)      → {}
  //   metadata present                     → metadata
  const resolvedMeta: Record<string, unknown> =
    !p.metadata && p.metadata_ ? p.metadata_ : (p.metadata ?? {});

  // Resource components carry the same string-Decimal money fields and
  // BOQGrid sums them for the per-position unit_rate rollup + resource
  // rows — coerce them too so that rollup stays numeric.
  let normMeta = resolvedMeta;
  const res = (resolvedMeta as { resources?: unknown }).resources;
  if (Array.isArray(res)) {
    normMeta = {
      ...resolvedMeta,
      resources: res.map((r) => {
        if (!r || typeof r !== 'object') return r;
        const rr = r as Record<string, unknown>;
        const quantity = toFiniteNumber(rr.quantity);
        const unit_rate = toFiniteNumber(rr.unit_rate);
        // Issue #131 contract: resources that DO carry a stored `total`
        // (string-Decimal from the API) are coerced to a number. Resources
        // WITHOUT a total key (most seed/import data) must NOT get a literal
        // 0 injected - that fake 0 made the M/L/E split columns read "all
        // totals are zero" and render blank. Derive quantity * unit_rate
        // instead, the same rollup the backend and the grid use.
        const hasStoredTotal = rr.total != null && rr.total !== '';
        return {
          ...rr,
          quantity,
          unit_rate,
          total: hasStoredTotal ? toFiniteNumber(rr.total) : quantity * unit_rate,
        };
      }),
    };
  }

  return {
    ...p,
    quantity: toFiniteNumber(p.quantity),
    unit_rate: toFiniteNumber(p.unit_rate),
    total: toFiniteNumber(p.total),
    sort_order: toFiniteNumber(p.sort_order),
    metadata: normMeta,
  };
}

export function normalizePositions(positions: Position[]): Position[] {
  return positions.map(normalizePosition);
}

/* ── Section helpers (used on the frontend to group positions) ────── */

/** A section is a position with no unit (acts as a group header).
 *
 * Accepts anything carrying a `unit` so row shapes outside this feature
 * (e.g. the GAEB exchange module's export rows) can apply the SAME rule
 * instead of re-deriving it — the API never serves an `is_section` flag,
 * and a re-derived rule is how the export summary ended up counting zero
 * sections for every BOQ.
 */
export function isSection(pos: Pick<Position, 'unit'>): boolean {
  return !pos.unit || pos.unit.trim() === '' || pos.unit.trim().toLowerCase() === 'section';
}

/** Direct cost of a bill: the sum of its line items in the base currency.
 *
 * Section rows are headers and are skipped. Most carry a zero total, but a
 * section written by an approved change order stores the sum of its lines on
 * the header itself, so a sum over every row counted that change twice in the
 * editor footer and everything read from it. The server's rollups skip
 * sections the same way.
 */
export function billDirectCost(
  positions: ReadonlyArray<Pick<Position, 'unit' | 'total' | 'quantity' | 'unit_rate' | 'metadata'>>,
  baseCurrency: string | undefined | null,
  fxRates: Array<{ currency: string; rate: number }> | undefined | null,
): number {
  // Same rule as the server's ``_is_section``: a header unit AND no quantity
  // AND no rate. A priced line imported without a unit is still a line.
  const isHeader = (p: Pick<Position, 'unit' | 'quantity' | 'unit_rate'>) =>
    isSection(p) && !Number(p.quantity) && !Number(p.unit_rate);
  return positions.reduce(
    (sum, p) => (isHeader(p) ? sum : sum + resourceAwareTotalInBase(p, baseCurrency, fxRates)),
    0,
  );
}

/** A position nobody has typed into yet: no description and no quantity.
 *
 * "Add Position" creates the row on the server straight away and opens its
 * description cell, so a bill legitimately holds rows carrying nothing yet.
 * They are not lines of the bill: the server leaves them out of its position
 * counts and out of every export it renders, and the client-side Excel / PDF
 * exports apply this same rule so a file downloaded from the browser matches
 * one downloaded from the API.
 *
 * A section header carries no quantity by definition, so it is never empty in
 * this sense — without that guard every header would be dropped and the
 * exports would lose their structure.
 */
export function isEmptyPosition(
  pos: Pick<Position, 'unit' | 'description' | 'quantity'>,
): boolean {
  if (isSection(pos)) return false;
  const described = (pos.description ?? '').trim() !== '';
  // A quantity that will not parse counts as no quantity, matching what the
  // server's `_str_to_float` does with the same value — the two exports must
  // not disagree about which rows a bill has.
  const qty = Number(pos.quantity ?? 0);
  return !described && (!Number.isFinite(qty) || qty === 0);
}

/** Narrow a position list to the rows an export may emit. Keeps section headers. */
export function exportablePositions<T extends Pick<Position, 'unit' | 'description' | 'quantity'>>(
  positions: T[],
): T[] {
  return positions.filter((p) => !isEmptyPosition(p));
}

/**
 * Organizes a flat positions list into sections with children.
 * A section is any position where `unit` is empty.
 * Positions with a `parent_id` pointing to a section go under that section.
 * Positions without a parent that are not sections go into an "Ungrouped" virtual bucket.
 */
export interface SectionGroup {
  section: Position;
  children: Position[];
  subtotal: number;
}

export function groupPositionsIntoSections(
  positions: Position[],
  /**
   * Optional FX context (Issue #111 / #150). When supplied, child positions
   * priced in a non-base currency are converted into ``baseCurrency`` before
   * being added to the section subtotal. This covers BOTH a position-level
   * ``metadata.currency`` AND the harder case the contributor's data hits:
   * a position with NO ``metadata.currency`` but whose ``metadata.resources``
   * are priced in a foreign currency (its stored ``total`` was built from
   * ``Σ(r.qty × r.rate)`` with no FX applied). Without this, mixed-currency
   * BOQs sum foreign-currency totals directly into base subtotals, producing
   * nonsensical figures — and the Excel/PDF exports + version-compare were
   * doing exactly that because they called this helper with no fxOpts.
   */
  fxOpts?: {
    baseCurrency?: string;
    fxRates?: Array<{ currency: string; rate: number }>;
  },
): {
  sections: SectionGroup[];
  ungrouped: Position[];
} {
  const sections: SectionGroup[] = [];
  const ungrouped: Position[] = [];
  const sectionMap = new Map<string, SectionGroup>();
  const baseCurrency = fxOpts?.baseCurrency;
  const fxRates = fxOpts?.fxRates;

  const rebase = (pos: Position): number => {
    // Backward-compatible: with no FX context, return the raw (coerced)
    // position total exactly as before. ``toFiniteNumber`` guards against a
    // decimal string slipping through unnormalized (adding a raw string into
    // ``subtotal`` concatenates → NaN, #131).
    if (!baseCurrency) return toFiniteNumber(pos.total);
    // Resource-currency-aware roll-up — the SAME conversion the editor grid
    // (columnDefs ``totalFormatter`` / ``directCost``) uses, so exported and
    // compared subtotals match what the user sees on screen (#150).
    return resourceAwareTotalInBase(
      pos as unknown as {
        total?: number | string | null;
        quantity?: number | string | null;
        metadata?: Record<string, unknown> | null;
        metadata_?: Record<string, unknown> | null;
      },
      baseCurrency,
      fxRates,
    );
  };

  // First pass: identify sections
  const sortedPositions = [...positions].sort((a, b) => {
    if (a.sort_order !== b.sort_order) return a.sort_order - b.sort_order;
    return a.ordinal.localeCompare(b.ordinal, undefined, { numeric: true });
  });

  for (const pos of sortedPositions) {
    if (isSection(pos)) {
      const group: SectionGroup = { section: pos, children: [], subtotal: 0 };
      sectionMap.set(pos.id, group);
      sections.push(group);
    }
  }

  // Second pass: assign children to sections
  for (const pos of sortedPositions) {
    if (isSection(pos)) continue;

    if (pos.parent_id && sectionMap.has(pos.parent_id)) {
      const group = sectionMap.get(pos.parent_id)!;
      group.children.push(pos);
      group.subtotal += rebase(pos);
    } else {
      ungrouped.push(pos);
    }
  }

  return { sections, ungrouped };
}

/* ── Hierarchical tree builder (multi-level BOQ) ─────────────────────── */

export interface HierarchyNode {
  position: Position;
  level: number;
  children: HierarchyNode[];
  subtotal: number;
}

/**
 * Build a recursive tree from flat positions list.
 * Supports unlimited nesting depth via parent_id references.
 * Sections and positions can appear at any level.
 */
export function buildHierarchy(positions: Position[]): HierarchyNode[] {
  const sorted = [...positions].sort((a, b) => {
    if (a.sort_order !== b.sort_order) return a.sort_order - b.sort_order;
    return a.ordinal.localeCompare(b.ordinal, undefined, { numeric: true });
  });

  const posMap = new Map<string, Position>();
  for (const p of sorted) posMap.set(p.id, p);

  function buildChildren(parentId: string | null, level: number): HierarchyNode[] {
    const children = sorted.filter((p) => p.parent_id === parentId);
    return children.map((pos) => {
      const childNodes = buildChildren(pos.id, level + 1);
      const subtotal = isSection(pos)
        ? childNodes.reduce((sum, c) => sum + (Number(c.subtotal) || 0), 0)
        : Number(pos.total) || 0;
      return { position: pos, level, children: childNodes, subtotal };
    });
  }

  return buildChildren(null, 0);
}

/**
 * Get the depth (level) of a position in the hierarchy.
 * Follows parent_id chain up to root.
 */
export function getPositionDepth(pos: Position, posMap: Map<string, Position>): number {
  let depth = 0;
  let current = pos;
  while (current.parent_id && posMap.has(current.parent_id)) {
    depth++;
    current = posMap.get(current.parent_id)!;
  }
  return depth;
}

/* ── Activity types ──────────────────────────────────────────────────── */

export type ActivityAction =
  | 'position_added'
  | 'position_updated'
  | 'position_deleted'
  | 'quantity_updated'
  | 'rate_updated'
  | 'section_added'
  | 'section_deleted'
  | 'validation_run'
  | 'excel_imported'
  | 'csv_imported'
  | 'boq_created'
  | 'template_applied'
  | 'markup_added'
  | 'markup_updated'
  | 'status_changed';

export interface ActivityEntry {
  id: string;
  boq_id: string;
  action: ActivityAction;
  description: string;
  details: Record<string, unknown>;
  created_at: string;
  user_name?: string;
  /** v3.12.0 — target_type (position / markup / boq) for the restore UI. */
  target_type?: string;
  /** v3.12.0 — target_id (position UUID) for the per-field restore endpoint. */
  target_id?: string | null;
}

export interface ActivityResponse {
  activities: ActivityEntry[];
  total: number;
}

export interface ProjectActivityEntry {
  id: string;
  project_id: string | null;
  boq_id: string | null;
  user_id: string;
  action: string;
  target_type: string;
  target_id: string | null;
  description: string;
  changes: Record<string, unknown>;
  metadata: Record<string, unknown>;
  created_at: string;
}

/* ── Cost autocomplete types ─────────────────────────────────────────── */

export interface CostItemComponent {
  name: string;
  code?: string;
  unit: string;
  quantity: number;
  unit_rate: number;
  cost: number;
  type: string;
  /**
   * Per-component variant catalog (v2.6.30+). Surfaced when the component
   * is one of CWICR's abstract-resource (variant) slots for its rate row
   * — e.g. a single rate that splits into multiple concrete grades or
   * rebar diameters. Backend stamps these via
   * ``costs/router.py::abstract_variants_by_pair`` so each component
   * carries its OWN options list, independent of any other variant
   * component on the same rate. Frontend forwards them to the BOQ
   * resource entry on apply so each variant resource gets its own
   * picker pill.
   */
  available_variants?: CostVariant[];
  available_variant_stats?: VariantStats;
}

/**
 * Slim cost-breakdown payload returned by the autocomplete endpoint.
 *
 * Phase F (v2.7.0): the BOQ description-cell hover tooltip renders these
 * three figures in the catalog's native currency. The keys mirror the
 * CWICR metadata stamps and stay absent when the source row carries no
 * such data — the tooltip hides the section gracefully in that case.
 */
export interface CostAutocompleteBreakdown {
  labor_cost?: number;
  material_cost?: number;
  equipment_cost?: number;
}

export interface CostAutocompleteItem {
  /** Cost-catalog row id — stamped on resource entries as ``cost_item_id``
   *  so a corpus rate edit can propagate back to the lines that quote it. */
  id?: string;
  code: string;
  description: string;
  unit: string;
  rate: number;
  /** Catalog currency (ISO 4217). Forwarded to the BOQ resource entry on
   *  apply so each resource keeps its native currency when added from a
   *  catalog whose currency differs from the BOQ base. Optional for the
   *  thin autocomplete endpoint that doesn't carry it. */
  currency?: string;
  /** Region tag (e.g. ``DE_BERLIN``). Surfaced so the tooltip can show
   *  a region badge next to the code without forcing the caller to
   *  re-derive it from currency. */
  region?: string | null;
  classification: Record<string, string>;
  components: CostItemComponent[];
  /**
   * Optional labor / material / equipment split, in the catalog's native
   * currency. Populated by the autocomplete endpoint from CWICR metadata
   * (Phase F, v2.7.0). Absent when the source row carries no breakdown.
   */
  cost_breakdown?: CostAutocompleteBreakdown | null;
  /**
   * Optional CWICR variant payload (v2.6.26+). Surfaced when the cost item
   * carries 2+ abstract-resource variants so callers (e.g. BOQEditorPage's
   * ``handleCostDbAddResource``) can cache the variant catalog on the
   * resource entry for later re-pick. Re-uses the canonical CostVariant /
   * VariantStats shapes from `@/features/costs/api` so newer fields
   * (``full_label``, ``common_start``) propagate automatically.
   *
   * Phase F (v2.7.0): the autocomplete endpoint now also returns a slim
   * ``variant_count`` here (the heavy ``variants`` array is intentionally
   * omitted on the autocomplete path to keep the response small — fetch
   * it lazily via ``GET /v1/costs/{id}/`` on apply). The full optional
   * shape stays compatible.
   */
  metadata_?: {
    variants?: CostVariant[];
    variant_stats?: VariantStats;
    variant_count?: number;
    labor_hours?: number;
    workers_per_unit?: number;
    /**
     * Ordered list of work steps describing what is included in this
     * rate (e.g. "Установка телескопических стоек.", "Bodenbearbeitung
     * nach Maß."). Sourced from CWICR's ``work_composition_text``
     * column (universal scope detector — non-empty work_composition +
     * empty resource_name). Surfaced in the BOQ grid description cell
     * as an inline (i) hint with a bullet-list popover.
     */
    scope_of_work?: string[];
    [key: string]: unknown;
  };
}

/* ── AI Chat types ──────────────────────────────────────────────────── */

export interface AIChatContext {
  project_name: string;
  currency: string;
  standard: string;
  existing_positions_count: number;
}

export interface AIChatRequest {
  message: string;
  context: AIChatContext;
  locale?: string;
}

export interface AIChatItem {
  ordinal: string;
  description: string;
  unit: string;
  quantity: number;
  unit_rate: number;
  total: number;
}

export interface AIChatResponse {
  items: AIChatItem[];
  /** Assistant's natural-language answer — present for any non-empty model
   *  output (knowledge questions get a real answer here, not just items). */
  reply?: string;
  message: string;
}

/* ── Per-position AI copilot types ───────────────────────────────────── */

/**
 * A single concrete change the copilot proposes for one BOQ position. Every
 * priced action is catalog-sourced — ``source`` carries the cost row's
 * code/description. Chat never writes: every action arrives ``needs_review``
 * and lands only when the estimator accepts it through the review endpoint.
 * ``confidence`` (0..1) is shown and decides what the review list preselects.
 * ``auto_applied`` only appears in threads stored before 18.1.
 *
 * ``payload`` carries the after-state and ``before`` the prior values, so the
 * dock can render a clean before -> after diff AND the editor can mirror the
 * change into the local cache + undo stack without re-deriving it.
 */
export type CopilotActionType =
  | 'update_description'
  | 'set_quantity'
  | 'set_unit_rate'
  | 'add_resources';

export type CopilotActionStatus =
  | 'auto_applied'
  | 'needs_review'
  | 'applied'
  | 'dismissed'
  | 'failed';

/** One catalog-sourced resource line proposed by an ``add_resources`` action. */
export interface CopilotResource {
  name: string;
  type: string;
  unit: string;
  quantity: number;
  unit_rate: number;
  code?: string;
  currency?: string;
}

export interface CopilotAction {
  action_type: CopilotActionType;
  /**
   * The after-state. Shape depends on ``action_type``:
   *  - update_description -> { description: string }
   *  - set_quantity       -> { quantity: number; unit?: string }
   *  - set_unit_rate      -> { unit_rate: number; currency?: string }
   *  - add_resources      -> { resources: CopilotResource[] }
   */
  payload: Record<string, unknown>;
  /** Prior values for the touched fields — drives the diff + undo oldData. */
  before: Record<string, unknown>;
  /** Model/catalog confidence (0..1). >= 0.85 is preselected for review. */
  confidence: number;
  /** Catalog provenance — code + human label of the source cost row. */
  source: { code?: string; description?: string } | null;
  status: CopilotActionStatus;
  /** Human-readable failure note when ``status === 'failed'`` (empty otherwise). */
  error?: string;
}

export interface CopilotMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  /** Actions attached to an assistant turn — null/absent for plain chat. */
  actions: CopilotAction[] | null;
  created_at: string;
}

/** POST chat response: the assistant turn plus the actions it produced. */
export interface CopilotChatResponse {
  assistant_message: CopilotMessage;
  actions: CopilotAction[];
}

/** POST apply response: the updated position plus the action (status flipped). */
export interface CopilotApplyResponse {
  position: Position;
  action: CopilotAction;
}

/** POST review response: the position after the accepted actions, plus the
 *  assistant turn with each action's new status. */
export interface CopilotReviewResponse {
  position: Position;
  message: CopilotMessage;
}

/** One assistant turn still holding needs_review proposals on a BOQ -
 *  returned by GET /boqs/{id}/copilot-pending/ for the aggregate drawer. */
export interface BoqCopilotPendingGroup {
  position_id: string;
  ordinal: string;
  description: string;
  unit: string;
  message_id: string;
  actions: CopilotAction[];
}

/* ── Cost Breakdown types ─────────────────────────────────────────── */

export interface CostBreakdownCategory {
  type: string;
  amount: number;
  percentage: number;
  item_count: number;
}

export interface CostBreakdownMarkup {
  name: string;
  percentage: number;
  amount: number;
}

export interface CostBreakdownResource {
  name: string;
  type: string;
  total_cost: number;
  positions_count: number;
}

export interface CostBreakdownResponse {
  boq_id: string;
  grand_total: number;
  direct_cost: number;
  categories: CostBreakdownCategory[];
  markups: CostBreakdownMarkup[];
  top_resources: CostBreakdownResource[];
}

/* ── Price Analysis types (per-position unit-rate build-up) ───────── */

/**
 * The name of a presentation preset, as the backend spells it.
 *
 * This used to be the union `'international' | 'efb'`, a hand-kept copy of a
 * table that lives in `price_breakdown/presets.py`. The backend has six
 * presets and has had them for as long as this file has existed: the two named
 * here plus the UK detailed rate, the US bid breakdown, the Hungarian anyag/dij
 * split and a generic cost-plus sheet. Naming two of the six did not make the
 * other four unsupported, it made them unreachable, which is worse because
 * nothing anywhere said so. The list now comes from
 * `getPriceAnalysisPresets`, so a preset added on the server is offered here
 * without an edit.
 */
export type PriceAnalysisPreset = string;

/** One resource kind as a preset words and orders it. */
export interface PriceAnalysisPresetKind {
  kind: string;
  label: string;
  i18n_key: string;
}

/**
 * A preset as the backend describes itself (`Preset.to_dict`).
 *
 * `kinds` is in the preset's own display order, and the order carries meaning
 * rather than being a rendering detail: the Hungarian sheet opens with
 * material rather than labour, because that is the column order a Hungarian
 * client reads a tender against. Render the categories in this order rather
 * than in the order `kind_totals` happens to arrive in.
 *
 * `label` and each kind's `label` are English defaults to pass as
 * `defaultValue` beside the matching `i18n_key`. One limit is worth knowing:
 * the kind keys (`price_breakdown.kind.material`) are preset-independent while
 * these labels are not, so where a locale translates the generic key, the
 * translation wins and the preset's own market wording is not shown. That is
 * the backend's contract today and not something this file decides.
 */
export interface PriceAnalysisPresetInfo {
  name: PriceAnalysisPreset;
  label: string;
  label_i18n_key: string;
  region: string;
  kinds: PriceAnalysisPresetKind[];
  line_i18n_keys: Record<string, string>;
}

/** The preset table, as the presets endpoint answers with it. */
export interface PriceAnalysisPresetsResponse {
  presets: PriceAnalysisPresetInfo[];
}

/**
 * One resource line of the build-up, costed per ONE unit of the position.
 *
 * Every money and quantity field is a Decimal rendered as a JSON string
 * ("108.00"), the platform-wide wire contract - coerce with `toNum` before
 * any arithmetic. `kind_i18n_key` is minted by the backend as
 * `price_breakdown.kind.<kind>`; use it rather than a parallel key.
 */
export interface PriceAnalysisComponent {
  kind: string;
  kind_i18n_key: string;
  description: string;
  unit: string;
  quantity: string;
  unit_cost: string;
  amount: string;
}

/**
 * The EFB (Einheitliche Formblaetter) grouping, present only when the request
 * asked for `preset=efb`.
 *
 * `rows[].label` carries the German form wording ("Lohnkosten (221)",
 * "Nachunternehmerleistungen (222)", "Stoffkosten (223)"). That is the name of
 * a field on a German procurement form, in the same class as a GAEB or DIN 276
 * heading, so it is rendered verbatim and is deliberately not translated.
 * All six rows are always present, zero amounts included, because a Formblatt
 * has fixed rows.
 */
export interface PriceAnalysisEfbRow {
  kind: string;
  label: string;
  amount: string;
}

export interface PriceAnalysisEfb {
  position_ref: string;
  unit: string;
  currency: string;
  rows: PriceAnalysisEfbRow[];
  direct_unit_cost: string;
  overhead_amount: string;
  risk_amount: string;
  profit_amount: string;
  unit_rate: string;
}

/**
 * The full unit-price breakdown of one position.
 *
 * `kind_totals` always carries all six resource kinds, zeros included, so a
 * reader that renders it unfiltered draws four empty rows on an ordinary
 * labour-plus-material position.
 */
export interface PriceAnalysisResponse {
  position_ref: string;
  description: string;
  unit: string;
  currency: string;
  position_quantity: string;
  components: PriceAnalysisComponent[];
  kind_totals: Record<string, string>;
  kind_i18n_keys: Record<string, string>;
  i18n_keys: Record<string, string>;
  direct_unit_cost: string;
  overhead_pct: string;
  overhead_amount: string;
  risk_pct: string;
  risk_amount: string;
  profit_pct: string;
  profit_amount: string;
  unit_rate: string;
  position_total: string;
  /**
   * The preset this sheet was rendered in.
   *
   * Present on every response, and the only way to learn the answer when the
   * request deliberately did not name a preset: apart from the `efb` block,
   * nothing in this payload differs between presets, so a reader could not
   * otherwise tell a Hungarian sheet from an international one.
   */
  preset: PriceAnalysisPresetInfo;
  efb?: PriceAnalysisEfb;
  /** What the stored resource split was applied FROM. 'norm' carries the
   *  УСН шифър + name; 'precedent' carries the observed анализ's own name
   *  + source document (a precedent leaves no norm_jifwr). null when the
   *  split was written by hand. */
  norm_source?: {
    kind: 'norm' | 'precedent';
    jifwr?: string;
    id?: string;
    name?: string | null;
    unit?: string | null;
    source_doc?: string | null;
    instance_count?: number | null;
  } | null;
}

/* ── Resource Summary types ────────────────────────────────────────── */

export interface ResourcePositionRef {
  position_id: string;
  resource_idx: number;
}

export interface ResourceSummaryItem {
  name: string;
  type: string;
  unit: string;
  total_quantity: number;
  avg_unit_rate: number;
  total_cost: number;
  positions_used: number;

  /**
   * Variant catalog cached on at least one underlying resource slot.  When
   * present (>= 2 entries), the ResourceSummary row surfaces a re-pick pill
   * that opens the same VariantPicker used in the BOQ grid; ``Apply`` fans
   * the new variant out to every entry in ``position_refs``.
   */
  available_variants?: CostVariant[] | null;
  variant_stats?: VariantStats | null;
  /**
   * Variant label currently chosen across positions.  ``"__mixed__"`` when
   * positions disagree (e.g. some picked ``C30/37``, others ``C25/30``);
   * ``null`` when no explicit pick was made on any position.
   */
  current_variant_label?: string | null;
  /** Auto-default strategy when one was applied uniformly. */
  variant_default?: 'mean' | 'median' | null;
  currency?: string | null;
  /** CWICR resource_code — used to dedupe ▾N pickers across summary rows
   *  that resolve to the same abstract-resource catalog. */
  resource_code?: string | null;
  position_refs?: ResourcePositionRef[];
  /** Issue #106 — Pareto / ABC analysis. Share of this resource over the
   *  total summed cost (0–100). Backend computes after sorting items by
   *  descending cost so cumulative ABC class assignment is well-defined. */
  abc_percentage?: number;
  /** "A" | "B" | "C" — ABC bucket using the conventional 80/15/5 cumulative
   *  thresholds. ``null`` when grand_total is 0 (empty BOQ). */
  abc_class?: 'A' | 'B' | 'C' | null;
}

export interface ResourceTypeSummary {
  count: number;
  total_cost: number;
}

export interface ResourceSummaryResponse {
  total_resources: number;
  by_type: Record<string, ResourceTypeSummary>;
  resources: ResourceSummaryItem[];
  /** Issue #106 — sum of every resource.total_cost in this response. */
  grand_total?: number;
}

/* ── Sensitivity Analysis types ───────────────────────────────────────── */

export interface SensitivityItem {
  ordinal: string;
  description: string;
  total: number;
  share_pct: number;
  impact_low: number;
  impact_high: number;
  /* Probabilistic upgrade (present when method === 'monte_carlo'). */
  variance_contribution_pct?: number | null;
  rank_correlation?: number | null;
  swing_low?: number | null;
  swing_high?: number | null;
}

export interface SensitivityResponse {
  base_total: number;
  variation_pct: number;
  method?: string;
  iterations?: number;
  correlation?: number;
  items: SensitivityItem[];
}

/* ── BOQ Snapshot / Version History types ─────────────────────────────── */

export interface BOQSnapshot {
  id: string;
  boq_id: string;
  name: string;
  description?: string;
  position_count?: number;
  grand_total?: number;
  created_at: string;
  created_by: string | null;
}

export interface BOQSnapshotDetail extends BOQSnapshot {
  snapshot_data: Record<string, unknown>;
}

export interface SnapshotPositionDiff {
  ordinal: string;
  description: string;
  change_type: 'added' | 'removed' | 'changed';
  fields: Record<string, unknown>;
}

export interface SnapshotCompareResponse {
  snapshot_a: BOQSnapshot;
  snapshot_b: BOQSnapshot;
  added: SnapshotPositionDiff[];
  removed: SnapshotPositionDiff[];
  changed: SnapshotPositionDiff[];
  summary: {
    total_a: string;
    total_b: string;
    total_change_amount: string;
    total_change_percent: number;
    positions_added: number;
    positions_removed: number;
    positions_changed: number;
  };
}

/* ── Feature 1: model→BOQ quantity links ─────────────────────────────── */

/** How multiple bound elements combine into one position quantity. */
export type QuantityAggregation = 'sum' | 'max' | 'min' | 'count' | 'first';

/** A persisted live binding between a position field and BIM elements. */
export interface QuantityLink {
  id: string;
  position_id: string;
  boq_id: string;
  model_id: string;
  element_stable_ids: string[];
  quantity_field: string;
  target_field: string;
  aggregation: string;
  status: string;
  source_model_version: string | null;
  last_applied_quantity: string | null;
  last_pulled_at: string | null;
  last_applied_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface CreateQuantityLinkData {
  model_id: string;
  element_stable_ids: string[];
  quantity_field: string;
  target_field?: 'quantity';
  aggregation?: QuantityAggregation;
}

/** One per-position review row produced by the refresh probe. */
export interface QuantityLinkRefreshRow {
  link_id: string;
  position_id: string;
  ordinal: string;
  description: string;
  quantity_field: string;
  target_field: string;
  aggregation: string;
  unit: string;
  old_quantity: string;
  new_quantity: string;
  delta: string;
  changed: boolean;
  status: string;
  contributing_elements: string[];
  missing_element_ids: string[];
  message: string;
}

export interface QuantityLinkRefreshResponse {
  boq_id: string;
  checked: number;
  stale: number;
  rows: QuantityLinkRefreshRow[];
}

export interface QuantityLinkApplyResultRow {
  link_id: string;
  position_id: string;
  ordinal: string;
  applied: boolean;
  old_quantity: string;
  new_quantity: string;
  message: string;
}

export interface QuantityLinkApplyResponse {
  boq_id: string;
  applied: number;
  skipped: number;
  results: QuantityLinkApplyResultRow[];
}

/* ── Feature 2: estimate baseline / line-level compare ───────────────── */

export type CompareChangeType =
  | 'added'
  | 'removed'
  | 'qty_changed'
  | 'rate_changed'
  | 'changed'
  | 'unchanged';

export interface CompareCandidateItem {
  code: string;
  description: string;
  unit: string;
  rate: string;
  currency: string;
  score: string;
  canonized: boolean;
  id_twin?: boolean;
}

export interface ComparePositionRow {
  change_type: CompareChangeType;
  match_key: string;
  reference_code: string | null;
  ordinal: string;
  description: string;
  unit: string;
  old_position_id?: string | null;
  new_position_id?: string | null;
  old_ordinal?: string | null;
  new_ordinal?: string | null;
  old_description?: string | null;
  new_description?: string | null;
  section_title?: string | null;
  old_quantity: string | null;
  new_quantity: string | null;
  old_unit_rate: string | null;
  new_unit_rate: string | null;
  old_total: string | null;
  new_total: string | null;
  old_total_base: string | null;
  new_total_base: string | null;
  currency: string;
  total_delta_base: string;
  rate_delta?: string | null;
  rate_delta_pct?: number | null;
  old_price_basis?: string | null;
  new_price_basis?: string | null;
  old_confidence?: string | null;
  new_confidence?: string | null;
  old_match_code?: string | null;
  new_match_code?: string | null;
  old_match_desc?: string | null;
  new_match_desc?: string | null;
  old_match_source?: string | null;
  new_match_source?: string | null;
  old_median?: number | null;
  new_median?: number | null;
  old_n_canonized?: number | null;
  new_n_canonized?: number | null;
  old_candidates?: CompareCandidateItem[];
  new_candidates?: CompareCandidateItem[];
}

export interface CompareSummary {
  base_currency: string;
  added: number;
  removed: number;
  qty_changed: number;
  rate_changed: number;
  changed: number;
  unchanged: number;
  old_direct_cost_base: string;
  new_direct_cost_base: string;
  direct_cost_delta_base: string;
  direct_cost_delta_pct?: number | null;
  paired_lines?: number;
  exact_rate_matches?: number;
  within_5_pct?: number;
  within_10_pct?: number;
  within_30_pct?: number;
  over_30_pct?: number;
  a_lower_count?: number;
  b_lower_count?: number;
  pearson_r?: number | null;
  median_abs_pct_diff?: number | null;
  mean_abs_pct_diff?: number | null;
}

export interface BOQCompareResponse {
  base_boq_id: string;
  other_boq_id: string;
  base_boq_name: string;
  other_boq_name: string;
  summary: CompareSummary;
  rows: ComparePositionRow[];
}

/* ── AACE Estimate Classification types ──────────────────────────────── */

export interface EstimateClassificationMetrics {
  total_positions: number;
  positions_with_rates: number;
  positions_with_resources: number;
  positions_with_classification: number;
  rate_completeness_pct: number;
  resource_completeness_pct: number;
  classification_completeness_pct: number;
}

export interface EstimateClassificationResponse {
  estimate_class: number;
  class_label: string;
  accuracy_low: string;
  accuracy_high: string;
  definition_level_low: number;
  definition_level_high: number;
  methodology: string;
  metrics: EstimateClassificationMetrics;
}

/* ── Monte Carlo Cost Risk types ─────────────────────────────────────── */

export interface CostRiskHistogramBin {
  bin_start: number;
  bin_end: number;
  count: number;
}

export interface CostRiskDriver {
  ordinal: string;
  description: string;
  contribution_pct: number;
  rank_correlation?: number;
  swing_low?: number;
  swing_high?: number;
}

export interface CostRiskPercentiles {
  p5?: number;
  p10: number;
  p25: number;
  p50: number;
  p75: number;
  p80: number;
  p90: number;
  p95?: number;
}

export interface CostRiskCdfPoint {
  cost: number;
  cumulative_prob: number;
}

export interface CostRiskResponse {
  iterations: number;
  /* Money fields arrive as Decimal-as-strings on the wire (v3 §10). */
  base_total: number;
  mean?: number;
  std_dev?: number;
  cv_pct?: number;
  percentiles: CostRiskPercentiles;
  contingency_p80: number;
  contingency_pct: number;
  recommended_budget: number;
  target_confidence?: number;
  prob_within_base?: number;
  correlation?: number;
  seed?: number;
  convergence_status?: string;
  convergence_margin_pct?: number;
  histogram: CostRiskHistogramBin[];
  cdf?: CostRiskCdfPoint[];
  risk_drivers: CostRiskDriver[];
}

/* ── AI Classification types ─────────────────────────────────────────── */

export interface ClassificationSuggestion {
  standard: string;
  code: string;
  label: string;
  confidence: number;
}

export interface ClassifyResponse {
  suggestions: ClassificationSuggestion[];
}

/* ── AI Rate Suggestion types ────────────────────────────────────────── */

export interface RateMatch {
  code: string;
  description: string;
  rate: number;
  region: string;
  score: number;
}

export interface SuggestRateResponse {
  suggested_rate: number;
  confidence: number;
  source: string;
  matches: RateMatch[];
}

/* ── Anomaly Detection types ─────────────────────────────────────────── */

export interface PricingAnomaly {
  position_id: string;
  field: string;
  current_value: number;
  market_range: { p25: number; median: number; p75: number };
  severity: 'warning' | 'error';
  message: string;
  suggestion: number;
}

export interface AnomalyCheckResponse {
  anomalies: PricingAnomaly[];
  positions_checked: number;
}

/* ── AI Cost Finder types ─────────────────────────────────────────── */

export interface CostItemSearchResult {
  id: string;
  code: string;
  description: string;
  unit: string;
  rate: number;
  region: string;
  score: number;
  classification: Record<string, string>;
  components: { description: string; unit: string; rate: number }[];
  currency: string;
}

export interface CostItemSearchResponse {
  results: CostItemSearchResult[];
  total_found: number;
  query_embedding_ms: number;
  search_ms: number;
}

/* ── Paginated cost search (used by CostDatabaseSearchModal) ─────────── */

/**
 * One row in the paginated /v1/costs/ search response.  Mirrors the public
 * CostItemResponse on the backend and intentionally re-types only the fields
 * the modal renders — extra metadata (variant_stats, full_label, etc.) flows
 * through ``metadata_`` opaquely.
 */
export interface CostSearchItem {
  id: string;
  code: string;
  description: string;
  unit: string;
  rate: number;
  /** The unit rate a bill line receives when this item is added: the sum of
   *  its components. ``null`` when the item has no components (it lands at
   *  ``rate``) or a variant still to pick. */
  buildup_rate?: number | null;
  /** Hazardous materials the item is made of, as ids (``asbestos``). The
   *  search ranks such items after ordinary hits; the picker badges them. */
  hazards?: string[];
  currency?: string;
  region: string | null;
  classification: Record<string, string>;
  components: CostItemComponent[];
  /** How many components the item has. A ``lite`` list row empties
   *  ``components`` and keeps only this count. */
  components_count?: number;
  /** Opaque CWICR metadata (variants, variant_stats, etc.) — type-erased. */
  metadata_?: Record<string, unknown>;
}

/**
 * Search params accepted by ``fetchCostSearch``.  ``classification_path`` is
 * a slash-joined breadcrumb (e.g. ``"Buildings/Concrete"``) the backend
 * resolves against ``classification.collection / department / section /
 * subsection``.  When ``cursor`` is supplied, ``offset`` is ignored.
 */
export interface CostSearchParams {
  region?: string;
  q?: string;
  unit?: string;
  source?: string;
  classification_path?: string;
  cursor?: string | null;
  limit?: number;
}

/**
 * Paginated response shape — matches ``CostSearchPaginatedResponse`` on the
 * backend.  ``total`` is only populated on the first page (no cursor).
 *
 * For backwards compatibility with the legacy offset-paginated endpoint, the
 * fetcher tolerates the older shape (no ``next_cursor`` / ``has_more``) and
 * synthesises sensible defaults.
 */
export interface CostSearchPage {
  items: CostSearchItem[];
  next_cursor: string | null;
  has_more: boolean;
  /** Only set on the first page. */
  total: number | null;
}

/** One node in the cost-database category tree. Recursive but bounded to 4 depths. */
export interface CategoryTreeNode {
  name: string;
  count: number;
  children: CategoryTreeNode[];
}

/**
 * Fetch one page of cost search results.  Tolerant to the legacy non-paginated
 * shape so the modal keeps working while the backend agent rolls out the new
 * keyset endpoint.
 */
export async function fetchCostSearch(
  params: CostSearchParams,
): Promise<CostSearchPage> {
  const qs = new URLSearchParams();
  qs.set('limit', String(params.limit ?? 50));
  if (params.region) qs.set('region', params.region);
  if (params.q && params.q.length >= 2) {
    qs.set('q', params.q);
    qs.set('semantic', 'true');
  }
  if (params.unit) qs.set('unit', params.unit);
  if (params.source) qs.set('source', params.source);
  if (params.classification_path) qs.set('classification_path', params.classification_path);
  if (params.cursor) qs.set('cursor', params.cursor);
  // Slim rows: a CWICR row's component breakdown and variant catalogues run
  // to tens of kilobytes each and the list renders neither (it shows the
  // variant count from ``metadata_.variant_stats``, which the slim row keeps).
  // The modal's add flow reads the picked items in full from
  // ``GET /v1/costs/{id}`` before it builds resources or opens a picker.
  qs.set('lite', '1');

  const raw = await apiGet<{
    items: CostSearchItem[];
    next_cursor?: string | null;
    has_more?: boolean;
    total?: number | null;
    limit?: number;
    offset?: number;
  }>(`/v1/costs/?${qs.toString()}`);

  // ``rate`` is a Decimal on the server and arrives as a JSON string
  // ("4465.43"). Coerce it here, once, so every consumer can treat it as the
  // number the type promises: the modal's "No rate" badge, its selection
  // preview and the add flow's fallback rate all read it as a number, and a
  // string made every priced row look unpriced.
  const items = (raw.items ?? []).map((item) => ({
    ...item,
    rate: toNum(item.rate as number | string | null | undefined),
    buildup_rate:
      item.buildup_rate == null ? null : toNum(item.buildup_rate as number | string),
  }));
  const limit = raw.limit ?? params.limit ?? 50;
  const next_cursor = raw.next_cursor ?? null;

  // Tolerate legacy offset-paginated shape.  When the backend hasn't shipped
  // the keyset endpoint yet, derive ``has_more`` from the row count vs limit.
  const has_more =
    typeof raw.has_more === 'boolean' ? raw.has_more : items.length >= limit;

  // ``total`` is only meaningful on the first page (no cursor in the request).
  // Honour ``null`` from the backend; fall back to legacy ``total``.
  const total =
    params.cursor == null
      ? raw.total ?? null
      : null;

  return { items, next_cursor, has_more, total };
}

/** Fetch the category tree for a region.  Pass empty string to fetch globally.
 *
 *  ``depth`` (1..4) limits how many classification levels the backend
 *  aggregates — the BOQ "From Database" modal opens with ``depth=2`` to
 *  paint the sidebar within ~150 ms even on cold catalogs, and the full
 *  4-level tree is fetched lazily on idle to fill in deeper drill-downs.
 *  ``parentPath`` scopes the aggregation to a sub-branch, used when the
 *  user expands a depth=2 leaf and we need its grandchildren.
 */
export function fetchCategoryTree(
  region?: string,
  depth?: number,
  parentPath?: string,
): Promise<CategoryTreeNode[]> {
  const qs = new URLSearchParams();
  if (region) qs.set('region', region);
  if (typeof depth === 'number') qs.set('depth', String(depth));
  if (parentPath) qs.set('parent_path', parentPath);
  const suffix = qs.toString();
  return apiGet<CategoryTreeNode[]>(
    `/v1/costs/category-tree/${suffix ? `?${suffix}` : ''}`,
  );
}

/* ── API client ──────────────────────────────────────────────────────── */

export const boqApi = {
  /* BOQ CRUD */
  list: (projectId: string) => apiGet<BOQ[]>(`/v1/boq/boqs/?project_id=${projectId}`),
  /**
   * The bill register of several projects in one request, keyed by project id.
   * Each project's rows are what `GET /boqs/?project_id=` returns for it, with
   * the page (50 bills by default) cut per project. Every readable project is
   * a key. An archived or unreadable project is left out: read which with
   * {@link skippedBoqListProjectIds}. An id that names no project refuses the
   * whole call (404) and the error body names it: read it with
   * {@link failedBoqListProjectIds}.
   */
  listForProjects: (projectIds: string[]) =>
    apiPost<Record<string, BOQListRow[]>, { project_ids: string[] }>(
      '/v1/boq/boqs/by-projects/',
      { project_ids: projectIds },
      { readOnly: true },
    ),
  get: (boqId: string) => apiGet<BOQWithPositions>(`/v1/boq/boqs/${boqId}`),
  create: (data: CreateBOQData) => apiPost<BOQ>('/v1/boq/boqs/', data),
  // 404 is declared expected: a bill that is already gone is the state a
  // delete asks for (another tab, another user, a second click on a row
  // that had not left the screen), and the one caller - the register -
  // treats it as done. It still throws; it just stays out of the error diary.
  deleteBoq: (boqId: string) =>
    apiDelete(`/v1/boq/boqs/${boqId}`, undefined, { expectedStatuses: [404] }),

  /* Duplicate */
  duplicateBoq: (boqId: string) => apiPost<BOQ>(`/v1/boq/boqs/${boqId}/duplicate/`, {}),

  /* What-if scenario — clone + optional rate adjustment, linked to baseline. */
  createScenario: (boqId: string, data: ScenarioCreateData) =>
    apiPost<BOQ, ScenarioCreateData>(`/v1/boq/boqs/${boqId}/scenarios/`, data),
  duplicatePosition: (posId: string) =>
    apiPost<Position>(`/v1/boq/positions/${posId}/duplicate/`, {}),

  /* Issue #136 — server-enforced structural limits (max nesting depth). */
  getLimits: () => apiGet<BOQLimits>('/v1/boq/limits/'),

  /* Section — Issue #136: optional parent_id nests a section under another. */
  addSection: (
    boqId: string,
    data: { ordinal: string; description: string; parent_id?: string | null },
  ) => apiPost<Position>(`/v1/boq/boqs/${boqId}/sections/`, { boq_id: boqId, ...data }),

  /* Position CRUD */
  // Resolve which BOQ owns a position id. Reuses the existing GET-by-id
  // endpoint (returns the full PositionResponse incl. boq_id) so a deep
  // link like /boq?positionId=<id> can redirect to the right editor.
  getPosition: (posId: string) => apiGet<Position>(`/v1/boq/positions/${posId}`),
  addPosition: (data: CreatePositionData) =>
    apiPost<Position>(`/v1/boq/boqs/${data.boq_id}/positions/`, data),
  updatePosition: (posId: string, data: UpdatePositionData) =>
    apiPatch<Position>(`/v1/boq/positions/${posId}`, data),

  /**
   * Same-BOQ siblings a committed rate could be copied onto - the
   * "apply to identical lines too?" dialog data. Read-only; the apply
   * goes through the ordinary `bulkUpdatePositions` `direct_rate` path.
   */
  propagationCandidates: (posId: string) =>
    apiGet<PropagationCandidatesResponse>(`/v1/boq/positions/${posId}/propagation-candidates/`),

  /**
   * Work out a quantity from take-off lines without saving anything.
   *
   * The server evaluates each formula, totals the signed contributions and
   * says how the total compares with the quantity the position holds today.
   * Nothing is written: saving is a normal position PATCH carrying the new
   * `quantity` and the lines under `metadata.measurement`, which is why there
   * is no save endpoint to call here.
   *
   * `strict: false` is deliberate and is what makes this usable while typing.
   * In strict mode one bad formula raises and the whole sheet returns nothing;
   * non-strict keeps the bad line with its own error and a quantity of zero,
   * so a typo in row four does not blank rows one to three.
   *
   * The preset is left to the server, which resolves it from the project's
   * country: REB 23.003 in Germany, OENORM A 2063 in Austria, the neutral one
   * everywhere else. Passing one from here would mean this panel deciding
   * which market's rules a sheet is written under, which is the project's
   * property and not the panel's.
   */
  computeMeasurement: (posId: string, body: { lines: MeasurementLineInput[]; unit?: string }) =>
    apiPost<MeasurementSheet>(`/v1/boq/positions/${posId}/measurement/compute/`, {
      ...body,
      strict: false,
    }),

  /** Read the sheet saved on a position. `stored` is false when there is none. */
  getMeasurement: (posId: string) =>
    apiGet<MeasurementSheet>(`/v1/boq/positions/${posId}/measurement/`),

  /**
   * v3.12.0 Stream A — bulk update positions.
   * Sends one PATCH covering every selected position id; the server
   * applies the same direct-set / rate-factor / quantity-factor mutation
   * to every row and writes a single umbrella activity-log entry.
   */
  bulkUpdatePositions: (boqId: string, data: BulkPositionUpdateData) =>
    apiPatch<BulkUpdateResult, BulkPositionUpdateData>(
      `/v1/boq/boqs/${boqId}/positions/bulk-update/`,
      data,
    ),

  /**
   * v3.12.0 Stream A — restore a single field on a position from a prior
   * `BOQActivityLog` entry. The backend writes through the normal update
   * path so totals recompute, validation resets, and the version bumps.
   */
  restorePositionField: (boqId: string, positionId: string, data: RestoreFieldData) =>
    apiPost<RestoreFieldResponse, RestoreFieldData>(
      `/v1/boq/boqs/${boqId}/positions/${positionId}/restore-field/`,
      data,
    ),
  /**
   * Re-pick the variant on an existing resource row.  Backend reads the
   * cached ``available_variants`` array on the resource entry, finds the
   * variant whose label matches ``variantCode``, and patches that
   * resource's unit_rate + variant_snapshot.  Other resources untouched.
   *
   * Added in v2.6.26 alongside the per-resource re-pick UI on
   * ``EditableResourceRow``.
   */
  repickResourceVariant: (posId: string, resourceIdx: number, variantCode: string) =>
    apiPatch<Position>(
      `/v1/boq/positions/${posId}/resources/${resourceIdx}/variant/`,
      { variant_code: variantCode },
    ),
  /**
   * Delete a position. For a section/sub-section, pass
   * ``{ cascade: true }`` so the backend recursively removes every
   * descendant (nested sub-sections + their positions). Without it the
   * backend returns 409 when the section still has children, which the
   * UI used to swallow — making sub-section deletion silently no-op.
   */
  deletePosition: (posId: string, opts?: { cascade?: boolean }) =>
    apiDelete(`/v1/boq/positions/${posId}${opts?.cascade ? '?cascade=true' : ''}`),

  /* ── Linked positions (Issue #127 — reuse the same code) ──────────── */
  /** List every member of this position's reference-code link group. */
  getPositionLinks: (posId: string) =>
    apiGet<PositionLinksResponse>(`/v1/boq/positions/${posId}/links/`),
  /** Value-preserving detach: keeps the code & current values, stops
   *  following the master, may promote another instance to master.
   *  Returns the updated PositionResponse. */
  unlinkPosition: (posId: string) =>
    apiPost<Position>(`/v1/boq/positions/${posId}/unlink/`, {}),

  /* ── Resource code reuse (Issue #133) ─────────────────────────────── */
  /** Project-wide lookup: is this resource code already in use? Returns
   *  the existing resource's reusable definition (no quantity) so the
   *  manual-resource form can offer "insert existing" vs "change code". */
  lookupResourceByCode: (projectId: string, code: string) =>
    apiGet<ResourceCodeLookupResponse>(
      `/v1/boq/projects/${projectId}/resource-by-code/?code=${encodeURIComponent(code)}`,
    ),

  /* Position reorder (drag-and-drop) */
  reorderPositions: (boqId: string, positionIds: string[]) =>
    apiPost<{ ok: boolean }>(`/v1/boq/boqs/${boqId}/positions/reorder/`, {
      position_ids: positionIds,
    }),

  /* Markups */
  getMarkups: (boqId: string) => apiGet<MarkupsResponse>(`/v1/boq/boqs/${boqId}/markups/`),
  addMarkup: (boqId: string, data: CreateMarkupData) =>
    apiPost<Markup>(`/v1/boq/boqs/${boqId}/markups/`, data),
  updateMarkup: (boqId: string, markupId: string, data: UpdateMarkupData) =>
    apiPatch<Markup>(`/v1/boq/boqs/${boqId}/markups/${markupId}`, data),
  deleteMarkup: (boqId: string, markupId: string) =>
    apiDelete(`/v1/boq/boqs/${boqId}/markups/${markupId}`),
  applyDefaults: (boqId: string, region: string) =>
    apiPost<Markup[]>(`/v1/boq/boqs/${boqId}/markups/apply-defaults/?region=${encodeURIComponent(region)}`, {}),

  /* Activity */
  getActivity: async (boqId: string): Promise<ActivityResponse> => {
    const raw = await apiGet<{
      items: Array<{
        id: string;
        boq_id: string;
        user_id: string;
        action: string;
        description: string;
        target_type?: string;
        target_id?: string | null;
        changes?: Record<string, unknown>;
        metadata_?: Record<string, unknown>;
        metadata?: Record<string, unknown>;
        created_at: string;
      }>;
      total: number;
    }>(`/v1/boq/boqs/${boqId}/activity/`);
    return {
      activities: (raw.items ?? []).map((item) => ({
        id: item.id,
        boq_id: item.boq_id ?? boqId,
        action: item.action as ActivityAction,
        description: item.description,
        details: item.changes ?? item.metadata_ ?? item.metadata ?? {},
        created_at: item.created_at,
        user_name: undefined,
        // v3.12.0 — surface target identity so the per-cell restore UI can
        // call the position-scoped endpoint with the right ids.
        target_type: item.target_type,
        target_id: item.target_id ?? null,
      })),
      total: raw.total ?? 0,
    };
  },
  getProjectActivity: (projectId: string, limit = 10) =>
    apiGet<{ items: ProjectActivityEntry[]; total: number }>(
      `/v1/boq/projects/${projectId}/activity/?limit=${limit}`,
    ),

  /* Cost autocomplete — uses vector semantic search when available */
  autocomplete: (q: string, limit = 8, region?: string) => {
    const params = new URLSearchParams({ q, limit: String(limit), semantic: 'true' });
    if (region) params.set('region', region);
    return apiGet<CostAutocompleteItem[]>(`/v1/costs/autocomplete/?${params.toString()}`);
  },

  /* AI Chat */
  aiChat: (boqId: string, data: AIChatRequest) =>
    apiPost<AIChatResponse>(`/v1/boq/boqs/${boqId}/ai-chat/`, data),

  /* ── Per-position AI copilot ──────────────────────────────────────── */
  /**
   * Replay the persisted chat history for a position. The backend returns a
   * bare ``CopilotMessage[]``; we tolerate the ``{ messages: [...] }`` envelope
   * too so the dock keeps working whichever shape the backend settles on.
   */
  positionCopilotHistory: async (positionId: string): Promise<CopilotMessage[]> => {
    const raw = await apiGet<CopilotMessage[] | { messages?: CopilotMessage[] }>(
      `/v1/boq/positions/${positionId}/copilot/`,
    );
    if (Array.isArray(raw)) return raw;
    return raw?.messages ?? [];
  },
  /** Send one user turn — returns the assistant turn plus its actions. */
  positionCopilotChat: (positionId: string, message: string) =>
    apiPost<CopilotChatResponse, { message: string }>(
      `/v1/boq/positions/${positionId}/copilot/`,
      { message },
      // The server budget is AI_TIMEOUT=240s and real self-hosted models
      // (kimi-k3 ~2-3 min per turn) routinely cross the 90s default, so the
      // client aborted every call while the backend still persisted the
      // answer - an error toast on a request that actually succeeded.
      // longRunning (900s) sits well above the server's own budget; the
      // path also matches _HEAVY_PATH_RE, the flag stays explicit here.
      { longRunning: true },
    ),
  /** Human-confirmed apply of a single ``needs_review`` action (server write). */
  positionCopilotApply: (positionId: string, action: CopilotAction) =>
    apiPost<CopilotApplyResponse, { action: CopilotAction }>(
      `/v1/boq/positions/${positionId}/copilot/apply`,
      { action },
    ),
  /**
   * Accept and reject actions of one assistant turn by index. The server
   * applies the accepted ones from what it stored with the turn and marks the
   * rejected ones dismissed; indices in neither list stay pending.
   */
  positionCopilotReview: (
    positionId: string,
    messageId: string,
    accept: number[],
    reject: number[],
  ) =>
    apiPost<
      CopilotReviewResponse,
      { message_id: string; accept: number[]; reject: number[] }
    >(`/v1/boq/positions/${positionId}/copilot/review`, {
      message_id: messageId,
      accept,
      reject,
    }),
  /**
   * Every assistant turn still holding ``needs_review`` proposals across a
   * BOQ - server truth for the aggregate review drawer, so a finished AI
   * search can be reopened after a reload instead of living in page state.
   */
  boqCopilotPending: (boqId: string) =>
    apiGet<BoqCopilotPendingGroup[]>(`/v1/boq/boqs/${boqId}/copilot-pending/`),

  /* Recalculate rates from resource breakdowns */
  recalculateRates: (boqId: string) =>
    apiPost<{ updated: number; skipped: number; total: number }>(
      `/v1/boq/boqs/${boqId}/recalculate-rates/`,
      {},
    ),

  /* Resource Summary */
  getResourceSummary: (boqId: string) =>
    apiGet<ResourceSummaryResponse>(`/v1/boq/boqs/${boqId}/resource-summary/`),

  /* Cost Breakdown */
  getCostBreakdown: (boqId: string) =>
    apiGet<CostBreakdownResponse>(`/v1/boq/boqs/${boqId}/cost-breakdown/`),

  /* The presentation presets the backend can render a price analysis in. */
  getPriceAnalysisPresets: () =>
    apiGet<PriceAnalysisPresetsResponse>('/v1/boq/price-analysis/presets/'),

  /* Price Analysis: how ONE position's unit rate is built up.
   *
   * Passing no preset is a request, not an omission: it asks the server to
   * read the project's own country and answer in that market's shape. Sending
   * `preset=international` by default is what this did before, and it meant a
   * Hungarian estimator got the international single-rate sheet on a project
   * the platform already knew was Hungarian. The response says which preset
   * was applied either way. */
  getPriceAnalysis: (positionId: string, preset?: PriceAnalysisPreset | null) =>
    apiGet<PriceAnalysisResponse>(
      `/v1/boq/positions/${encodeURIComponent(positionId)}/price-analysis/` +
        (preset ? `?preset=${encodeURIComponent(preset)}` : ''),
    ),

  /* The same analysis as a Markdown document, which is how a German bidder
   * hands the Preisblatt over. The preset travels with it: `render_markdown`
   * takes its headings from the preset, so downloading the EFB sheet while
   * looking at the international view would hand over the wrong wording.
   *
   * Pass the preset the reader is actually looking at, including the one the
   * server chose for them; omitting it here would have the server resolve the
   * market a second time, which agrees today and is one edit away from not. */
  downloadPriceAnalysisMarkdown: (
    positionId: string,
    preset?: PriceAnalysisPreset | null,
    positionRef?: string,
  ) => {
    const safe = (positionRef || 'position').replace(/[/\s]/g, '_');
    return downloadWithAuth(
      `${API_BASE}/v1/boq/positions/${encodeURIComponent(positionId)}/price-analysis/` +
        `?format=markdown` +
        (preset ? `&preset=${encodeURIComponent(preset)}` : ''),
      `price_analysis_${safe}.md`,
    );
  },

  /* Norm-derived analysis: the УСН recipe behind a position.
   *
   * GET returns scored шифър candidates plus, once one is chosen, the
   * exploded recipe with per-resource rate status - priced lines carry the
   * mapped rate, ambiguous/unresolved ones carry their shortlist and a null
   * rate so the operator supplies it rather than the UI inventing one.
   * POST applies a chosen шифър plus any operator-entered rates: the server
   * recomputes quantities itself, writes `metadata.resources`, and learns
   * each supplied rate as an operator pick in the resource map. */
  getNormAnalysis: (positionId: string, jifwr?: string | null) =>
    apiGet<NormAnalysisResponse>(
      `/v1/boq/positions/${encodeURIComponent(positionId)}/norm-analysis/` +
        (jifwr ? `?jifwr=${encodeURIComponent(jifwr)}` : ''),
    ),

  applyNormAnalysis: (positionId: string, body: NormAnalysisApplyRequest) =>
    apiPost<NormAnalysisApplyResponse, NormAnalysisApplyRequest>(
      `/v1/boq/positions/${encodeURIComponent(positionId)}/norm-analysis/apply`,
      body,
    ),

  /* Operator browse over the whole norm library: the scored candidate
   * list answers the line's text; this answers the operator's own typed
   * query (шифър prefix or words). Picking a result re-GETs the analysis
   * with ?jifwr= so the explosion path is unchanged. */
  searchNorms: (positionId: string, q: string, books?: number[]) =>
    apiGet<{ results: NormCandidate[]; precedents?: NormPrecedentCandidate[] }>(
      `/v1/boq/positions/${encodeURIComponent(positionId)}/norm-analysis/search/` +
        `?q=${encodeURIComponent(q)}` +
        (books?.length ? `&books=${books.join(',')}` : ''),
    ),

  /* The hub's browse/search call: empty q + a book lists the book's
   * norms page by page; a typed q searches the whole library AND the
   * observed-анализи register (precedents key). */
  browseNorms: (
    positionId: string,
    opts: { q?: string; books?: number[]; limit?: number; offset?: number },
  ) =>
    apiGet<{ results: NormCandidate[]; precedents?: NormPrecedentCandidate[] }>(
      `/v1/boq/positions/${encodeURIComponent(positionId)}/norm-analysis/search/` +
        `?q=${encodeURIComponent(opts.q ?? '')}` +
        (opts.books?.length ? `&books=${opts.books.join(',')}` : '') +
        `&limit=${opts.limit ?? 40}&offset=${opts.offset ?? 0}`,
    ),

  /* The 60 norm books for the 'Раздел → книги' override dropdown. */
  listNormBooks: () =>
    apiGet<{ books: NormBook[] }>(`/v1/boq/norm-books/`),

  /* Assembly picker's "Норми анализи" lane: BOQ-scoped browse over BOTH
   * recipe libraries (awarded анализи + УСН norms) with no position yet.
   * Empty q = the evidence-weighted shortlist (most-reused анализи). */
  searchNormRecipes: (q: string, unit?: string, limit = 30) =>
    apiGet<{
      precedents: NormPrecedentCandidate[];
      norms: NormCandidate[];
    }>(
      `/v1/boq/norm-recipes/search/?q=${encodeURIComponent(q)}` +
        (unit ? `&unit=${encodeURIComponent(unit)}` : '') +
        `&limit=${limit}`,
    ),

  /* Pick a recipe -> a new position is created and the canonical
   * norm-analysis apply runs on it (precedent recipe or УСН resrec
   * explosion). 422 carries created_position_id so the caller can
   * finish a gated recipe on the same position. */
  applyNormRecipe: (boqId: string, body: NormRecipeApplyRequest) =>
    apiPost<NormRecipeApplyResponse, NormRecipeApplyRequest>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/positions/from-norm-recipe`,
      body,
    ),

  /* Авто-нормирай и приведи КСС - batch norm/precedent apply over the
   * BOQ's un-normed leaf lines. Chunked: returns ``remaining`` so the
   * caller loops until zero with a live progress readout. */
  autoApplyNormAnalysis: (boqId: string, body: NormAutoApplyRequest) =>
    apiPost<NormAutoApplyResponse, NormAutoApplyRequest>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/auto-apply`,
      body,
    ),

  /* Авто-нормирай as a server-side job (Batch A W4): start (or get the
   * running one back), poll with ``items_from`` = applied items already
   * received, re-attach after a refresh, stop after the current chunk. */
  startAutoNormJob: (boqId: string, body: NormAutoApplyRequest) =>
    apiPost<NormAutoJob, NormAutoApplyRequest>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/auto-apply/jobs`,
      body,
    ),
  getAutoNormJob: (boqId: string, jobId: string, itemsFrom = 0, signal?: AbortSignal) =>
    apiGet<NormAutoJob>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/auto-apply/jobs/${encodeURIComponent(jobId)}?items_from=${itemsFrom}`,
      { signal },
    ),
  getActiveAutoNormJob: (boqId: string) =>
    apiGet<NormAutoJob>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/auto-apply/jobs/active?items_from=0`,
    ),
  cancelAutoNormJob: (boqId: string, jobId: string) =>
    apiPost<NormAutoJob>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/auto-apply/jobs/${encodeURIComponent(jobId)}/cancel`,
    ),
  resolveAutoNormJob: (boqId: string, jobId: string, action: 'keep' | 'discard') =>
    apiPost<NormAutoJob, { action: 'keep' | 'discard' }>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/auto-apply/jobs/${encodeURIComponent(jobId)}/resolve`,
      { action },
    ),
  getAutoNormCheckpoint: (boqId: string, minScore = 0.8) =>
    apiGet<NormAutoCheckpoint>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/auto-apply/checkpoint?min_score=${minScore}`,
    ),

  inspectEopTender: (tenderId: string) =>
    apiGet<EopTenderIntelligenceResponse>(
      `/v1/boq/eop-tender/${encodeURIComponent(tenderId)}/`,
      { timeoutMs: 120_000 },
    ),

  generateTenderPackage: (boqId: string, body: TenderPackageRequestPayload) =>
    apiPost<TenderPackageAuditResponse, TenderPackageRequestPayload>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/tender-package/`,
      body,
      { timeoutMs: 300_000 },
    ),

  downloadTenderPackageZip: (boqId: string, dir: string) =>
    downloadWithAuth(
      `${API_BASE}/v1/boq/boqs/${encodeURIComponent(boqId)}/tender-package/download/?dir=${encodeURIComponent(dir)}`,
      'tender_package.zip',
    ),

  openExportFolder: (folderPath: string) =>
    apiPost<{ opened: boolean; folder_path: string; error?: string }, { folder_path: string }>(
      `/v1/boq/open-export-folder/`,
      { folder_path: folderPath },
    ),

  listAllActiveAcrossProjects: () =>
    apiGet<
      Array<{
        id: string;
        name: string;
        project_id: string;
        project_name: string;
        parent_estimate_id: string | null;
        positions_count: number;
        created_at: string | null;
      }>
    >(`/v1/boq/all-active-boqs/`),

  hotReloadRuntimeCaches: () =>
    apiPost<{ status: string; reloaded: boolean }, Record<string, never>>(
      `/v1/boq/hot-reload/`,
      {},
    ),

  /* Pin a position to operator-picked books ([] = back to the section's
   * anchors). Stored on the position; the next analysis GET scores the
   * chosen book's whole contents against the line. */
  setNormBooks: (positionId: string, books: number[]) =>
    apiPut<{ norm_books: number[]; books_source: string }, { books: number[] }>(
      `/v1/boq/positions/${encodeURIComponent(positionId)}/norm-books/`,
      { books },
    ),

  /* Norm authoring hub: the шифър is allocated server-side (book's next
   * number) - the operator picks the book, never the code. Library norms
   * refuse delete (edit is the correction path). */
  searchNormResources: (q: string, groupId?: number) =>
    apiGet<{ resources: NormResourceRef[] }>(
      `/v1/boq/norm-resources/?q=${encodeURIComponent(q)}` +
        (groupId != null ? `&group_id=${groupId}` : ''),
    ),
  getNorm: (jifwr: string) =>
    apiGet<NormDetail>(`/v1/boq/norms/${encodeURIComponent(jifwr)}`),
  createNorm: (body: NormCreatePayload) =>
    apiPost<NormDetail, NormCreatePayload>('/v1/boq/norms/', body),
  updateNorm: (jifwr: string, body: NormUpdatePayload) =>
    apiPut<NormDetail, NormUpdatePayload>(
      `/v1/boq/norms/${encodeURIComponent(jifwr)}`,
      body,
    ),
  deleteNorm: (jifwr: string) =>
    apiDelete(`/v1/boq/norms/${encodeURIComponent(jifwr)}`),
  updateNormResource: (kod: string, groupId: number, body: NormResourceUpdate) =>
    apiPut<NormResourceRef & { origin: string; edited: boolean }, NormResourceUpdate>(
      `/v1/boq/norm-resources/${encodeURIComponent(kod)}/${groupId}`,
      body,
    ),

  /* The bill's Показатели: flat часова ставка + the СЕК percentages that
   * drive the derived sheet's legal formula. An empty map clears it. */
  getNormParams: (boqId: string) =>
    apiGet<{ params: NormParams; set: boolean }>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-params/`,
    ),

  putNormParams: (boqId: string, body: NormParams) =>
    apiPut<{ params: NormParams; set: boolean }, NormParams>(
      `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-params/`,
      body,
    ),

  /* The applied УСН analyses as a СЕК анализ workbook (xlsx download). */
  normAnalysisExportUrl: (boqId: string) =>
    `/v1/boq/boqs/${encodeURIComponent(boqId)}/norm-analysis/export.xlsx`,

  /* AACE Estimate Classification */
  getClassification: (boqId: string) =>
    apiGet<EstimateClassificationResponse>(`/v1/boq/boqs/${boqId}/classification/`),

  /* Sensitivity Analysis */
  getSensitivity: (boqId: string, variationPct = 10) =>
    apiGet<SensitivityResponse>(
      `/v1/boq/boqs/${boqId}/sensitivity/?variation_pct=${variationPct}`,
    ),

  /* Monte Carlo Cost Risk */
  getCostRisk: (boqId: string, correlation?: number) => {
    const qs = correlation == null ? '' : `?correlation=${correlation}`;
    return apiGet<CostRiskResponse>(`/v1/boq/boqs/${boqId}/cost-risk/${qs}`);
  },

  /* Statistics — aggregated BOQ metrics.
   * Money fields (direct_cost / grand_total / avg_unit_rate) follow the
   * Decimal-as-string wire contract (v3 §10) - parse with Number()/a money
   * helper at the call site, never assume a JS number. */
  getStatistics: (boqId: string) =>
    apiGet<{
      boq_id: string;
      boq_name: string;
      status: string;
      position_count: number;
      section_count: number;
      direct_cost: string;
      grand_total: string;
      avg_unit_rate: string;
      completion_pct: number;
      unit_breakdown: Record<string, number>;
      source_breakdown: Record<string, number>;
      classification_coverage_pct: number;
      created_at: string;
      updated_at: string;
    }>(`/v1/boq/boqs/${boqId}/statistics/`),

  /* Snapshot / Version History */
  getSnapshots: (boqId: string) =>
    apiGet<BOQSnapshot[]>(`/v1/boq/boqs/${boqId}/snapshots/`),
  getSnapshot: (boqId: string, snapshotId: string) =>
    apiGet<BOQSnapshotDetail>(`/v1/boq/boqs/${boqId}/snapshots/${snapshotId}`),
  createSnapshot: (boqId: string, label?: string, description?: string) =>
    apiPost<BOQSnapshot>(`/v1/boq/boqs/${boqId}/snapshots/`, { name: label ?? '', description: description ?? '' }),
  deleteSnapshot: (boqId: string, snapshotId: string) =>
    apiDelete<void>(`/v1/boq/boqs/${boqId}/snapshots/${snapshotId}`),
  compareSnapshots: (boqId: string, snapshotIdA: string, snapshotIdB: string) =>
    apiPost<SnapshotCompareResponse>(`/v1/boq/boqs/${boqId}/snapshots/compare`, {
      snapshot_id_a: snapshotIdA,
      snapshot_id_b: snapshotIdB,
    }),
  restoreSnapshot: (boqId: string, snapshotId: string) =>
    apiPost<{ ok: boolean }>(`/v1/boq/boqs/${boqId}/restore/${snapshotId}`, {}),

  /* ── Feature 1: model→BOQ quantity links ──────────────────────────── */
  /** List every live model→position binding for one position. */
  getQuantityLinks: (positionId: string) =>
    apiGet<QuantityLink[]>(
      `/v1/boq/positions/${positionId}/quantity-links/`,
    ),
  /** Bind a position quantity to BIM elements. Does NOT mutate the
   *  quantity — that requires an explicit confirm/apply. */
  createQuantityLink: (positionId: string, data: CreateQuantityLinkData) =>
    apiPost<QuantityLink, CreateQuantityLinkData>(
      `/v1/boq/positions/${positionId}/quantity-links/`,
      data,
    ),
  deleteQuantityLink: (positionId: string, linkId: string) =>
    apiDelete<void>(
      `/v1/boq/positions/${positionId}/quantity-links/${linkId}`,
    ),
  /** Re-pull every link against the latest model version (read-only;
   *  flags stale rows and returns old→new→delta review payload). */
  refreshQuantityLinks: (boqId: string) =>
    apiPost<QuantityLinkRefreshResponse>(
      `/v1/boq/boqs/${boqId}/quantity-links/refresh/`,
      {},
    ),
  /** Human-confirmed apply — only the listed link ids are written. */
  applyQuantityLinks: (boqId: string, linkIds: string[]) =>
    apiPost<QuantityLinkApplyResponse, { link_ids: string[] }>(
      `/v1/boq/boqs/${boqId}/quantity-links/apply/`,
      { link_ids: linkIds },
    ),

  /* ── Feature 2: estimate baseline / line-level compare ─────────────── */
  compareBoqs: (boqId: string, otherId: string) =>
    apiGet<BOQCompareResponse>(
      `/v1/boq/boqs/${boqId}/compare/${otherId}`,
    ),

  /* ── Send to tender — create a tender package from BOQ sections ─────── */
  /** Empty `section_ids` means every top-level section of the BOQ. Lands on
   *  the tendering module, returns the new draft package reference. */
  createTenderFromBoq: (data: CreateTenderFromBoqData) =>
    apiPost<TenderPackageRef, CreateTenderFromBoqData>(
      '/v1/tendering/packages/from-boq/',
      data,
    ),

  /* Enrich positions with resources from cost database */
  enrichResources: (boqId: string) =>
    apiPost<{ enriched_count: number; total_positions: number }>(
      `/v1/boq/boqs/${boqId}/enrich-resources/`,
      {},
    ),

  /* AI: Classify position */
  classify: (data: { description: string; unit?: string; project_standard?: string }) =>
    apiPost<ClassifyResponse>('/v1/boq/boqs/classify/', data),

  /* AI: Suggest rate */
  suggestRate: (data: { description: string; unit?: string; classification?: Record<string, string>; region?: string }) =>
    apiPost<SuggestRateResponse>('/v1/boq/boqs/suggest-rate/', data),

  /* AI: Check anomalies */
  checkAnomalies: (boqId: string) =>
    apiPost<AnomalyCheckResponse>(`/v1/boq/boqs/${boqId}/check-anomalies/`, {}),

  /* AI: Search cost items (vector similarity) */
  searchCostItems: (data: {
    query: string;
    unit?: string;
    region?: string;
    limit?: number;
    min_score?: number;
  }) => apiPost<CostItemSearchResponse>('/v1/boq/boqs/search-cost-items/', data),

  /* AI: Enhance description via LLM */
  enhanceDescription: (data: {
    description: string;
    unit?: string;
    classification?: Record<string, string>;
    locale?: string;
  }) => apiPost<EnhanceDescriptionResponse>('/v1/boq/boqs/enhance-description/', data),

  /* AI: Suggest prerequisites via LLM */
  suggestPrerequisites: (data: {
    description: string;
    unit?: string;
    classification?: Record<string, string>;
    existing_descriptions?: string[];
    locale?: string;
  }) => apiPost<SuggestPrerequisitesResponse>('/v1/boq/boqs/suggest-prerequisites/', data),

  /* AI: Check scope completeness via LLM */
  checkScope: (boqId: string, data: {
    project_type?: string;
    region?: string;
    currency?: string;
    locale?: string;
  }) => apiPost<CheckScopeResponse>(`/v1/boq/boqs/${boqId}/check-scope/`, data),

  /* AI: Escalate rate via LLM */
  escalateRate: (data: {
    description: string;
    unit: string;
    rate: number;
    currency?: string;
    base_year?: number;
    target_year?: number;
    region?: string;
    locale?: string;
  }) => apiPost<EscalateRateResponse>('/v1/boq/boqs/escalate-rate/', data),

  /* Custom Columns — manage user-defined fields per BOQ */
  listCustomColumns: (boqId: string) =>
    apiGet<CustomColumnDef[]>(`/v1/boq/boqs/${boqId}/columns/`),
  addCustomColumn: (boqId: string, data: CustomColumnDef) =>
    apiPost<CustomColumnDef, CustomColumnDef>(`/v1/boq/boqs/${boqId}/columns/`, data),
  deleteCustomColumn: (boqId: string, columnName: string) =>
    apiDelete<void>(`/v1/boq/boqs/${boqId}/columns/${columnName}`),

  /* Per-BOQ named variables ($GFA, $LABOR_RATE, …). Used by the formula
     engine; replace-the-whole-list semantics keep the editor simple. */
  listBoqVariables: (boqId: string) =>
    apiGet<BOQVariable[]>(`/v1/boq/boqs/${boqId}/variables/`),
  replaceBoqVariables: (boqId: string, variables: BOQVariable[]) =>
    apiPut<BOQVariable[], BOQVariable[]>(`/v1/boq/boqs/${boqId}/variables/`, variables),

  /* Renumber positions using one of several professional schemes.
     - gap10:      01, 01.10, 01.20  (German tender default — leaves room to insert later)
     - gap100:     01, 01.100, 01.200 (very large BOQs)
     - sequential: 01, 01.01, 01.02  (compact, traditional)
     - dotted:     1, 1.1, 1.2      (NRM-style short form) */
  renumberPositions: (
    boqId: string,
    options?: {
      scheme?: 'gap10' | 'gap100' | 'sequential' | 'dotted' | 'custom';
      pad?: boolean;
      start?: number;
      step?: number;
    },
  ) =>
    apiPost<{ renumbered: number; scheme: string }>(
      `/v1/boq/boqs/${boqId}/renumber/`,
      options ?? {},
    ),
};

/**
 * Custom column definition stored in BOQ `metadata.custom_columns`.
 *
 * `sort_order` is assigned by the backend on insert (= current count) so the
 * client can omit it; on read it is always populated. The grid keeps columns
 * sorted by this value.
 *
 * v2.7.0/E — `calculated` columns carry a `formula` evaluated by the BOQ
 * formula engine on every render. They are read-only; their value updates
 * automatically when any referenced position, $variable, or row field
 * changes. `decimals` controls display precision (default 2).
 */
export interface CustomColumnDef {
  name: string;
  display_name: string;
  column_type: 'text' | 'number' | 'date' | 'select' | 'calculated';
  options?: string[];
  sort_order?: number;
  /** Formula source for `calculated` columns. e.g. `=quantity * unit_rate * 1.19`. */
  formula?: string;
  /** Display decimals for `calculated` columns when result is numeric. */
  decimals?: number;
  /**
   * Optional semantic hint that turns a `number` column into an auto-derived
   * value. See `grid/columnDefs.ts` for the runtime contract.
   *   - `resource_sum`           — sum of position resources matching `resource_role`
   *   - `percentage_of_unit_rate`— labor/material/etc resources as a percent of
   *     the position's stored `unit_rate`. Divided by the rate itself, not by
   *     the resource total, so the value can exceed 100 when a buildup is worth
   *     more than the rate it sits under.
   */
  derived?: 'resource_sum' | 'percentage_of_unit_rate';
  /** Single role or a list — array form lets a column sum several resource
   *  types (e.g. GAEB Sonstiges-EP = `other + operator + subcontractor`)
   *  so the EP-split adds up to ``unit_rate``. */
  resource_role?:
    | 'material'
    | 'labor'
    | 'equipment'
    | 'operator'
    | 'subcontractor'
    | 'other'
    | Array<'material' | 'labor' | 'equipment' | 'operator' | 'subcontractor' | 'other'>;
}

/**
 * Per-BOQ named variable. Stored on `boq.metadata.variables`. Names are
 * UPPER_SNAKE_CASE without the leading `$` — the UI prepends the dollar
 * sign for display only. Values are typed: `number` round-trips as a
 * float, `text` and `date` as strings, `null` means unset.
 */
export interface BOQVariable {
  name: string;
  type: 'number' | 'text' | 'date';
  value: number | string | null;
  description?: string | null;
}

/* ── LLM AI feature types ───────────────────────────────────────────── */

export interface EnhanceDescriptionResponse {
  enhanced_description: string;
  specifications: string[];
  standards: string[];
  confidence: number;
  model_used: string;
  tokens_used: number;
}

export interface PrerequisiteItem {
  description: string;
  unit: string;
  typical_rate_eur: number;
  relationship: 'prerequisite' | 'companion' | 'successor';
  reason: string;
}

export interface SuggestPrerequisitesResponse {
  suggestions: PrerequisiteItem[];
  model_used: string;
  tokens_used: number;
}

export interface ScopeMissingItem {
  description: string;
  category: string;
  priority: 'high' | 'medium' | 'low';
  reason: string;
  estimated_rate: number;
  unit: string;
}

export interface CheckScopeResponse {
  completeness_score: number;
  missing_items: ScopeMissingItem[];
  warnings: string[];
  summary: string;
  model_used: string;
  tokens_used: number;
}

export interface EscalationFactors {
  material_inflation: number;
  labor_cost_change: number;
  regional_adjustment: number;
}

export interface EscalateRateResponse {
  original_rate: number;
  escalated_rate: number;
  escalation_percent: number;
  factors: EscalationFactors;
  confidence: 'high' | 'medium' | 'low';
  reasoning: string;
  model_used: string;
  tokens_used: number;
}

/* ── УСН norm analysis ─────────────────────────────────────────────── */

export interface NormCandidate {
  jifwr: string;
  name: string;
  unit: string;
  book_id: number;
  group_id: number;
  score: number | null;
  unit_compatible: boolean;
  /** Norm book this шифър lives in ('ТНС 06 - Електромонтажни работи'). */
  book_name?: string | null;
  /** True when the bill's section headers anchored this book. */
  book_anchored?: boolean;
  /** The authority's own шифър from the КСС - verify, don't re-match. */
  authority?: boolean;
  /** Shares the authority code's 6-digit section prefix (edition family). */
  authority_family?: boolean;
  /** A recalled won-tender анализ resolved to this шифър - observed
   *  mapping evidence, hoisted above same-token rivals. */
  resolved_by_analysis?: boolean;
  /** How firmly the анализ anchored to this norm (0..1). */
  resolve_score?: number;
  /** The norm names a different work family than the line/section. */
  op_mismatch?: boolean;
  /** Spec classes where the norm declares a different value than the line
   *  ('Ф 50' norm on a 'F63' line) - penalised, never hidden. */
  spec_conflicts?: string[];
  /** Composite 'доставка и монтаж' line: the norm's recipe carries no
   *  material covering the delivered object, so it prices the install
   *  only - it cannot be the line's answer alone. */
  supply_missing?: boolean;
  /** The line's work needs a machine (lift, crane, excavator, truck) and
   *  this norm's recipe lists no machinery - nudged down, never hidden. */
  machinery_missing?: boolean;
  /** Injected because the operator picked/stored it - it never scored
   *  into the candidate list, so it carries no score. */
  picked?: boolean;
  /** Mounting/spec tail after ':' or ';' ('със скоба') - the variant's
   *  distinguishing qualifier. */
  qualifier?: string | null;
  /** Same-head same-book same-unit siblings: ONE logical norm whose
   *  variants the operator picks between ('скоба' / 'болт и планка'). */
  variants?: NormCandidate[];
  /** The family's shared name-head (lowercased, before ':'/';'). */
  family_head?: string | null;
  /** The family has qualifier-distinguished variants but the line names
   *  none of them - the pick is the operator's, not the scorer's. */
  needs_qualifier?: boolean;
  /** Recipe totals diverge >=10x from the variant family's centre - a
   *  source-data defect surfaced, never silently priced. */
  suspect_recipe?: boolean;
  suspect_detail?: string | null;
  /** The norm row exists but the book carries no recipe rows for it -
   *  a reference shell, not a free norm. */
  empty_recipe?: boolean;
  /** Re-keyed clones sharing this norm's exact name - folded in for
   *  provenance, never listed as rival rows. */
  also_jifwrs?: string[];
}

export interface NormMapCandidate {
  code?: string | null;
  description?: string | null;
  unit?: string | null;
  rate?: string | null;
  currency?: string | null;
  score?: number | null;
  seed_file?: string | null;
}

export interface NormComponent {
  ordinal: number;
  kod: string;
  group_id: number;
  kind: string;
  name: string;
  unit: string;
  quantity: string;
  /** Per-norm-unit quantity before unit scaling, when scaled. */
  norm_quantity?: string | null;
  /** norm-unit → position-unit conversion applied to quantity (e.g.
   *  '0.1' for a per-10м² recipe on a per-м² line). */
  unit_factor?: string | null;
  /** Which allocated шифър this recipe row came from (multi-norm lines). */
  norm_jifwr?: string | null;
  /** Which work element (clause index) the row prices. */
  element?: number | null;
  status: string;
  rate: string | null;
  /** Where the rate came from: 'map' corpus pick | 'project_rate' bill's
   *  flat часова ставка | 'resource_price' operator card edit. The norm
   *  book's own Ed_Cena list column never counts as a rate - it surfaces
   *  separately as ``book_rate`` for the operator to overtype. */
  rate_source?: 'map' | 'project_rate' | 'resource_price' | null;
  /** The norm book's own list price (unedited Ed_Cena) - hint only,
   *  shown when the row has no resolved rate. */
  book_rate?: string | null;
  book_currency?: string | null;
  currency: string | null;
  costs_code: string | null;
  amount: string | null;
  /** Source-data defect: the recipe quantity is implausible in the card's
   *  declared unit (a kg quantity that survived export on a м3 card). The
   *  amount is withheld - qty x rate on a wrong unit is fiction. */
  qty_suspect?: boolean | null;
  /** Observed-анализ ladder rows: the source's declared percent over the
   *  class subtotal (e.g. pct '40', base '1.448') - display only, the
   *  row's qty x rate already equals its stated amount. */
  pct?: string | null;
  base?: string | null;
  candidates: NormMapCandidate[];
}

export interface NormExplosion {
  jifwr: string;
  /** All allocated шифъри when the line needed more than one norm. */
  jifwrs?: string[] | null;
  name: string;
  unit: string;
  book_id: number;
  group_id: number;
  /** False when a norm unit cannot honestly convert to the line unit. */
  unit_factor?: string | null;
  unit_factor_known?: boolean;
  /** The norm row exists but the book carries no recipe rows at all. */
  recipe_missing?: boolean;
  /** qty<=0 recipe rows dropped from the component list. */
  dead_rows?: number;
  /** Material rows flagged qty_suspect (impossible quantity for the
   *  declared unit - kg quantity on a м3 card). */
  suspect_rows?: number;
  /** Total трудомощност per norm unit (Σ labor чч). */
  labor_hours?: string;
  /** Σ labor > 40 чч/ед - industrial mega-norms deserve the note. */
  heavy_labor?: boolean;
  components: NormComponent[];
  totals: {
    labor: string;
    material: string;
    machinery: string;
    direct: string;
    priced: number;
    unpriced: number;
  };
  /** 'precedent_applied' when the view renders the position's applied
   *  observed анализ instead of a norm explosion. */
  source?: string;
  /** The applied precedent's id - applying the shown recipe sends this. */
  precedent_id?: string;
  /** The анализ's declared ladder (ДОП.Р.<клас>/печалба), when captured. */
  charges?: Record<string, unknown>;
  /** The анализ's declared ОБЩО total per its own unit. */
  stated_total?: string | null;
}

/** One work element of a compound (';'-separated) bill line with its own
 *  шифър candidates - a compound price is the sum over all elements. */
export interface NormElement {
  text: string;
  candidates: NormCandidate[];
}

/** One corpus card offered for the delivered object a доставка line prices. */
export interface NormSupplyCandidate {
  cost_item_id: string;
  code: string;
  description: string;
  unit: string;
  rate: string;
  currency: string;
  score: number;
  /** Explained judgements - 'same_object', 'spec_declared',
   *  'spec_conflict:wattage', 'service_row', 'exterior', 'unit_mismatch'. */
  flags: string[];
  spec_conflicts: string[];
}

/** The доставка clause of a composite line: the object the УСН recipe
 *  never prices. Present only when the line declares a supply verb. */
export interface NormSupplyBlock {
  declared: true;
  object_phrase: string;
  object: string | null;
  quantity: string;
  /** True on non-countable units (м/м²) - the qty is a guess, edit it. */
  quantity_assumed: boolean;
  candidates: NormSupplyCandidate[];
  /** Same-object goods cards declaring a CONFLICTING spec (the 40W panel
   *  for a 10-29W line) - near-miss evidence the operator may still
   *  consciously pick; composite service rows never land here. */
  near_misses: NormSupplyCandidate[];
}

export interface NormAnalysisResponse {
  position: {
    id: string;
    boq_id: string;
    ordinal: string;
    description: string;
    unit: string;
    quantity: string;
    unit_rate: string;
  };
  candidates: NormCandidate[];
  /** Work clauses the line decomposes to, each with own candidates;
   *  >1 entry means the position is a compound needing per-element picks. */
  elements?: NormElement[];
  supply: NormSupplyBlock | null;
  stored_jifwr: string | null;
  jifwr: string | null;
  /** The live multi-norm allocation previewed (when >1 elements). */
  jifwrs?: string[] | null;
  explosion: NormExplosion | null;
  markups: { overhead_pct: string; risk_pct: string; profit_pct: string };
  /** The effective Показатели (СЕК project params): declared values when
   *  stored, won-tender median defaults otherwise. */
  params: NormParams;
  /** The median Показатели harvested from won-tender анализи - the
   *  defaults a bill inherits when it declares nothing. */
  params_defaults?: NormParams;
  /** Norm books the section headers anchored, best first. */
  anchored_books: AnchoredBook[];
  /** 'section' = anchors came from the bill headers; 'operator' = the
   *  position's own `norm_books` pick is driving the list. */
  books_source?: 'section' | 'operator';
  /** The stored operator book override ([] = none). */
  norm_books?: number[];
  /** The КСС-declared шифър: in_book pins the verify target, else
   *  `family` lists the same-prefix members of our edition. `custom`
   *  marks the authority's own "*" code (собствен анализ) - a different
   *  code space, so no УСН same-group family applies. */
  authority: {
    jifwr: string;
    in_book: boolean;
    custom?: boolean;
    family?: NormCandidate[];
  } | null;
  /** Full PriceBreakdown.to_dict of the priced lines, plus flags; `sec`
   *  is the СЕК sheet (ТСР/ДРТ/ДРМ/печалба) computed from Показатели. */
  derived: (PriceAnalysisResponse & {
    all_priced: boolean;
    unpriced_keys: string[];
    sec?: SecBreakdown;
    sec_params_set?: boolean;
    /** True when the СЕК sheet ran on won-tender median defaults - the
     *  bill declared no Показатели of its own. */
    sec_params_default?: boolean;
  }) | null;
  /** Аналози anchored to the line's шифър: observed priced recipes from
   *  awarded offers. ``canon`` marks the complete recipe that outranks
   *  the corpus - applying it writes the bidder's real ingredients and
   *  derives the unit rate through the project's own начисления. */
  precedents?: NormPrecedentCandidate[];
  /** The observed анализ this position's split was applied from, if any.
   *  A precedent apply stores no norm_jifwr - without this the editor
   *  silently re-opens on the best norm candidate, a norm the operator
   *  never picked. */
  applied_precedent?: {
    id: string;
    name: string;
    unit?: string | null;
    source_doc?: string | null;
    instance_count?: number | null;
  } | null;
}

/** One аналог row in the norm-analysis precedents block. */
export interface NormPrecedentCandidate {
  id: string;
  /** The шифър it matched: declared jifwr or the resolved УСН anchor. */
  anchor: string | null;
  jifwr: string | null;
  /** The library's own resolution - semantic match, not byte pairing. */
  resolved_jifwr: string | null;
  resolve_score: string | null;
  name: string;
  unit: string;
  unit_compatible: boolean;
  /** Full recipe, every ingredient priced - the canon gate. */
  recipe_complete: boolean;
  resource_count: number;
  direct_total: string | null;
  total: string | null;
  /** The ед.цена the bid actually charged. */
  observed_rate: string | null;
  instance_count: number;
  bill_refs_ok: number;
  source_doc: string;
  /** Clean ``doc · file`` provenance label emitted by the backend —
   *  replaces the raw harvest filename in the UI. */
  source_label?: string | null;
  source_obj: string;
  /** Spec classes where the анализ declares a different value than the
   *  line (ф25 тръби on a ф63 position) - evidence, never canon. */
  spec_conflicts?: string[];
  /** Composite 'доставка и монтаж' line: the анализ prices the install
   *  only - no delivered-object ingredient. Evidence, never canon. */
  supply_missing?: boolean;
  /** The line's work needs a machine and this анализ lists no machinery. */
  machinery_missing?: boolean;
  /** True on the one complete+compatible+spec-clean recipe that
   *  canon-prices. */
  canon: boolean;
  /** Vocabulary/compact match score (0..1) from precedent_suggestions. */
  score?: number | null;
  recalled?: boolean;
}

/** The bill-level Показатели - strings, Decimal-precise. */
export interface NormParams {
  labor_rate?: string;
  tsr_pct?: string;
  drt_pct?: string;
  drm_pct?: string;
  pdu_pct?: string;
  pdc_pct?: string;
  profit_pct?: string;
}

export interface AnchoredBook {
  book_id: number;
  name: string;
  score: number;
}

/** A norm book row from the catalog (`GET /norm-books/`). */
export interface NormBook {
  book_id: number;
  name: string;
}

/** An oe_norm_res catalog row - the recipe editor's resource picker. */
export interface NormResourceRef {
  kod: string;
  group_id: number;
  kind: string;
  name: string;
  unit: string;
  price: number | null;
  price_currency: string | null;
}

/** One recipe row inside a norm detail / authoring payload. */
export interface NormRecipeRow {
  kod?: string | null;
  group_id?: number | null;
  custom?: { name: string; unit: string; group_id: number } | null;
  qty: number;
  koef: number;
  kind?: string;
  ordinal?: number;
  res_name?: string | null;
  res_unit?: string | null;
  /** The shared resource card's operator-set price/provenance - the hub
   *  edits these through PUT /norm-resources/{kod}/{group_id} and every
   *  recipe using the card sees it on the spot. */
  res_price?: number | null;
  res_price_currency?: string | null;
  res_origin?: string | null;
  res_edited?: boolean | null;
}

/** Edit payload for a shared resource card - PUT /norm-resources/. */
export interface NormResourceUpdate {
  name?: string;
  unit?: string;
  price?: number | null;
  price_currency?: string | null;
  clear_price?: boolean;
}

/** A norm with its recipe - `GET/POST/PUT /norms/`. */
export interface NormDetail {
  jifwr: string;
  book_id: number;
  group_id: number;
  name: string;
  unit: string;
  origin: string;
  edited: boolean;
  resources: NormRecipeRow[];
}

export interface NormCreatePayload {
  book_id: number;
  name: string;
  unit: string;
  resources: NormRecipeRow[];
}

export interface NormUpdatePayload {
  name?: string;
  unit?: string;
  resources?: NormRecipeRow[];
}

/** The СЕК unit-price sheet: direct costs + kind-scoped percentages +
 *  печалба on себестойност - the formula every awarded анализ uses. */
export interface SecBreakdown {
  labor_total: string;
  materials_total: string;
  machinery_total: string;
  other_total: string;
  tsr_pct: string; tsr_amount: string;
  drt_pct: string; drt_amount: string;
  drm_pct: string; drm_amount: string;
  pdu_pct: string; pdu_amount: string;
  pdc_pct: string; pdc_amount: string;
  cdop_amount: string;
  labor_hours: string;
  direct: string;
  self_cost: string;
  profit_pct: string; profit_amount: string;
  unit_rate: string;
  formula: 'sec';
}

export interface NormAnalysisApplyRequest {
  /** Optional when ``precedent_id`` is set - the аналог's own recipe
   *  applies, jifwr only records the audit anchor. */
  jifwr?: string | null;
  /** Apply an observed precedent recipe (canon): the awarded analysis's
   *  ingredients + rates write the split; the corpus map is never
   *  consulted. Requires the precedent's recipe_complete gate. */
  precedent_id?: string;
  /** Compound lines: one шифър per work element, positional vs the GET
   *  ``elements`` list. Empty string = element deliberately left for a
   *  later pass (still 422 unless covered - partial recipes misprice). */
  jifwrs?: string[];
  rates: Record<string, string>;
  card_codes?: Record<string, string>;
  set_unit_rate?: boolean;
  /** The picked delivered-object card for a доставка line. */
  supply?: {
    rate: string;
    card_code?: string;
    quantity?: string;
    unit?: string;
    description?: string;
  } | null;
  /** Recorded when the operator deliberately prices the fixture elsewhere. */
  supply_skipped?: boolean;
  /** The КСС-declared шифър - written to the analysis audit as the
   *  legal основание the bill carried. */
  authority_jifwr?: string;
  /** Приведени анализни цени: conform THIS position's recipe rows to its
   *  committed KCC unit_rate. Количества + ladder %s stay untouched; only
   *  this position's stored rates/amounts rescale. Never writes the norm
   *  library, precedent store, or corpus. Requires ``scale_confirm``. */
  scale_to_position_rate?: boolean;
  /** Second explicit gate - sent only after the operator ticked the
   *  confirmation checkbox. */
  scale_confirm?: boolean;
  /** Precedent divergence resolution - required only when the apply gate
   *  422s `precedent_divergence` (the bill's declared total and the
   *  recipe's recomputed sum disagree beyond 2x). 'observed' lands what
   *  the bidder charged; 'recipe' lands the recomputed ingredient sum. */
  divergence_choice?: 'observed' | 'recipe';
}

/** The precedent-divergence gate's 422 payload: the backend refuses with
 *  `{detail: {detail: "precedent_divergence", observed_total, recipe_total, ...}}`
 *  so the UI can ask the operator which price lands instead of silently
 *  writing the recomputed sum while the card showed the observed bid. */
export interface PrecedentDivergenceDetail {
  precedent_id?: string;
  precedent_name?: string;
  observed_total?: string;
  recipe_total?: string;
  /** What the recipe number IS: 'sec' = analysis total incl. charge %s,
   *  'breakdown' = direct row sum — the prompt labels it honestly. */
  basis?: string;
  ratio?: string;
  spec_conflicts?: string[];
}

export function isPrecedentDivergenceError(err: unknown): boolean {
  const detail = apiErrorDetail(err);
  return (
    (detail as { detail?: unknown } | undefined)?.detail === 'precedent_divergence'
  );
}

export function precedentDivergenceDetail(err: unknown): PrecedentDivergenceDetail | null {
  const detail = apiErrorDetail(err);
  return isPrecedentDivergenceError(err) ? (detail as PrecedentDivergenceDetail) : null;
}

/** The norm-apply доставка gate's 422 payload: the backend refuses with
 *  `{detail: {detail: "line declares доставка; ...", supply_missing: true}}`
 *  so the UI can open the delivered-object picker instead of a dead toast.
 *  Detection runs on the machine flag first; the nested/plain-string
 *  'доставка' fallback covers any sibling gate answering the same refusal
 *  with a plain-string detail. */
export function isSupplyMissingError(err: unknown): boolean {
  const detail = apiErrorDetail(err);
  if ((detail as { supply_missing?: boolean } | undefined)?.supply_missing === true) {
    return true;
  }
  const msg =
    typeof detail === 'string'
      ? detail
      : (detail as { detail?: unknown } | undefined)?.detail;
  return typeof msg === 'string' && msg.includes('доставка');
}

export interface NormAutoApplyRequest {
  /** First gate - authorizes the batch write at all. */
  confirm: boolean;
  /** Second gate - authorizes conforming applied recipes to KCC prices. */
  scale_confirm?: boolean;
  min_score?: number;
  limit?: number;
  /** Chunked calls: ids earlier chunks already decided (applied or
   *  skipped) so they are never reprocessed. */
  processed_ids?: string[];
  /** Resume from saved stop checkpoint (skip unchanged skipped lines). */
  resume?: boolean;
}

export interface NormAutoCheckpoint {
  has_checkpoint: boolean;
  last_ordinal: string | null;
  applied_count: number;
  skipped_count: number;
  remaining_resume: number;
  remaining_all: number;
  updated_at: string | null;
  decision_logic_matches: boolean;
}

export interface NormAutoApplyItem {
  position_id: string;
  ordinal: string;
  description: string;
  jifwr: string;
  norm_name: string;
  score: number;
  scaled_to_kcc: boolean;
}

export interface NormAutoApplyResponse {
  boq_id: string;
  candidates: number;
  processed: number;
  /** Every id decided this chunk (applied + skipped) - feed back into
   *  ``processed_ids`` on the next call so nothing is reprocessed. */
  processed_ids?: string[];
  applied: number;
  scaled_to_kcc: number;
  applied_items?: NormAutoApplyItem[];
  skipped: { position_id: string; ordinal: string | null; reason: string }[];
  remaining: number;
  norm_db_written: boolean;
}

/** Server-side Авто-нормирай job handle (Batch A W4). */
export interface NormAutoJob {
  job_id: string;
  boq_id: string;
  status: 'running' | 'done' | 'failed' | 'cancelled';
  started_at: string;
  finished_at: string | null;
  applied: number;
  scaled_to_kcc: number;
  skipped: number;
  processed: number;
  remaining: number | null;
  candidates: number | null;
  /** Applied items from index ``items_from`` on; ``items_total`` counts all. */
  items_total: number;
  items_from: number;
  items: NormAutoApplyItem[];
  error: string | null;
  cancel_requested: boolean;
  awaiting_decision?: boolean;
  resolution?: 'kept' | 'discarded' | null;
  rollback_count?: number;
  last_ordinal?: string | null;
}

export interface NormAnalysisApplyResponse {
  applied: boolean;
  jifwr: string;
  /** Human label for toasts: the precedent's own name on the аналог path
   *  (jifwr is null there - the toast used to print "(null)"). */
  label?: string | null;
  /** Spec classes where the applied recipe disagrees with the line's spec. */
  spec_conflicts?: string[];
  resources_written: number;
  rates_learned: number;
  direct: string;
  derived_unit_rate: string | null;
  unit_rate_written: boolean;
  /** True when the applied recipe was conformed to the KCC unit rate. */
  scaled_to_kcc?: boolean;
  /** Recipe rows that landed without a rate - the operator's worklist of
   *  what still needs pricing. Empty when every component priced. */
  unpriced?: {
    kod: string;
    group_id: number;
    name: string;
    unit: string;
    quantity: string;
    norm_jifwr: string | null;
  }[];
}

/** Assembly-picker recipe apply: pick an анализ or a УСН norm, the server
 * creates the position and runs the canonical apply on it. Exactly one of
 * the two refs must be set. */
export interface NormRecipeApplyRequest {
  precedent_id?: string;
  jifwr?: string;
  quantity?: number;
  rates?: Record<string, string>;
  card_codes?: Record<string, string>;
  supply?: {
    rate: string;
    card_code?: string;
    quantity?: string;
    unit?: string;
    description?: string;
  } | null;
  supply_skipped?: boolean;
}

export interface NormRecipeApplyResponse {
  position_id: string;
  ordinal: string;
  applied: NormAnalysisApplyResponse;
}

export interface EopDocumentBreakdown {
  name: string;
  doc_id?: number | string | null;
  pages: number;
  chars: number;
  headings_count: number;
  key_headings: string[];
}

export interface EopTenderIntelligenceResponse {
  tender_id: string;
  project_title: string;
  contracting_authority: string;
  budget_cap_no_vat_eur: number | null;
  contingency_pct: number;
  budget_includes_contingency: boolean;
  low_bid_justification_threshold_pct: number;
  pricing_ceilings: {
    labor_rate_eur: number;
    max_drt_pct: number;
    max_drm_pct: number;
    max_dsr_pct: number;
    max_profit_pct: number;
  };
  schedule_constraints: {
    max_calendar_days: number | null;
    recommended_calendar_days: number | null;
    bad_weather_reserve_required?: boolean;
    bad_weather_reserve_pct: number | null;
    bad_weather_reserve_days: number | null;
    start_milestone: string;
    end_milestone: string;
    requires_workforce_diagram: boolean;
    requires_machinery_diagram_by_type_and_count: boolean;
    requires_testing_and_commissioning: boolean;
    mandatory_itr_staff_day1_to_end: string[];
  };
  evaluation_methodology: {
    formula: string;
    base_technical_points: number;
    bonus_sections_30_pts: string[];
  };
  puso_waste_recovery_targets: Record<string, string>;
  disqualification_traps: string[];
  documents_breakdown?: EopDocumentBreakdown[];
  technical_scope_summary?: string[];
  pricing_rules_extracted?: string[];
  schedule_and_contract_rules?: string[];
  equipment_specs_from_gabrules: string[];
  kss_template_path: string | null;
  rules_xlsx_path: string | null;
  documents_count: number;
  documents_found: string[];
}

export interface TenderPackageRequestPayload {
  tender_id?: string | null;
  project_title?: string | null;
  labor_rate?: number;
  drt_pct?: number;
  drm_pct?: number;
  dsr_pct?: number;
  profit_pct?: number;
  contingency_pct?: number;
  budget_cap_no_vat?: number | null;
  top_up_amount?: number;
  top_up_count?: number;
  duration_days?: number | null;
  bad_weather_pct?: number | null;
  include_itr_staff?: boolean;
  output_dir?: string | null;
  force_rebuild_from_db?: boolean;
}

export interface TenderPackageAuditResponse {
  passed: boolean;
  files_exist: boolean;
  positions_count: number;
  analyses_count: number;
  zero_rates: number;
  missing_formulas: number;
  cent_mismatches: number;
  bad_references: number;
  analyses_max_column: number;
  smr_total_eur: number;
  contingency_eur: number;
  total_no_vat_eur: number;
  budget_cap_no_vat_eur: number | null;
  within_budget_cap: boolean;
  schedule_duration_days: number;
  itr_roles_count: number;
  output_dir: string;
  boq_id: string;
  project_title: string;
  files: string[];
  compliance_checks?: Array<{
    check: string;
    passed: boolean;
    detail: string;
  }>;
  tender_intelligence?: {
    tender_id: string;
    budget_cap_no_vat_eur: number | null;
    pricing_ceilings: EopTenderIntelligenceResponse['pricing_ceilings'];
    schedule_constraints: EopTenderIntelligenceResponse['schedule_constraints'];
    documents_count: number;
  };
}

