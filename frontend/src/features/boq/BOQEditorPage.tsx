// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import React, { useState, useCallback, useMemo, useRef, useEffect, useDeferredValue } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
// lucide-react icons used by sub-components (BOQToolbar, BOQGrid, etc.) — none needed directly here
import { Database, Download, ExternalLink, X, Sparkles, AlertTriangle as WarnTriangle, Lock, Copy, Wallet, Keyboard, GitCompare, RefreshCw, ShieldCheck, FlaskConical, Send, Percent, CheckCircle, ArrowLeft, Loader2, Layers, Wand2, FileSpreadsheet } from 'lucide-react';
import { Button, Badge, Breadcrumb, ModuleHelpButton, ModuleGuideButton, ConfirmDialog, DismissibleInfo, IntroRichText } from '@/shared/ui';
import { useConfirm } from '@/shared/hooks/useConfirm';
import { useProgressStore } from '@/shared/ui/GlobalProgress';
import { activeLanguageTag, apiGet, apiPost, apiPatch, triggerDownload, extractErrorMessageFromBody, getErrorMessage } from '@/shared/lib/api';
import {
  readVectorCount,
  pollVectorIndexLanded,
  mayStillBeRunning,
  VECTOR_READY_MIN_COUNT,
} from '@/features/costs/vectorIndex';
import { toNum } from '@/shared/lib/money';
import { useToastStore } from '@/stores/useToastStore';
import { useRecentStore } from '@/stores/useRecentStore';
import { useAuthStore } from '@/stores/useAuthStore';
import { useBIMLinkSelectionStore } from '@/stores/useBIMLinkSelectionStore';
import { useProjectContextStore } from '@/stores/useProjectContextStore';
import { usePreferencesStore, useNumberLocale } from '@/stores/usePreferencesStore';
import { useDisplayQuantity } from '@/shared/hooks/useDisplayQuantity';
import {
  boqApi,
  billDirectCost,
  exportablePositions,
  groupPositionsIntoSections,
  isEmptyPosition,
  isSection,
  getPositionDepth,
  normalizePositions,
  normalizePosition,
  isSupplyMissingError,
  precedentDivergenceDetail,
  type PrecedentDivergenceDetail,
  type BOQWithPositions,
  type Position,
  type CreatePositionData,
  type UpdatePositionData,
  type Markup,
  type ActivityEntry,
  type CostAutocompleteItem,
  type NormSupplyBlock,
  DEFAULT_MAX_NESTING_DEPTH,
} from './api';
import { resourceSplitMoneyTotals, nextResourceSplitMode, type ResourceSplitMode } from './grid/columnDefs';
import type { CwicrMatchResult } from '../costs/api';
import { ApiError } from '@/shared/lib/api';
import { projectsApi, type Project, type ProjectFxRate } from '@/features/projects/api';
import { fetchBIMModels } from '@/features/bim/api';
// AutocompleteInput used in sub-components, not directly here
// import { AutocompleteInput } from './AutocompleteInput';
import { AIChatPanel } from './AIChatPanel';
import { importLanded, importToastText, type ImportToastResult } from './importToastText';
import { AICostFinderPanel } from './AICostFinderPanel';
import { AISmartPanel } from './AISmartPanel';
import { AIPositionCopilot } from './AIPositionCopilot';
import { BulkAIReviewDrawer, type BulkAIEntry } from './BulkAIReviewDrawer';
// ClassificationPicker used in sub-components
// import { ClassificationPicker } from './ClassificationPicker';
import { VersionHistoryDrawer } from './VersionHistoryDrawer';
import { ModelLinkPanel } from './ModelLinkPanel';
import { ModelLinkReviewPanel } from './ModelLinkReviewPanel';
import { BOQCompareDrawer } from './BOQCompareDrawer';
import { CostBreakdownPanel } from './CostBreakdownPanel';
import { EstimateClassification } from './EstimateClassification';
import { ResourceSummary } from './ResourceSummary';
import { CommentDrawer, type CommentEntry } from './CommentDrawer';
import { PriceAnalysisPanel } from './PriceAnalysisPanel';
import { CandidatesDrawer } from './CandidatesDrawer';
import type { PriceSuggestion } from './CandidatesDrawer';
import { PositionActualsDrawer } from '@/features/costmodel/PositionActualsDrawer';
import { MeasurementDrawer } from './MeasurementDrawer';
import { VariationTraceDrawer } from './VariationTraceDrawer';
import type { VariationLineTraceBadge } from './grid/cellRenderers';
import { getVariationRequestBOQ, type VariationBOQTrace } from '@/features/variations/api';
import { changeKindLabel } from '@/features/variations/VariationSourcePicker';
import { SensitivityChart } from './SensitivityChart';
import { CostRiskPanel } from './CostRiskPanel';
import { MarkupPanel } from './MarkupPanel';
import BOQGrid from './BOQGrid';
import type { BOQGridHandle } from './BOQGrid';
import { allResourcesExpanded, type ResourceExpansionState } from './resourceExpansion';
import { BatchActionBar } from './BatchActionBar';
import { ScenarioDialog } from './ScenarioDialog';
import { SendToTenderDialog } from './SendToTenderDialog';
import { ImportPreviewDialog } from './ImportPreviewDialog';
import { BOQFilterBar, type BoqFilterKind } from './BOQFilterBar';
import { BOQOutline } from './BOQOutline';
import type { TenderPackageRef } from './api';
import type { NormAutoCheckpoint, NormAutoJob, NormAutoApplyItem } from './api';
import { pollSleep } from '@/features/cost-match/api';
import { boqGuide } from './boqGuide';
import { isTextEntryElement, resolveBoqShortcut } from './boqShortcuts';
// evaluateFormula used in BOQGrid, not directly here
// import { evaluateFormula } from './grid/cellEditors';

/* ── Extracted modules ──────────────────────────────────────────────── */

import {
  UNDO_STACK_LIMIT,
  type UndoEntry,
  getVatRate,
  getVatRateFromMarkups,
  getCurrencySymbol,
  getCurrencyCode,
  createFormatter,
  fmtWithCurrency,
  catalogComponentAmounts,
  convertToBase,
  computeQualityScore,
  isResourceDrivenRate,
  type QualityBreakdown,
  type Tip,
} from './boqHelpers';

import { BOQToolbar } from './BOQToolbar';
import { CorpusMatchBanner } from './CorpusMatchBanner';
import { PriceReviewPanel } from './PriceReviewPanel';
import { ExcelPasteModal, type PastedRow } from './ExcelPasteModal';
import { QualityScoreRing, TipsPanel, QuickAddFAB, EmptyBOQOnboarding, ExportWarningDialog } from './BOQSummaryPanel';
import { ActivityPanel } from './ActivityPanel';
import { CostDatabaseSearchModal, AssemblyPickerModal } from './BOQModals';
import { CatalogPickerModal, type CatalogResource } from './CatalogPickerModal';
import { mergeCostDbResources } from './costDbMerge';
import { CustomColumnsDialog } from './CustomColumnsDialog';
import { BOQVariablesDialog } from './BOQVariablesDialog';
import { CostPerAreaBenchmark } from './CostPerAreaBenchmark';
import { RenumberDialog, type RenumberScheme, type RenumberCustom } from './RenumberDialog';
import { LinkedPositionsModal } from './LinkedPositionsModal';
import { PropagateRateModal } from './PropagateRateModal';
import type { PropagationCandidatesResponse } from './api';
import { fmtList } from '@/shared/lib/formatters';

/* ── Re-exports for tests ────────────────────────────────────────────── */

export { getVatRate, getCurrencySymbol, computeQualityScore };
export type { QualityBreakdown };

/**
 * Issue #136 — next collision-free ordinal for a sub-section nested under
 * ``parentOrdinal``. The previous logic only looked at *direct children*
 * and stepped +10 from their max numeric suffix, which collided with any
 * pre-existing ordinal sharing the prefix (e.g. a stray ``01.14`` left
 * behind by an older backend that dropped ``parent_id``) → backend 409,
 * and the user's "Add sub-section" silently did nothing. We now scan
 * EVERY ordinal under the prefix, jump to the next clean multiple of 10,
 * and keep stepping until the candidate is globally unique in the BOQ.
 */
function computeNextSubOrdinal(all: Position[], parentOrdinal: string): string {
  const prefix = `${parentOrdinal}.`;
  const used = new Set(all.map((p) => p.ordinal));
  let maxSuffix = 0;
  for (const p of all) {
    if (!p.ordinal?.startsWith(prefix)) continue;
    const m = p.ordinal.slice(prefix.length).match(/^\d+/);
    if (!m) continue;
    const n = parseInt(m[0], 10);
    if (!Number.isNaN(n) && n > maxSuffix) maxSuffix = n;
  }
  let next = (Math.floor(maxSuffix / 10) + 1) * 10;
  let candidate = `${parentOrdinal}.${String(next).padStart(2, '0')}`;
  while (used.has(candidate)) {
    next += 10;
    candidate = `${parentOrdinal}.${String(next).padStart(2, '0')}`;
  }
  return candidate;
}

/**
 * `select` for the BOQ query. Module level on purpose: React Query reruns an
 * inline `select` on every render of the page, and this one normalises every
 * position and then deep-compares the whole bill against the previous result.
 * With a stable function it runs once per cache write instead of once per
 * render, which on a large bill was a noticeable share of the pause after
 * each saved price.
 */
function selectNormalizedBoq(data: BOQWithPositions): BOQWithPositions {
  return { ...data, positions: normalizePositions(data.positions) };
}

/**
 * The bill as the server sent it, minus the lines this page has deleted.
 *
 * A delete leaves the grid at once but reaches the server only after the undo
 * window, and any refetch in between (every added line causes one) still
 * carries the line. Filtering the fetched bill, rather than the rendered one,
 * keeps the cache itself honest, so the line does not come back after the
 * DELETE has gone out either.
 */
function withoutDeletedRows(data: BOQWithPositions, deletedIds: ReadonlySet<string>): BOQWithPositions {
  if (deletedIds.size === 0 || !Array.isArray(data?.positions)) return data;
  return { ...data, positions: data.positions.filter((p) => !deletedIds.has(p.id)) };
}

/* ══════════════════════════════════════════════════════════════════════ */
/*  BOQEditorPage                                                        */
/* ══════════════════════════════════════════════════════════════════════ */

export function BOQEditorPage() {
  const { t } = useTranslation();
  const { boqId } = useParams<{ boqId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // AI HUB: the chat's pricing/audit hub modes read client_context.boq_id
  // (AIHUB_DESIGN §6) — the open bill IS the working scope.
  const setActiveBOQ = useProjectContextStore((s) => s.setActiveBOQ);
  useEffect(() => {
    if (boqId) setActiveBOQ(boqId);
  }, [boqId, setActiveBOQ]);
  const [searchParams, setSearchParams] = useSearchParams();
  const highlightPositionId = searchParams.get('highlight');
  const [urlHighlightId, setUrlHighlightId] = useState<string | null>(() => searchParams.get('highlight'));
  useEffect(() => {
    if (highlightPositionId) {
      setUrlHighlightId(highlightPositionId);
    }
  }, [highlightPositionId]);
  const { confirm, ...confirmProps } = useConfirm();

  /* ── Data fetching ─────────────────────────────────────────────────── */

  /** Lines deleted on this page, pending or sent, which no refetch may bring back. */
  const deletedIdsRef = useRef<Set<string>>(new Set());

  const { data: boq, isLoading, isError } = useQuery({
    queryKey: ['boq', boqId],
    queryFn: async () => withoutDeletedRows(await boqApi.get(boqId!), deletedIdsRef.current),
    enabled: !!boqId,
    // Keep data fresh for 5 minutes — prevents refetch while user is
    // editing cells in AG Grid (refetch destroys the cell editor and
    // makes typed text disappear mid-keystroke).
    staleTime: 5 * 60_000,
    refetchOnWindowFocus: false,
    // Don't spin forever when the network drops — offlineStore (shared/lib/api.ts)
    // serves cached responses; bail out fast if we're offline and there's no cache.
    networkMode: 'offlineFirst',
    retry: (count) => navigator.onLine && count < 2,
    select: selectNormalizedBoq,
  });

  /* ── Pending AI copilot proposals across the whole bill ────────────
   * Server truth for the aggregate review drawer: needs_review proposals
   * persist on each position's copilot thread until ruled on, so this
   * lets the drawer reopen after a reload/close instead of living only
   * in post-run page state. */
  const { data: copilotPending } = useQuery({
    queryKey: ['boq-copilot-pending', boqId],
    queryFn: () => boqApi.boqCopilotPending(boqId!),
    enabled: !!boqId,
    staleTime: 30_000,
  });

  /* ── Load project for region/currency/locale settings ────────────── */

  const { data: project } = useQuery({
    queryKey: ['project', boq?.project_id],
    queryFn: () => projectsApi.get(boq!.project_id),
    enabled: !!boq?.project_id,
  });

  /* ── Deferred warm-up for non-critical queries ─────────────────────
     The editor's first paint used to fire seven heavy requests at once
     (sensitivity, cost-risk, resource rollup, BIM models, AACE class ...)
     which queued on the connection pool and held the page at ~4s. The
     analysis panels now fetch on expand; the remaining nice-to-haves
     below wait one breath after mount so the grid data wins the race. */
  const [deferredReady, setDeferredReady] = useState(false);
  useEffect(() => {
    const id = window.setTimeout(() => setDeferredReady(true), 1500);
    return () => window.clearTimeout(id);
  }, []);

  /* ── Fetch BIM models for the project (used for mini 3D preview) ─── */

  const { data: bimModelsData } = useQuery({
    queryKey: ['bim-models', boq?.project_id],
    queryFn: () => fetchBIMModels(boq!.project_id),
    enabled: !!boq?.project_id && deferredReady,
    staleTime: 10 * 60_000,
  });

  /** First ready BIM model ID — passed to BOQGrid for mini geometry previews. */
  const bimModelId = useMemo(() => {
    const models = bimModelsData?.items;
    if (!models || models.length === 0) return null;
    const ready = models.find((m) => m.status === 'ready' && (m.element_count ?? 0) > 0);
    return ready?.id ?? null;
  }, [bimModelsData]);

  const currencySymbol = useMemo(() => getCurrencySymbol(project?.currency), [project?.currency]);
  const currencyCode = useMemo(() => getCurrencyCode(project?.currency), [project?.currency]);
  // A screen follows its reader, a document follows its project. This is the
  // screen, so the bill is written the way the person looking at it asked for
  // numbers to be written, exactly like every other register. It used to be
  // written the way the project's region implied, which is why the same amount
  // read one way here and another on the finance page of the same project.
  //
  // The document half of that rule is not lost, it is unbuilt. A GAEB file, a
  // PDF offer and an invoice under EN 16931 are read by the recipient rather
  // than by us, so those follow the project, and when one of them needs a
  // locale it will be resolved from the country code the project stores. The
  // map that used to answer this line could not have done that job: it was
  // keyed by the label the project form displays while the form saves the
  // option value, so it matched thirteen of its thirty-one regions and none of
  // the demo projects at all.
  const locale = useNumberLocale();
  // Issue #270 - the user's measurement-system preference, threaded into the
  // client-side PDF export so quantities + unit labels print in the chosen
  // system (storage stays metric-canonical; only the export boundary
  // converts). The PDF only: this said "Excel/PDF" while the Excel call never
  // passed it, and Excel is now the server's, which documents itself as
  // canonical metric whatever this preference says.
  const measurementSystem = usePreferencesStore((s) => s.measurementSystem);
  // Issue #287: display<->metric conversion seam for batch write actions. The
  // grid renders/edits in the chosen system while storage stays canonical, so
  // absolute batch values typed by the user must be reversed to metric here.
  const displayQuantity = useDisplayQuantity();
  /**
   * Project FX template (RFC 37 / Issue #93) — flatten to the shape BOQGrid
   * expects (`currency` + numeric `rate`). The API returns `code` and a
   * decimal-precise string, so coerce here once.
   */
  const fxRates = useMemo(
    () =>
      (project?.fx_rates ?? [])
        .map((fx) => ({
          currency: fx.code,
          rate: Number(fx.rate),
          label: fx.label ?? undefined,
        }))
        .filter((fx) => fx.currency && Number.isFinite(fx.rate)),
    [project?.fx_rates],
  );

  // Custom columns from BOQ metadata
  const boqCustomColumns = useMemo(() => {
    const raw = boq as unknown as Record<string, unknown> | undefined;
    const meta = raw?.metadata ?? raw?.metadata_;
    if (!meta || typeof meta !== 'object') return [];
    return (meta as Record<string, unknown>).custom_columns as import('./grid/columnDefs').CustomColumnDef[] ?? [];
  }, [boq]);

  // BOQ-scoped named variables ($GFA, $LABOR_RATE, …) — read from the same
  // metadata bag and forwarded to the grid so calculated custom columns
  // can resolve them. v2.7.0/E.
  const boqVariables = useMemo<import('./api').BOQVariable[]>(() => {
    const raw = boq as unknown as Record<string, unknown> | undefined;
    const meta = raw?.metadata ?? raw?.metadata_;
    if (!meta || typeof meta !== 'object') return [];
    const vs = (meta as Record<string, unknown>).variables;
    if (!Array.isArray(vs)) return [];
    return vs as import('./api').BOQVariable[];
  }, [boq]);

  // Gross floor area from the BOQ $GFA variable - drives the cost-per-m2
  // benchmark strip. Null (no numeric $GFA set) hides the strip entirely, so
  // it never shows a figure divided by an unknown area.
  const grossFloorArea = useMemo<number | null>(() => {
    const v = boqVariables.find((x) => x.name.trim().toUpperCase() === 'GFA');
    if (!v) return null;
    const n = typeof v.value === 'number' ? v.value : parseFloat(String(v.value));
    return Number.isFinite(n) && n > 0 ? n : null;
  }, [boqVariables]);
  const fmt = useMemo(
    () => createFormatter(locale),
    [locale],
  );

  const { data: markupsData } = useQuery({
    queryKey: ['boq-markups', boqId],
    queryFn: () => boqApi.getMarkups(boqId!),
    enabled: !!boqId,
    staleTime: 5 * 60_000,
    refetchOnWindowFocus: false,
    retry: (failCount, error) => {
      if (error instanceof ApiError && error.status === 404) return false;
      return failCount < 3;
    },
  });

  const markups: Markup[] = markupsData?.markups ?? [];

  /* ── Authoritative Grand Total (audit #156) ───────────────────────────
   *  The toolbar's Grand-Total card used to print a client-side chain whose
   *  tax came from ``getVatRateFromMarkups`` — a ``.find`` that takes only the
   *  FIRST percentage tax markup. The shipped Brazil BDI template creates two
   *  (PIS+COFINS 3.65% and ISS 3.0%, ``service.py`` DEFAULT_MARKUP_TEMPLATES),
   *  so the card silently under-stated the total by ~3% of the subtotal while
   *  the Cost Breakdown panel a screen below printed the full figure under the
   *  same "Grand Total" label. A fixed-amount tax markup vanished from the card
   *  entirely, and a reordered tax markup landed on the wrong base.
   *
   *  Widening the ``.find`` into a ``.reduce`` would have left two producers of
   *  one number, and the next template shape would have split them again. So
   *  the card now READS the server's figure instead of racing it. This query
   *  deliberately uses the SAME key and the SAME queryFn as CostBreakdownPanel
   *  (``CostBreakdownPanel.tsx``): React Query serves both observers from one
   *  cache entry, so the two renders of "Grand Total" cannot disagree at any
   *  point in time, loading and refetching included. Keep the options aligned
   *  with that panel — divergent options on a shared key cause refetch thrash.
   *
   *  Authority: ``BOQService.get_cost_breakdown`` in
   *  ``backend/app/modules/boq/service.py`` — ``direct_cost + Σ(every active
   *  markup)``, N tax lines and fixed amounts included, each at its own
   *  ``sort_order`` position in the cascade.
   *
   *  Enabled to mirror the panel's own mount guard (``boqId && hasPositions``)
   *  so a BOQ with no positions issues no extra request.
   */
  const { data: costBreakdown } = useQuery({
    queryKey: ['boq-cost-breakdown', boqId],
    queryFn: () => boqApi.getCostBreakdown(boqId!),
    enabled: !!boqId && (boq?.positions.length ?? 0) > 0,
    staleTime: 5000,
  });

  /* Issue #136 — server-enforced deep-nesting cap. Static across the
   * session; the editor disables "add child / sub-section" once a row is
   * this deep and shows an i18n tooltip. Falls back to the mirrored
   * constant so the UI never blocks nesting the backend would accept. */
  const { data: boqLimits } = useQuery({
    queryKey: ['boq-limits'],
    queryFn: () => boqApi.getLimits(),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
  });
  const maxNestingDepth =
    boqLimits?.max_nesting_depth ?? DEFAULT_MAX_NESTING_DEPTH;

  /**
   * VAT rate driven from the `tax`-category markup row — single source of
   * truth shared with the backend PDF/Excel exports. Returns 0 (No VAT)
   * when no tax markup exists. Never falls back to a country default.
   */
  const vatRate = useMemo(() => getVatRateFromMarkups(markups), [markups]);

  const addToast = useToastStore((s) => s.addToast);
  const removeToast = useToastStore((s) => s.removeToast);
  const addRecent = useRecentStore((s) => s.addRecent);

  /**
   * Issue #157 (skolodi) — persist an FX rate typed in the per-resource
   * currency popover straight into the PROJECT ``fx_rates``.
   *
   * Root cause of the long-standing "section total doesn't update when I
   * change a resource's currency" report: the inline rate editor only wrote
   * to the device-local global FX store, but the section subtotal converts
   * exclusively through the PROJECT ``fx_rates`` table (so does the backend
   * rollup and every export). A rate that never reached the project was
   * therefore invisible to the sum — switching EUR↔USD (neither in the
   * project) produced an identical, unconverted total while ARS (which the
   * user HAD added to the project) recomputed. Writing the rate to the
   * project closes the gap everywhere at once.
   *
   * Optimistically patches the cached project so the grid recomputes the
   * instant the rate is entered; rolls back and warns if the save is
   * rejected (e.g. a viewer without project-edit access).
   */
  const handleUpsertProjectFxRate = useCallback(
    async (code: string, rate: number) => {
      const projectId = boq?.project_id;
      const upper = (code || '').trim().toUpperCase();
      if (!projectId || !upper || !Number.isFinite(rate) || rate <= 0) return;
      const base = getCurrencyCode(project?.currency).toUpperCase();
      if (upper === base) return; // base currency never needs a rate
      const rateStr = String(rate);
      const existing = (project?.fx_rates ?? []) as ProjectFxRate[];
      const has = existing.some((r) => (r.code || '').toUpperCase() === upper);
      const next: ProjectFxRate[] = has
        ? existing.map((r) =>
            (r.code || '').toUpperCase() === upper ? { ...r, rate: rateStr } : r,
          )
        : [...existing, { code: upper, rate: rateStr }];

      const key = ['project', projectId];
      const prev = queryClient.getQueryData<Project>(key);
      queryClient.setQueryData<Project>(key, (p) =>
        p ? { ...p, fx_rates: next } : p,
      );
      try {
        await projectsApi.update(projectId, { fx_rates: next });
        queryClient.invalidateQueries({ queryKey: key });
      } catch {
        // Restore the pre-optimistic project; the device-global store still
        // holds the rate so the resource row keeps showing the conversion.
        if (prev) queryClient.setQueryData<Project>(key, prev);
        addToast({
          type: 'warning',
          title: t('boq.fx_rate_save_failed', {
            defaultValue: 'Could not save the FX rate to the project',
          }),
          message: t('boq.fx_rate_save_failed_hint', {
            defaultValue:
              'The rate is applied on this device but was not saved to the shared project - you may not have edit access. Ask the project owner to add it under Settings → FX rates.',
          }),
        });
      }
    },
    [boq?.project_id, project?.currency, project?.fx_rates, queryClient, addToast, t],
  );

  // Track BOQ as recent item
  useEffect(() => {
    if (boq && boqId) {
      addRecent({
        type: 'boq',
        id: boqId,
        title: boq.name || t('boq.untitled', { defaultValue: 'Untitled BOQ' }),
        url: `/boq/${boqId}`,
      });
    }
  }, [boq, boqId, addRecent]);

  /* ── Batch selection state ──────────────────────────────────────────── */

  const [selectedPositionIds, setSelectedPositionIds] = useState<string[]>([]);
  /**
   * Issue #139 — the partida the user last clicked / keyboard-focused
   * (independent of the checkbox selection). The grid disables
   * click-selection, so without this a plain "click a row then Add
   * Position" left ``selectedPosition`` null and the new row landed at
   * the LAST section instead of below the clicked row.
   */
  const [activePositionId, setActivePositionId] = useState<string | null>(null);
  const handleActiveRowChange = useCallback((id: string | null) => {
    setActivePositionId(id);
  }, []);
  const selectedPosition = useMemo(() => {
    // Prefer an explicit single checkbox selection; otherwise fall back
    // to the row the user is actively working in (clicked / focused) so
    // insert-below-selected works for the common click-then-add flow.
    if (selectedPositionIds.length === 1) {
      return boq?.positions.find((p) => p.id === selectedPositionIds[0]) ?? null;
    }
    if (selectedPositionIds.length === 0 && activePositionId) {
      return boq?.positions.find((p) => p.id === activePositionId) ?? null;
    }
    return null;
  }, [selectedPositionIds, activePositionId, boq?.positions]);
  const boqGridRef = useRef<BOQGridHandle>(null);

  /**
   * Priced rows the confirm action can still do something for: machine
   * suggestions awaiting a ruling AND every priced line a person owns
   * (typed, adopted from another bill, imported with rates) that has not
   * been learned at its current rate/unit/text yet. Without the second
   * class, a fully human-priced bill showed no confirm affordance at all
   * and its ratified prices could never reach the corpus.
   */
  const unconfirmedCorpusCount = useMemo(() => {
    return (boq?.positions ?? []).filter((p) => {
      if (isSection(p)) return false;
      const basis = p.price_basis ?? '';
      // Settled or suggestion-less outcomes can never take a ruling.
      if (basis === 'corpus_rejected' || basis === 'corpus_no_match') return false;
      const rate = Number(p.unit_rate ?? 0);
      if (!(rate > 0)) return false;
      // Already learned at this exact rate/unit/text: the confirm sweep
      // stamps metadata.cost_match.learned as the claim fingerprint -
      // drift on any of the three re-opens the row.
      const learned = (
        p.metadata as { cost_match?: { learned?: { rate?: string; unit?: string; desc?: string } } } | undefined
      )?.cost_match?.learned;
      if (
        learned &&
        Math.abs(Number(learned.rate) - rate) < 1e-6 &&
        (learned.unit ?? '') === (p.unit ?? '') &&
        (learned.desc ?? '') === (p.description ?? '')
      )
        return false;
      return true;
    }).length;
  }, [boq?.positions]);

  /** Tracks the pending deferred delete so it can be cancelled by undo. */
  const pendingDeleteRef = useRef<{
    timeoutId: ReturnType<typeof setTimeout>;
    positionSnapshot: Position;
    toastId: string;
  } | null>(null);

  /* ── Undo / Redo stacks ───────────────────────────────────────────── */

  const undoStackRef = useRef<UndoEntry[]>([]);
  const redoStackRef = useRef<UndoEntry[]>([]);
  const [undoRedoVersion, setUndoRedoVersion] = useState(0);
  /** Flag to suppress undo recording during undo/redo-triggered mutations. */
  const isUndoRedoInProgressRef = useRef(false);
  /** Stable ref for handleAddPosition — allows keyboard shortcut access before declaration. */
  const addPositionRef = useRef<(() => void) | null>(null);
  /** Stable ref for handleDuplicatePosition — allows keyboard shortcut access before declaration. */
  const duplicatePositionRef = useRef<((id: string) => void) | null>(null);
  /** Stable ref for trackedDelete — allows keyboard shortcut access before declaration. */
  const trackedDeleteRef = useRef<((id: string) => void) | null>(null);
  /** Stable ref for handleExport — allows keyboard shortcut access before declaration. */
  const handleExportRef = useRef<((format: string) => void) | null>(null);
  /** Stable ref for the AI-copilot toggle (Alt+I) — set after declaration so
   *  the keyboard handler can reach it without widening its dependency array. */
  const toggleAICopilotRef = useRef<(() => void) | null>(null);

  // Derived booleans that re-evaluate when undoRedoVersion changes
  const canUndo = undoRedoVersion >= 0 && undoStackRef.current.length > 0;
  const canRedo = undoRedoVersion >= 0 && redoStackRef.current.length > 0;

  /* ── Mutations ─────────────────────────────────────────────────────── */

  /** Invalidate all BOQ-related queries after any data change. */
  const invalidateAll = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
    queryClient.invalidateQueries({ queryKey: ['boq-cost-breakdown', boqId] });
    queryClient.invalidateQueries({ queryKey: ['boq-resource-summary', boqId] });
    queryClient.invalidateQueries({ queryKey: ['boq-markups', boqId] });
    queryClient.invalidateQueries({ queryKey: ['boq-activity', boqId] });
  }, [queryClient, boqId]);

  /**
   * Sibling rollups (cost breakdown, resource summary, markups, activity)
   * depend on totals, so they DO need to refetch after position edits — but
   * each refetch is a small query and firing them on every keystroke commit
   * creates a 5-request waterfall per cell edit. Debounce by 400ms so that
   * a burst of edits collapses into one refresh wave.
   *
   * Crucially, the BIG ['boq', boqId] query is NOT invalidated here — the
   * mutation's onSuccess merges the server response straight into the cache
   * via setQueryData, so we never need a full BOQ refetch after a PATCH.
   */
  const siblingDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const invalidateSiblingsDebounced = useCallback(() => {
    if (siblingDebounceRef.current) clearTimeout(siblingDebounceRef.current);
    siblingDebounceRef.current = setTimeout(() => {
      queryClient.invalidateQueries({ queryKey: ['boq-cost-breakdown', boqId] });
      queryClient.invalidateQueries({ queryKey: ['boq-resource-summary', boqId] });
      queryClient.invalidateQueries({ queryKey: ['boq-markups', boqId] });
      queryClient.invalidateQueries({ queryKey: ['boq-activity', boqId] });
      siblingDebounceRef.current = null;
    }, 400);
  }, [queryClient, boqId]);

  // Cleanup the debounce timer on unmount so we don't fire after teardown.
  useEffect(() => {
    return () => {
      if (siblingDebounceRef.current) {
        clearTimeout(siblingDebounceRef.current);
        siblingDebounceRef.current = null;
      }
    };
  }, []);

  const [newPositionId, setNewPositionId] = useState<string | null>(null);

  const addMutation = useMutation({
    mutationFn: (data: CreatePositionData) => boqApi.addPosition(data),
    onSuccess: (addedPosition) => {
      invalidateAll();
      // Issue #139 — make the freshly added row the active insert anchor
      // so the NEXT "Add Position" chains below it without requiring an
      // explicit click. beginEditDescription sets focus (and thus the
      // anchor) for the normal path, but the linked-instance and undo/redo
      // paths skip it — this explicit update covers all branches.
      setActivePositionId(addedPosition.id);
      // Highlight new position and scroll to it
      setNewPositionId(addedPosition.id);
      setTimeout(() => setNewPositionId(null), 3000);
      // Scroll grid to new position after data refetches
      setTimeout(() => {
        const gridApi = boqGridRef.current;
        if (gridApi) {
          try {
            (gridApi as unknown as { clearSelection: () => void }).clearSelection();
          } catch { /* ignore */ }
        }
      }, 500);
      // Issue #127 — when the create collided with an existing project code
      // and reuse applied, the backend returns a LINKED INSTANCE (its own
      // ordinal + own editable quantity) instead of a 409. Surface that
      // clearly so the user understands the code was reused, not rejected.
      if (addedPosition.link_role === 'instance') {
        const sharedCount =
          (typeof addedPosition.linked_instance_count === 'number'
            ? addedPosition.linked_instance_count
            : 0) + 1;
        addToast({
          type: 'success',
          title: t('boq.reuse_code_title', {
            defaultValue: 'Reused code {{code}}',
            code: addedPosition.reference_code ?? addedPosition.ordinal,
          }),
          message: t('boq.reuse_code_msg', {
            defaultValue:
              'Linked instance created - {{count}} positions share this code. Its quantity is independently editable.',
            count: sharedCount,
          }),
        });
      } else {
        addToast({ type: 'success', title: t('boq.position_added', { defaultValue: 'Position added' }), message: t('boq.position_added_edit_hint', { defaultValue: 'Type the description, then Tab through unit, quantity & rate' }) });
        // Open the freshly-added leaf row directly in inline edit on its
        // Description cell so the user types straight away instead of
        // hunting for a cell to click. Skipped on undo/redo restore so a
        // recovered position never pops an unexpected editor.
        if (!isUndoRedoInProgressRef.current) {
          setTimeout(() => boqGridRef.current?.beginEditDescription(addedPosition.id), 250);
        }
      }
      // Record undo entry for the newly added position (skip if triggered by undo/redo)
      if (!isUndoRedoInProgressRef.current) {
        undoStackRef.current.push({
          type: 'add',
          positionId: addedPosition.id,
          oldData: null,
          newData: null,
          positionSnapshot: addedPosition,
        });
        if (undoStackRef.current.length > UNDO_STACK_LIMIT) {
          undoStackRef.current.shift();
        }
        redoStackRef.current = [];
        setUndoRedoVersion((v) => v + 1);
      }
      isUndoRedoInProgressRef.current = false;
    },
    onError: (err: Error) => {
      addToast({ type: 'error', title: t('boq.add_failed', { defaultValue: 'Failed to add position' }), message: err.message });
    },
  });

  /* ── Rate propagation prompt ─────────────────────────────────────────
   * A rate commit on one line asks whether identical unpriced siblings in
   * this bill should carry the same figure. The modal only opens when the
   * server reports candidates; the lookup is advisory - a failed probe
   * must never break the edit that triggered it. */
  const [propagatePrompt, setPropagatePrompt] = useState<{
    data: PropagationCandidatesResponse;
    rate: number;
  } | null>(null);

  const checkRatePropagation = useCallback(async (posId: string, rate: number) => {
    try {
      const resp = await boqApi.propagationCandidates(posId);
      if (resp.candidates.length > 0) {
        setPropagatePrompt({ data: resp, rate });
      }
    } catch {
      // Advisory only - the edit already succeeded, the prompt is optional.
    }
  }, []);

  // PATCHes to the SAME position are chained: a cell-edit burst fires the
  // second edit before the first's response refreshed our version, which
  // would produce a spurious 409 on our own write. Queuing per position
  // lets each PATCH re-read the version the previous response stamped.
  // Different rows still go out in parallel.
  const updateChainsRef = useRef(new Map<string, Promise<unknown>>());

  const updateMutation = useMutation({
    mutationFn: ({ id, data }: { id: string; data: UpdatePositionData }) => {
      const readVersionPayload = () => {
        // Lost-update guard: send the row version this cache last saw. The
        // server answers 409 when another writer (another tab, a match run,
        // the review hub) touched the row in between, so the edit cannot
        // silently clobber their newer write. Version is opt-in server-side,
        // so a row we cannot locate simply skips the guard.
        const cached = queryClient.getQueryData<{ positions?: Position[] }>(['boq', boqId]);
        const known = cached?.positions?.find((p) => p.id === id);
        return known?.version != null ? { ...data, version: known.version } : data;
      };
      const chain = (updateChainsRef.current.get(id) ?? Promise.resolve())
        .catch(() => {})
        .then(() => boqApi.updatePosition(id, readVersionPayload()))
        .finally(() => {
          // Only clear when the map still holds THIS chain: a later edit
          // may already have queued behind us, and deleting its entry
          // would let the next edit bypass the queue entirely - two
          // in-flight PATCHes on one position is the exact race this
          // chain exists to prevent.
          if (updateChainsRef.current.get(id) === chain) {
            updateChainsRef.current.delete(id);
          }
        });
      updateChainsRef.current.set(id, chain);
      return chain;
    },
    // ── Optimistic update, full pattern (Bug: edit jumps back to old then
    // reappears) ─────────────────────────────────────────────────────────
    // 1. Cancel in-flight ['boq', boqId] refetches so a slow GET that was
    //    issued before the user typed cannot land AFTER setQueryData and
    //    overwrite the optimistic value.
    // 2. Snapshot the previous cache so onError can roll back without a
    //    refetch round-trip (which would also briefly show old values).
    // 3. setQueryData paints the user's edit instantly.
    // 4. onSuccess splices the server response (the authoritative
    //    PositionResponse) into the cache directly — no full BOQ refetch.
    //    Sibling rollups (cost-breakdown, resource-summary, markups,
    //    activity) refresh via a 400ms debounce so a burst of cell edits
    //    collapses into ONE refresh wave instead of 4 GETs per keystroke.
    onMutate: async ({ id, data }: { id: string; data: UpdatePositionData }) => {
      await queryClient.cancelQueries({ queryKey: ['boq', boqId] });
      const previous = queryClient.getQueryData(['boq', boqId]);
      queryClient.setQueryData(['boq', boqId], (old: unknown) => {
        if (!old || typeof old !== 'object') return old;
        const cur = old as { positions: Position[]; [k: string]: unknown };
        return {
          ...cur,
          positions: cur.positions.map((p) => {
            if (p.id !== id) return p;
            const next = { ...p, ...data } as Position;
            if (data.quantity !== undefined || data.unit_rate !== undefined) {
              // Mirror backend semantics (boq/service.py::_compute_total):
              // total = quantity × unit_rate, no VAT, no markups. Markups
              // are layered on top in derived selectors, not stored here.
              next.total = (next.quantity ?? 0) * (next.unit_rate ?? 0);
            }
            if (data.quantity !== undefined) {
              // Manual edit clears BIM/PDF/DWG source badges. The picker /
              // takeoff link callers explicitly include the relevant key in
              // `data.metadata` so we preserve it in that case — that's the
              // signal the new value IS authoritative provenance.
              const incomingMeta = (data.metadata ?? {}) as Record<string, unknown>;
              const preservesBim = 'bim_qty_source' in incomingMeta;
              const preservesPdf = 'pdf_measurement_source' in incomingMeta;
              const preservesDwg = 'dwg_annotation_source' in incomingMeta;
              if (!preservesBim || !preservesPdf || !preservesDwg) {
                const meta = { ...(next.metadata ?? {}) } as Record<string, unknown>;
                if (!preservesBim) delete meta.bim_qty_source;
                if (!preservesPdf) delete meta.pdf_measurement_source;
                if (!preservesDwg) delete meta.dwg_annotation_source;
                next.metadata = meta;
              }
              next.validation_status = 'pending';
            }
            return next;
          }),
        };
      });
      return { previous };
    },
    onSuccess: (updated, updateVars) => {
      // Splice the authoritative server response straight into the cache.
      // Avoids a full ['boq', boqId] refetch, which on large BOQs is the
      // single biggest source of edit-to-paint latency.
      const normalized = normalizePosition(updated);
      queryClient.setQueryData(['boq', boqId], (old: unknown) => {
        if (!old || typeof old !== 'object') return old;
        const cur = old as { positions: Position[]; [k: string]: unknown };
        return {
          ...cur,
          positions: cur.positions.map((p) => (p.id === normalized.id ? normalized : p)),
        };
      });
      // Sibling rollups depend on totals; refresh them with a debounce so
      // bursts of edits coalesce into a single refresh wave.
      invalidateSiblingsDebounced();

      // ── Issue #127: linked-position feedback ─────────────────────────
      const meta = (normalized.metadata ?? {}) as Record<string, unknown>;
      const prop = meta.link_propagation as
        | {
            propagated_to?: number;
            unlinked?: boolean;
            resource_propagated_to?: number;
            locked_skipped?: number;
            locked_boqs?: { id: string; name: string }[];
          }
        | undefined;

      // (a) Master definition edit fanned out to N linked instances. Those
      // rows live elsewhere in the BOQ (possibly another section) so the
      // spliced single-position cache update above is NOT enough — pull a
      // fresh BOQ so every linked instance repaints with the new definition.
      if (prop && typeof prop.propagated_to === 'number' && prop.propagated_to > 0) {
        queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
        addToast({
          type: 'info',
          title: t('boq.link_propagated_title', {
            defaultValue: 'Definition propagated',
          }),
          message: t('boq.link_propagated_msg', {
            defaultValue:
              'Updated {{count}} linked position(s) across this project.',
            count: prop.propagated_to,
          }),
        });
      }

      // (a2) Issue #133 — a master RESOURCE definition edit fanned out to
      // resource instances on OTHER positions sharing that code. Those
      // rows are elsewhere in the BOQ, so refetch and inform the user.
      if (
        prop &&
        typeof prop.resource_propagated_to === 'number' &&
        prop.resource_propagated_to > 0
      ) {
        queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
        addToast({
          type: 'info',
          title: t('boq.resource_link_propagated_title', {
            defaultValue: 'Resource definition propagated',
          }),
          message: t('boq.resource_link_propagated_msg', {
            defaultValue:
              'Updated the shared resource on {{count}} other position(s) across this project.',
            count: prop.resource_propagated_to,
          }),
        });
      }

      // (a3) Linked lines in LOCKED bills are never rewritten: an approved
      // bill keeps its money until someone unlocks or revises it. Say how
      // many kept the old definition and in which bills, so the estimator
      // does not assume the whole project follows the new one.
      if (prop && typeof prop.locked_skipped === 'number' && prop.locked_skipped > 0) {
        const bills = Array.isArray(prop.locked_boqs)
          ? prop.locked_boqs.map((b) => b.name)
          : [];
        addToast(
          {
            type: 'warning',
            title: t('boq.link_locked_skipped_title', {
              defaultValue: 'Locked estimates left unchanged',
            }),
            message: t('boq.link_locked_skipped_msg', {
              defaultValue:
                '{{count}} linked position(s) in locked estimates kept the old definition: {{bills}}. Unlock those estimates or create a revision to take the change.',
              count: prop.locked_skipped,
              bills: fmtList(bills, 'prose'),
            }),
          },
          { duration: 9000 },
        );
      }

      // (b) Editing a linked INSTANCE's definition diverged it — the backend
      // auto-unlinked it (link_role now null) and attached a quality
      // warning. Surface that PROMINENTLY so the user knows this position no
      // longer follows the shared code (customer: "alertar al usuario").
      const warnings = Array.isArray(meta.boq_quality_warnings)
        ? (meta.boq_quality_warnings as unknown[]).filter(
            (w): w is string => typeof w === 'string',
          )
        : [];
      const unlinkWarning = warnings.find((w) =>
        w.toLowerCase().includes('unlinked it from code'),
      );
      if (prop?.unlinked || unlinkWarning) {
        addToast(
          {
            type: 'warning',
            title: t('boq.link_unlinked_title', {
              defaultValue: 'Position unlinked from shared code',
            }),
            message:
              unlinkWarning ??
              t('boq.link_unlinked_msg', {
                defaultValue:
                  'Your edit changed this linked copy, so it no longer follows the shared code. If you did not mean to diverge it, change its code back instead.',
              }),
          },
          { duration: 9000 },
        );
      }

      // A committed rate asks whether identical unpriced lines take the
      // same figure (byte-twins like "зидария d=8см" repeated down a bill).
      // Fires only when THIS request carried unit_rate - a description
      // edit on an already-priced row must not re-ask. The stored
      // response value is the rate offered, not the raw keystroke.
      const sentRate = updateVars?.data?.unit_rate;
      const committed = Number(normalized.unit_rate);
      if (sentRate != null && Number(sentRate) > 0 && Number.isFinite(committed) && committed > 0) {
        void checkRatePropagation(normalized.id, committed);
      }
    },
    onError: (err: Error, _vars, ctx) => {
      // Restore the snapshot synchronously — no refetch flicker.
      if (ctx?.previous !== undefined) {
        queryClient.setQueryData(['boq', boqId], ctx.previous);
      }
      // A 409 means the row changed under us: our cache is provably stale,
      // so pull the authoritative BOQ so the grid shows what it collided
      // with rather than the value we rolled back to.
      if ((err as { status?: number }).status === 409) {
        void queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
      }
      addToast({ type: 'error', title: t('boq.update_failed', { defaultValue: 'Failed to update position' }), message: err.message });
    },
  });
  // The mutation RESULT object is new on every render (and on every state
  // change of the mutation), so a callback that lists `updateMutation` as a
  // dependency is rebuilt constantly and takes BOQGrid with it. React Query v5
  // keeps `mutate` itself stable for the life of the component and always
  // runs the latest options, so the handlers handed to the grid depend on it.
  const updatePositionMutate = updateMutation.mutate;

  const deleteMutation = useMutation({
    mutationFn: (id: string) => {
      // A section may still have children (incl. nested sub-sections)
      // when deleted via keyboard / undo-redo. Without cascade the
      // backend 409s and the delete silently fails. Leaves are
      // unaffected (no children → cascade is a harmless no-op).
      const target = boq?.positions.find((p) => p.id === id);
      return boqApi.deletePosition(
        id,
        target && isSection(target) ? { cascade: true } : undefined,
      );
    },
    // Don't invalidate the main BOQ query on success — we already removed
    // the position from the cache optimistically in `trackedDelete`. A
    // refetch here would race with concurrent pending deletes (batch
    // delete, rapid sequential deletes) and bring back rows that were
    // optimistically removed but whose API call is still in flight.
    // Sidecar queries (rollups / activity feed) are safe to refresh.
    onMutate: (id: string) => {
      deletedIdsRef.current.add(id);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['boq-cost-breakdown', boqId] });
      queryClient.invalidateQueries({ queryKey: ['boq-resource-summary', boqId] });
      queryClient.invalidateQueries({ queryKey: ['boq-markups', boqId] });
      queryClient.invalidateQueries({ queryKey: ['boq-activity', boqId] });
    },
    onError: (err: Error, id: string) => {
      // The server rejected the delete — re-sync the BOQ so the row
      // reappears (otherwise the user sees a phantom-deleted position
      // that's still on the server).
      deletedIdsRef.current.delete(id);
      queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
      addToast({ type: 'error', title: t('boq.delete_failed', { defaultValue: 'Failed to delete position' }), message: err.message });
    },
  });

  const [renumberDialogOpen, setRenumberDialogOpen] = useState(false);

  const renumberMutation = useMutation({
    mutationFn: ({ scheme, pad, start, step }: { scheme: RenumberScheme; pad: boolean; start?: number; step?: number }) =>
      boqApi.renumberPositions(boqId!, { scheme, pad, start, step }),
    onSuccess: (result) => {
      invalidateAll();
      setRenumberDialogOpen(false);
      addToast({
        type: 'success',
        title: t('boq.renumber_done', {
          defaultValue: '{{count}} positions renumbered',
          count: result.renumbered,
        }),
        message: t('boq.renumber_done_hint', {
          defaultValue: 'Order preserved - only ordinals were rewritten. Undo with Ctrl+Z is not supported for renumber.',
        }),
      });
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: t('boq.renumber_failed', { defaultValue: 'Renumber failed' }),
        message: err instanceof Error ? err.message : '',
      });
    },
  });

  const lockMutation = useMutation({
    mutationFn: () => apiPost(`/v1/boq/boqs/${boqId}/lock/`, {}),
    onSuccess: () => {
      invalidateAll();
      // The lock itself makes the bill the project budget (server side), so
      // the toast no longer offers "Create Budget" as a next step.
      addToast(
        {
          type: 'success',
          title: t('boq.locked_success', { defaultValue: 'Estimate locked' }),
          message: t('boq.locked_budget_seeded', {
            defaultValue: 'Estimate locked. Its total is now the project budget.',
          }),
        },
        { duration: 8000 },
      );
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: t('boq.lock_failed', { defaultValue: 'Lock failed' }),
        message: err instanceof Error ? err.message : '',
      });
    },
  });

  const handleLock = useCallback(async () => {
    // Lock is irreversible without admin unlock — confirm before mutating (Bug 8).
    const ok = await confirm({
      title: t('boq.lock_title', { defaultValue: 'Lock estimate?' }),
      message: t('boq.lock_confirm', {
        defaultValue:
          'Lock this estimate? Locked estimates cannot be edited. Unlocking requires admin privileges.',
      }),
      confirmLabel: t('boq.lock', { defaultValue: 'Lock' }),
      variant: 'warning',
    });
    if (!ok) return;
    lockMutation.mutate();
  }, [confirm, lockMutation, t]);

  const unlockMutation = useMutation({
    mutationFn: () => apiPost(`/v1/boq/boqs/${boqId}/unlock/`, {}),
    onSuccess: () => {
      invalidateAll();
      addToast({ type: 'success', title: t('boq.unlocked_success', { defaultValue: 'Estimate unlocked' }) });
    },
    onError: (err) => {
      addToast({ type: 'error', title: t('boq.unlock_failed', { defaultValue: 'Unlock failed' }), message: err instanceof Error ? err.message : '' });
    },
  });

  const handleUnlock = useCallback(() => {
    unlockMutation.mutate();
  }, [unlockMutation]);

  const createBudgetMutation = useMutation({
    mutationFn: () =>
      apiPost<{ created: number; budget_lines_created?: number }>(
        `/v1/boq/boqs/${boqId}/create-budget/`,
        {},
      ),
    onSuccess: (data) => {
      if (!data.created && !data.budget_lines_created) {
        addToast({
          type: 'info',
          title: t('boq.budget_up_to_date', { defaultValue: 'The project budget already includes this estimate' }),
        });
        return;
      }
      addToast({
        type: 'success',
        title: t('boq.budget_created', { defaultValue: 'Budget created' }),
        // Report both layers: finance budget categories AND the 5D cost-spine
        // budget lines (one per position) the backend now creates alongside.
        message: t('boq.budget_created_desc_full', {
          defaultValue: 'Budget created: {{count}} categories, {{lines}} cost lines',
          count: data.created ?? 0,
          lines: data.budget_lines_created ?? 0,
        }),
      });
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: t('boq.budget_create_failed', { defaultValue: 'Budget creation failed' }),
        message: err instanceof Error ? err.message : '',
      });
    },
  });

  const handleCreateBudget = useCallback(() => {
    createBudgetMutation.mutate();
  }, [createBudgetMutation]);

  const createRevisionMutation = useMutation({
    mutationFn: () => apiPost<{ id: string }>(`/v1/boq/boqs/${boqId}/create-revision/`, {}),
    onSuccess: (result) => {
      invalidateAll();
      addToast({
        type: 'success',
        title: t('boq.revision_created', { defaultValue: 'Revision created' }),
      });
      if (result?.id) {
        navigate(`/boq/${result.id}`);
      }
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: t('boq.revision_failed', { defaultValue: 'Create revision failed' }),
        message: err instanceof Error ? err.message : '',
      });
    },
  });

  const handleCreateRevision = useCallback(() => {
    createRevisionMutation.mutate();
  }, [createRevisionMutation]);

  const handleRenumber = useCallback(() => {
    setRenumberDialogOpen(true);
  }, []);

  const handleRenumberApply = useCallback(
    (scheme: RenumberScheme, pad: boolean, custom: RenumberCustom) => {
      renumberMutation.mutate({ scheme, pad, start: custom.start, step: custom.step });
    },
    [renumberMutation],
  );

  /**
   * Wrap deleteMutation with a 5-second deferred delete.
   * Optimistically removes the position from the UI and shows an undo toast.
   * If the user clicks "Undo" within 5 seconds the position is restored;
   * otherwise the real DELETE API call fires.
   */
  const trackedDelete = useCallback(
    (posId: string) => {
      // The Delete key reaches here as well; a locked bill keeps its lines.
      if (boq?.is_locked) return;
      const posToDelete = boq?.positions.find((p) => p.id === posId);
      if (!posToDelete) {
        deleteMutation.mutate(posId);
        return;
      }

      // If there's already a pending delete, flush it immediately
      if (pendingDeleteRef.current) {
        const prev = pendingDeleteRef.current;
        clearTimeout(prev.timeoutId);
        removeToast(prev.toastId);
        deleteMutation.mutate(prev.positionSnapshot.id);
        pendingDeleteRef.current = null;
      }

      const snapshot = { ...posToDelete };

      // Record undo entry
      undoStackRef.current.push({
        type: 'delete',
        positionId: posId,
        oldData: null,
        newData: null,
        positionSnapshot: snapshot,
      });
      if (undoStackRef.current.length > UNDO_STACK_LIMIT) {
        undoStackRef.current.shift();
      }
      redoStackRef.current = [];
      setUndoRedoVersion((v) => v + 1);

      // Optimistically remove the position from the query cache, and keep it
      // out of every refetch until the delete lands or is undone.
      deletedIdsRef.current.add(posId);
      queryClient.setQueryData(['boq', boqId], (old: unknown) => {
        if (!old || typeof old !== 'object') return old;
        const data = old as { positions: Position[]; [key: string]: unknown };
        return {
          ...data,
          positions: data.positions.filter((p: Position) => p.id !== posId),
        };
      });

      // Show undo toast with action button
      const toastId = addToast(
        {
          type: 'info',
          title: t('boq.position_deleted', { defaultValue: 'Position deleted' }),
          action: {
            label: t('common.undo', { defaultValue: 'Undo' }),
            onClick: () => {
              const pending = pendingDeleteRef.current;
              if (pending && pending.toastId === toastId) {
                clearTimeout(pending.timeoutId);
                pendingDeleteRef.current = null;
                deletedIdsRef.current.delete(posId);

                // Restore the position in the query cache
                queryClient.setQueryData(['boq', boqId], (old: unknown) => {
                  if (!old || typeof old !== 'object') return old;
                  const data = old as { positions: Position[]; [key: string]: unknown };
                  if (data.positions.some((p) => p.id === posId)) return data;
                  return {
                    ...data,
                    positions: [...data.positions, snapshot],
                  };
                });

                // Remove the undo entry from the undo stack
                const idx = undoStackRef.current.findIndex(
                  (e) => e.type === 'delete' && e.positionId === posId,
                );
                if (idx !== -1) undoStackRef.current.splice(idx, 1);
                setUndoRedoVersion((v) => v + 1);

                addToast({ type: 'info', title: t('boq.position_restored', { defaultValue: 'Position restored' }) });
              }
            },
          },
        },
        { duration: 5000 },
      );

      // Schedule the real API delete after 5 seconds
      const timeoutId = setTimeout(() => {
        if (pendingDeleteRef.current?.toastId === toastId) {
          pendingDeleteRef.current = null;
          deleteMutation.mutate(posId);
        }
      }, 5000);

      pendingDeleteRef.current = { timeoutId, positionSnapshot: snapshot, toastId };
    },
    [deleteMutation, boq?.positions, boq?.is_locked, queryClient, boqId, addToast, removeToast, t],
  );

  // Bind ref so the keyboard handler can call trackedDelete without a
  // stale-closure dance.
  trackedDeleteRef.current = trackedDelete;

  /** Flush any pending deferred delete when the component unmounts. */
  useEffect(() => {
    return () => {
      const pending = pendingDeleteRef.current;
      if (pending) {
        clearTimeout(pending.timeoutId);
        // Fire the API call so the delete isn't silently lost.
        // Log failures — component is unmounting so toasts may not render.
        boqApi.deletePosition(pending.positionSnapshot.id).catch((err) => {
          if (import.meta.env.DEV) console.error('Failed to flush pending delete on unmount:', err);
        });
        pendingDeleteRef.current = null;
      }
    };
  }, []);

  /* ── Collapsed sections state ──────────────────────────────────────── */

  const [collapsedSections, setCollapsedSections] = useState<Set<string>>(new Set());

  const toggleSection = useCallback((sectionId: string) => {
    setCollapsedSections((prev) => {
      const next = new Set(prev);
      if (next.has(sectionId)) {
        next.delete(sectionId);
      } else {
        next.add(sectionId);
      }
      return next;
    });
  }, []);

  // Expand / collapse every section at once (Row 2 toggle). Collapsing adds
  // every section id (including nested sub-sections) to the collapsed set;
  // expanding clears it.
  const allSectionIds = useMemo(
    () => (boq?.positions ?? []).filter((p) => isSection(p)).map((p) => p.id),
    [boq?.positions],
  );
  const allSectionsCollapsed =
    allSectionIds.length > 0 && allSectionIds.every((id) => collapsedSections.has(id));
  const handleToggleAllSections = useCallback(() => {
    setCollapsedSections((prev) => {
      const allIn = allSectionIds.length > 0 && allSectionIds.every((id) => prev.has(id));
      return allIn ? new Set<string>() : new Set(allSectionIds);
    });
  }, [allSectionIds]);

  /* ── Show / hide every position's resources at once ────────────────
   * The grid owns the expansion state (see BOQGridHandle.setAllResourcesExpanded
   * for why it is not lifted); the page only mirrors the counts so the toolbar
   * can label the button and disable it on a BOQ with nothing to open.
   *
   * Showing also expands the sections. Resources live inside positions, and a
   * position inside a collapsed section is not rendered, so "show all
   * resources" with a collapsed section would open rows nobody can see and the
   * button would read as broken. Hiding deliberately does NOT re-collapse the
   * sections: the user asked to put the resources away, not to undo whatever
   * grouping they had set up. */
  const [resourceExpansion, setResourceExpansion] = useState<ResourceExpansionState>({
    expandable: 0,
    expanded: 0,
  });
  const resourcesAllExpanded = allResourcesExpanded(resourceExpansion);

  const handleToggleAllResources = useCallback(() => {
    const next = !allResourcesExpanded(resourceExpansion);
    if (next) setCollapsedSections(new Set<string>());
    boqGridRef.current?.setAllResourcesExpanded(next);
  }, [resourceExpansion]);

  /* ── Search + quick QA filters (grid view only) ────────────────────── */
  const [boqSearch, setBoqSearch] = useState('');
  // The input stays instant; the whole-bill filter (and the grid rowData rebuild behind it)
  // runs on the deferred value, so typing in a 3,000-row bill no longer re-filters per
  // keystroke (hunt 2026-11-23). Same final result.
  const deferredBoqSearch = useDeferredValue(boqSearch);
  const [boqFilter, setBoqFilter] = useState<BoqFilterKind>('all');
  const filterActive = deferredBoqSearch.trim() !== '' || boqFilter !== 'all';

  const totalLeafCount = useMemo(
    () => (boq?.positions ?? []).filter((p) => !isSection(p)).length,
    [boq?.positions],
  );

  // Leaf rows still carrying no rate - the 'Без цена' chip alarms red only
  // while this is non-zero after a corpus match run has ended.
  const unpricedLeafCount = useMemo(
    () =>
      (boq?.positions ?? []).filter(
        (p) => !isSection(p) && (!p.unit_rate || p.unit_rate === 0),
      ).length,
    [boq?.positions],
  );
  // Armed by CorpusMatchBanner when a match run finishes; cleared the
  // moment the operator opens the 'Без цена' filter (they saw the rows).
  const [noPriceAlarm, setNoPriceAlarm] = useState(false);

  // Narrow ONLY the grid view. Totals, exports and the grand total keep using
  // boq.positions, so the headline numbers never move when you filter. We keep
  // matching leaves plus their ancestor sections (so the tree stays coherent),
  // and a section whose name matches the text search is shown with its children.
  const { filteredGridPositions, filterKeepIds } = useMemo(() => {
    const all = boq?.positions ?? [];
    if (!filterActive) return { filteredGridPositions: all, filterKeepIds: new Set<string>() };
    const q = deferredBoqSearch.trim().toLowerCase();
    const byId = new Map(all.map((p) => [p.id, p]));
    const childrenByParent = new Map<string | null, Position[]>();
    for (const p of all) {
      const k = p.parent_id ?? null;
      const arr = childrenByParent.get(k);
      if (arr) arr.push(p);
      else childrenByParent.set(k, [p]);
    }
    const passesFilter = (p: Position): boolean => {
      switch (boqFilter) {
        case 'errors':
          return p.validation_status === 'errors';
        case 'no_price':
          return !isSection(p) && (!p.unit_rate || p.unit_rate === 0);
        case 'zero_qty':
          return !isSection(p) && (!p.quantity || p.quantity === 0);
        case 'review': {
          // Rows a person still has to look at: unpriced, or priced by the
          // machine but not yet ruled on. Every corpus_* basis an automatic
          // run writes (exact/high/review/reference/mismatch) keeps the row
          // in this list - only a human ruling (corpus_confirmed, override)
          // or a price the person typed themselves drops it out.
          const basis = p.price_basis ?? '';
          const awaitingRuling =
            basis.startsWith('corpus_') &&
            basis !== 'corpus_confirmed' &&
            basis !== 'corpus_override';
          return !isSection(p) && (!p.unit_rate || p.unit_rate === 0 || awaitingRuling);
        }
        case 'ai':
          return typeof p.source === 'string' && p.source.toLowerCase().includes('ai');
        case 'priced':
          return !isSection(p) && !!p.unit_rate && p.unit_rate !== 0;
        default:
          return true;
      }
    };
    const matchesSearch = (p: Position): boolean => {
      if (!q) return true;
      return (
        (p.description ?? '').toLowerCase().includes(q) ||
        (p.ordinal ?? '').toLowerCase().includes(q)
      );
    };
    const keep = new Set<string>();
    const addAncestors = (p: Position) => {
      let parentId = p.parent_id;
      const guard = new Set<string>();
      while (parentId && !guard.has(parentId)) {
        guard.add(parentId);
        const parent = byId.get(parentId);
        if (!parent) break;
        keep.add(parent.id);
        parentId = parent.parent_id;
      }
    };
    const addDescendants = (sectionId: string) => {
      const stack = [sectionId];
      while (stack.length) {
        const id = stack.pop() as string;
        for (const child of childrenByParent.get(id) ?? []) {
          if (!keep.has(child.id)) {
            keep.add(child.id);
            stack.push(child.id);
          }
        }
      }
    };
    for (const p of all) {
      const sec = isSection(p);
      const direct = sec
        ? boqFilter === 'all' && q !== '' && matchesSearch(p)
        : passesFilter(p) && matchesSearch(p);
      if (direct) {
        keep.add(p.id);
        addAncestors(p);
        if (sec) addDescendants(p.id);
      }
    }
    return { filteredGridPositions: all.filter((p) => keep.has(p.id)), filterKeepIds: keep };
  }, [boq?.positions, boqFilter, deferredBoqSearch, filterActive]);

  const filteredLeafCount = useMemo(
    () => filteredGridPositions.filter((p) => !isSection(p)).length,
    [filteredGridPositions],
  );

  // While a filter is active, force-open exactly the sections that contain a
  // match (every id in filterKeepIds is a kept ancestor/section) so matching
  // rows are actually rendered - otherwise a collapsed section would hide them
  // while the "X of Y" count still claims they are shown. The user's real
  // collapse state (collapsedSections) is left untouched for when the filter
  // clears.
  const effectiveCollapsedSections = useMemo(
    () =>
      filterActive
        ? new Set([...collapsedSections].filter((id) => !filterKeepIds.has(id)))
        : collapsedSections,
    [filterActive, collapsedSections, filterKeepIds],
  );

  /* ── AI Chat panel ────────────────────────────────────────────────── */

  const [aiChatOpen, setAiChatOpen] = useState(false);
  const [costFinderOpen, setCostFinderOpen] = useState(false);
  const [smartPanelOpen, setSmartPanelOpen] = useState(false);
  /**
   * Per-position AI copilot dock. ``aiCopilotOpen`` controls visibility;
   * ``aiCopilotPositionId`` is the position it acts on. While open the dock
   * follows the active row (see the effect below) so clicking another partida
   * retargets the copilot to it and replays that row's persisted history.
   */
  const [aiCopilotOpen, setAiCopilotOpen] = useState(false);
  const [aiCopilotPositionId, setAiCopilotPositionId] = useState<string | null>(null);
  /**
   * One-shot prompt the copilot sends immediately on open — the "Цена ИИ"
   * per-line chip seeds the find-a-price lookup this way. Cleared by the
   * copilot once fired so a later plain open starts silent.
   */
  const [aiCopilotSeedPrompt, setAiCopilotSeedPrompt] = useState<string | null>(null);
  const [costDbModalOpen, setCostDbModalOpen] = useState(false);
  const [assemblyModalOpen, setAssemblyModalOpen] = useState(false);
  const [excelPasteOpen, setExcelPasteOpen] = useState(false);
  const [customColumnsOpen, setCustomColumnsOpen] = useState(false);
  const [variablesOpen, setVariablesOpen] = useState(false);
  // Issue #292 - one-shot seed for the variables dialog when a position
  // quantity is captured from the grid context menu. A fresh object per
  // capture doubles as the dialog's apply-once token.
  const [variableSeed, setVariableSeed] = useState<{ value: number; label?: string } | null>(null);
  const handleSaveQuantityAsVariable = useCallback((quantity: number, label: string) => {
    setVariableSeed({ value: quantity, label });
    setVariablesOpen(true);
  }, []);
  const [isExcelPasteImporting, setIsExcelPasteImporting] = useState(false);
  const [showShortcuts, setShowShortcuts] = useState(false);
  /** When set, the cost DB modal adds a resource to this position instead of creating a new position. */
  const [costDbForPositionId, setCostDbForPositionId] = useState<string | null>(null);
  // Which surface opened the cost-DB picker: the position context menu
  // prices the position (the pick REPLACES the whole price basis — the
  // user asked for a new price, not a new component), while the resource
  // "+" row adds a component (append, with the lone-carrier collapse).
  const [costDbMergeMode, setCostDbMergeMode] = useState<'replace' | 'append'>('replace');

  /** Catalog picker modal state. */
  const [catalogPickerOpen, setCatalogPickerOpen] = useState(false);
  const [catalogForPositionId, setCatalogForPositionId] = useState<string | null>(null);

  // Listen for "From Database" button clicks from child SectionBlock components
  useEffect(() => {
    const handler = () => setCostDbModalOpen(true);
    document.addEventListener('openCostDbModal', handler);
    return () => document.removeEventListener('openCostDbModal', handler);
  }, []);

  // Idle-time prefetch for the cost-DB modal aggregates. The modal calls
  // /v1/costs/regions/ and /v1/costs/category-tree/ on open; both are
  // GROUP BY scans that can take 18 s (regions) and 80+ s (tree) on cold
  // SQLite when the active catalog holds 100 k+ items. Pre-warming them
  // while the BOQ editor is idle keeps the user's first "Add from
  // Database" click instant. requestIdleCallback bails out gracefully on
  // browsers that don't expose it (Safari < 16) by falling back to a
  // 1.5 s setTimeout, late enough to not fight first paint.
  useEffect(() => {
    let cancelled = false;
    const run = async () => {
      if (cancelled) return;
      try {
        await queryClient.prefetchQuery({
          queryKey: ['cost-regions-modal'],
          queryFn: () => apiGet<string[]>('/v1/costs/regions/'),
          staleTime: 5 * 60 * 1000,
        });
        if (cancelled) return;
        const regions = queryClient.getQueryData<string[]>(['cost-regions-modal']) ?? [];
        const firstRegion = regions[0];
        if (firstRegion) {
          const { fetchCategoryTree, fetchCostSearch } = await import('./api');
          // Run the tree + first-page-search prefetches in parallel so we
          // amortize round-trip latency. The modal opens both queries
          // simultaneously when it mounts, and warming both here means
          // the user's first click on "From Database" lands on a hot
          // cache for the THREE heaviest calls (regions / tree / search).
          await Promise.all([
            queryClient.prefetchQuery({
              queryKey: ['cost-tree', firstRegion, 2],
              queryFn: () => fetchCategoryTree(firstRegion, 2),
              staleTime: 5 * 60 * 1000,
            }),
            queryClient.prefetchInfiniteQuery({
              queryKey: ['cost-search', firstRegion, '', ''],
              initialPageParam: null as string | null,
              queryFn: () =>
                fetchCostSearch({
                  region: firstRegion,
                  q: undefined,
                  classification_path: undefined,
                  cursor: null,
                  limit: 15,
                }),
              staleTime: 5 * 60 * 1000,
            }),
          ]);
        }
      } catch {
        /* prefetch is best-effort — never block the editor on a 5xx */
      }
    };
    const w = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      cancelIdleCallback?: (handle: number) => void;
    };
    let idleId: number | undefined;
    let timeoutId: ReturnType<typeof setTimeout> | undefined;
    if (typeof w.requestIdleCallback === 'function') {
      idleId = w.requestIdleCallback(() => void run(), { timeout: 4000 });
    } else {
      timeoutId = setTimeout(() => void run(), 1500);
    }
    return () => {
      cancelled = true;
      if (idleId !== undefined && typeof w.cancelIdleCallback === 'function') {
        w.cancelIdleCallback(idleId);
      }
      if (timeoutId !== undefined) clearTimeout(timeoutId);
    };
  }, [queryClient]);

  // Scroll to and highlight a position when ?highlight=pos_id is in URL
  // Works with both AG Grid rows (div[row-id]) and legacy table rows (tr[data-position-id])
  useEffect(() => {
    const targetId = highlightPositionId ?? urlHighlightId;
    if (!targetId || !boq) return;
    // Expand any collapsed ancestor sections so the target row exists in the grid
    const byId = new Map(boq.positions.map((p) => [p.id, p]));
    const ancestors = new Set<string>();
    let cur = byId.get(targetId);
    while (cur?.parent_id) {
      ancestors.add(cur.parent_id);
      cur = byId.get(cur.parent_id);
    }
    if (ancestors.size > 0) {
      setCollapsedSections((prev) => {
        const next = new Set(prev);
        for (const a of ancestors) next.delete(a);
        return next;
      });
    }
    setActivePositionId(targetId);
    setSelectedPositionIds([targetId]);
    const timer = setTimeout(() => {
      if (highlightPositionId) {
        setSearchParams((prev) => {
          prev.delete('highlight');
          return prev;
        }, { replace: true });
      }
    }, 1500);
    const clearTimer = setTimeout(() => {
      setUrlHighlightId((prev) => (prev === targetId ? null : prev));
    }, 4500);
    return () => {
      clearTimeout(timer);
      clearTimeout(clearTimer);
    };
  }, [highlightPositionId, urlHighlightId, boq, setSearchParams]);

  const aiChatContext = useMemo(
    () => ({
      project_name: boq?.name ?? 'Unnamed project',
      // Empty currency / standard means "tell the AI the project doesn't
      // carry one yet, so it can decline to make currency-specific
      // recommendations" — preferable to lying with EUR/din276 on a
      // project that's actually USD/MasterFormat.
      currency: project?.currency ?? '',
      standard: (project as unknown as Record<string, unknown>)?.classification_standard as string ?? '',
      existing_positions_count: boq?.positions.length ?? 0,
    }),
    [boq?.name, boq?.positions.length, project?.currency, project],
  );

  const handleAIAddPositions = useCallback(
    (items: CreatePositionData[]) => {
      for (const item of items) {
        addMutation.mutate(item);
      }
    },
    [addMutation],
  );

  /** Wrap updateMutation to record an undo entry before applying. */
  const trackedUpdate = useCallback(
    (posId: string, newData: UpdatePositionData, oldData: UpdatePositionData) => {
      undoStackRef.current.push({
        type: 'update',
        positionId: posId,
        oldData,
        newData,
      });
      if (undoStackRef.current.length > UNDO_STACK_LIMIT) {
        undoStackRef.current.shift();
      }
      // Clear redo stack on new action
      redoStackRef.current = [];
      setUndoRedoVersion((v) => v + 1);
      updatePositionMutate({ id: posId, data: newData });
    },
    [updatePositionMutate],
  );

  /* ── Per-position AI copilot ──────────────────────────────────────── */

  /** Open the copilot dock targeting a specific position. */
  const handleOpenAICopilot = useCallback((posId: string) => {
    setAiCopilotPositionId(posId);
    setAiCopilotOpen(true);
  }, []);

  /** "Цена ИИ" per-line chip: opens the copilot on the line AND fires the
   *  find-a-price quick prompt straight away — the click triggers the
   *  lookup, not just the panel. */
  const handleAiPriceLookup = useCallback((posId: string) => {
    setAiCopilotPositionId(posId);
    setAiCopilotSeedPrompt(
      t('boq.copilot.qp_price_prompt', {
        defaultValue: 'Find and apply a unit rate from the catalogue.',
      }),
    );
    setAiCopilotOpen(true);
  }, [t]);

  // The inline copilot stays anchored to the position it was opened on (it
  // renders as a full-width row directly under that position). It re-targets
  // only on an explicit reopen (context menu / Alt+I), never on passive row
  // selection, so the panel does not jump around as the user clicks the grid.

  // Alt+I toggle: close if open, else open on the active/selected partida.
  // Wired through a ref so the curated keydown effect can call it without
  // listing every dependency (same pattern as addPositionRef et al.).
  toggleAICopilotRef.current = () => {
    if (aiCopilotOpen) {
      setAiCopilotOpen(false);
      return;
    }
    const target =
      activePositionId ??
      (selectedPositionIds.length === 1 ? selectedPositionIds[0]! : null);
    if (!target) {
      addToast({
        type: 'info',
        title: t('boq.copilot.select_a_position', {
          defaultValue: 'Select a position to open the copilot',
        }),
      });
      return;
    }
    handleOpenAICopilot(target);
  };

  /**
   * Mirror a copilot review into the grid cache + undo stack so the accepted
   * changes are Ctrl+Z-undoable and the row repaints immediately.
   *
   * The server already wrote every accepted suggestion (the copilot never
   * writes on its own; the user accepted these in the review list). ``after``
   * is the server's position once ALL of them landed, so it is mirrored as ONE
   * undo entry: the fields that differ from the cached row, old values from
   * that row. Deriving the after-state from the server instead of re-applying
   * each suggestion on the client keeps several suggestions accepted together
   * (two resource additions, a rate and a quantity) from overwriting each
   * other. No PATCH follows - the server write is the write; re-sending it
   * with a stale version token 409s under BUG-CONCURRENCY01.
   */
  const handleCopilotReviewApplied = useCallback(
    (after: Position) => {
      const next = normalizePosition(after);
      const pos = boq?.positions.find((p) => p.id === next.id);
      if (!pos) return;

      const newData: UpdatePositionData = {};
      const oldData: UpdatePositionData = {};
      if (next.description !== pos.description) {
        newData.description = next.description;
        oldData.description = pos.description;
      }
      if (next.unit !== pos.unit) {
        newData.unit = next.unit;
        oldData.unit = pos.unit;
      }
      if (next.quantity !== pos.quantity) {
        newData.quantity = next.quantity;
        oldData.quantity = pos.quantity;
      }
      if (next.unit_rate !== pos.unit_rate) {
        newData.unit_rate = next.unit_rate;
        oldData.unit_rate = pos.unit_rate;
      }
      if (JSON.stringify(next.metadata ?? {}) !== JSON.stringify(pos.metadata ?? {})) {
        newData.metadata = next.metadata ?? {};
        oldData.metadata = pos.metadata ?? {};
      }
      if (Object.keys(newData).length === 0) return;
      // The server already committed every accepted suggestion - and bumped
      // the row version doing it. Re-sending the same values through
      // trackedUpdate PATCHes with our stale cached version and 409s every
      // time, so instead we push the undo entry ourselves and splice the
      // authoritative position straight into the cache.
      undoStackRef.current.push({
        type: 'update',
        positionId: next.id,
        oldData,
        newData,
      });
      if (undoStackRef.current.length > UNDO_STACK_LIMIT) {
        undoStackRef.current.shift();
      }
      redoStackRef.current = [];
      setUndoRedoVersion((v) => v + 1);
      queryClient.setQueryData(['boq', boqId], (old: unknown) => {
        if (!old || typeof old !== 'object') return old;
        const cur = old as { positions: Position[]; [k: string]: unknown };
        return {
          ...cur,
          positions: cur.positions.map((p) => (p.id === next.id ? next : p)),
        };
      });
      invalidateSiblingsDebounced();
      queryClient.invalidateQueries({ queryKey: ['boq-copilot-pending', boqId] });
    },
    [boq?.positions, boqId, queryClient, invalidateSiblingsDebounced],
  );

  /**
   * Render the inline copilot for the BOQ grid's injected full-width row. The
   * grid calls this for the position the copilot is open on; we look the
   * position up fresh from the cache so applies (which mirror into the cache)
   * flow straight back into the panel.
   */
  const renderInlineCopilot = useCallback(
    (posId: string) => {
      if (!boqId) return null;
      const pos = boq?.positions.find((p) => p.id === posId) ?? null;
      return (
        <AIPositionCopilot
          variant="inline"
          boqId={boqId}
          positionId={posId}
          position={pos}
          isOpen
          onClose={() => setAiCopilotOpen(false)}
          onReviewApplied={handleCopilotReviewApplied}
          seedPrompt={aiCopilotSeedPrompt}
          onSeedPromptConsumed={() => setAiCopilotSeedPrompt(null)}
        />
      );
    },
    [boqId, boq?.positions, handleCopilotReviewApplied, aiCopilotSeedPrompt],
  );

  /* ── Batch action handlers ──────────────────────────────────────── */

  const handleBatchDelete = useCallback(
    (ids: string[]) => {
      let deleted = 0;
      for (const id of ids) {
        trackedDelete(id);
        deleted++;
      }
      setSelectedPositionIds([]);
      boqGridRef.current?.clearSelection();
      if (deleted > 0) {
        addToast({
          type: 'success',
          title: t('boq.batch_deleted', {
            defaultValue: '{{count}} positions deleted',
            count: String(deleted),
          } as Record<string, string>),
        });
      }
    },
    [trackedDelete, addToast, t],
  );

  const handleBatchChangeUnit = useCallback(
    (ids: string[], unit: string) => {
      for (const id of ids) {
        const pos = boq?.positions.find((p) => p.id === id);
        if (pos) {
          const oldData: UpdatePositionData = { unit: pos.unit };
          const newData: UpdatePositionData = { unit };
          trackedUpdate(id, newData, oldData);
        }
      }
      setSelectedPositionIds([]);
      boqGridRef.current?.clearSelection();
      addToast({
        type: 'success',
        title: t('boq.batch_unit_changed', {
          defaultValue: 'Unit changed to {{unit}} for {{count}} positions',
          unit,
          count: String(ids.length),
        } as Record<string, string>),
      });
    },
    [boq?.positions, trackedUpdate, addToast, t],
  );

  /**
   * Excel-style fill: write an exact unit_rate / quantity onto every selected
   * leaf position. Goes through trackedUpdate so each row keeps its own undo
   * entry and recompute. Section rows are skipped (they carry no money), and
   * so is the Unit Rate of a position that derives it from its resources.
   */
  const handleBatchSetValue = useCallback(
    (ids: string[], field: 'unit_rate' | 'quantity', value: number) => {
      if (!boq) return;
      let count = 0;
      let derived = 0;
      for (const id of ids) {
        const pos = boq.positions.find((p) => p.id === id);
        if (!pos || isSection(pos)) continue;
        if (isResourceDrivenRate(field, pos)) {
          derived++;
          continue;
        }
        // Issue #287: the batch value is typed in the DISPLAYED measurement
        // system. Convert it to metric-canonical storage against each
        // position's own unit before writing. Identity for the metric system /
        // unmapped units, so metric users get the exact value they typed.
        const unit = (pos.unit as string | undefined) ?? '';
        const metricValue =
          field === 'unit_rate'
            ? displayQuantity.toMetricRate(value, unit)
            : displayQuantity.toMetric(value, unit);
        const oldData: UpdatePositionData =
          field === 'unit_rate' ? { unit_rate: pos.unit_rate } : { quantity: pos.quantity };
        const newData: UpdatePositionData =
          field === 'unit_rate' ? { unit_rate: metricValue } : { quantity: metricValue };
        trackedUpdate(id, newData, oldData);
        count++;
      }
      setSelectedPositionIds([]);
      boqGridRef.current?.clearSelection();
      addToast({
        type: derived > 0 ? 'warning' : 'success',
        title: t('boq.batch_set_value_done', {
          defaultValue: 'Updated {{count}} positions',
          count: String(count),
        } as Record<string, string>),
        message:
          derived > 0
            ? t('boq.derived_rates_skipped', {
                defaultValue: 'Unit rates calculated from resources were left as they are: {{count}}',
                count: derived,
              })
            : undefined,
      });
    },
    [boq, trackedUpdate, addToast, t, displayQuantity],
  );

  /**
   * v3.12.0 Stream A — multiply unit_rate / quantity on every selected row
   * via the bulk-update endpoint (one PATCH covers all ids, one umbrella
   * audit row is written). Cache invalidation refreshes the grid so the
   * recomputed totals land immediately.
   */
  const handleBatchFactor = useCallback(
    async (ids: string[], kind: 'rate' | 'quantity', factor: number) => {
      if (!boqId || ids.length === 0) return;
      try {
        const result = await boqApi.bulkUpdatePositions(boqId, {
          ids,
          ...(kind === 'rate' ? { rate_factor: factor } : { quantity_factor: factor }),
        });
        queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
        queryClient.invalidateQueries({ queryKey: ['boq-activity', boqId] });
        setSelectedPositionIds([]);
        boqGridRef.current?.clearSelection();
        addToast({
          type: result.skipped === 0 ? 'success' : 'warning',
          title: t('boq.batch_factor_done', {
            defaultValue: 'Updated {{count}} positions (factor {{factor}})',
            count: String(result.updated),
            factor: String(factor),
          } as Record<string, string>),
          message:
            result.skipped > 0
              ? t('boq.batch_factor_skipped', {
                  defaultValue: '{{count}} positions could not be updated.',
                  count: String(result.skipped),
                } as Record<string, string>)
              : undefined,
        });
      } catch (e) {
        const msg = e instanceof ApiError ? e.message : String(e);
        addToast({
          type: 'error',
          title: t('boq.batch_factor_failed', {
            defaultValue: 'Bulk update failed',
          }),
          message: msg,
        });
      }
    },
    [boqId, queryClient, addToast, t],
  );

  /**
   * Find-and-replace across the descriptions of every selected row via the
   * bulk-update endpoint. The server rewrites each description and skips rows
   * with no match, so the toast reports updated vs. unchanged counts.
   */
  const handleBatchFindReplace = useCallback(
    async (ids: string[], find: string, replace: string, caseSensitive: boolean) => {
      if (!boqId || ids.length === 0 || !find) return;
      try {
        const result = await boqApi.bulkUpdatePositions(boqId, {
          ids,
          find_replace: { field: 'description', find, replace, case_sensitive: caseSensitive },
        });
        queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
        queryClient.invalidateQueries({ queryKey: ['boq-activity', boqId] });
        setSelectedPositionIds([]);
        boqGridRef.current?.clearSelection();
        // `unchanged` = benign no-match rows; `skipped` = genuine failures
        // (locked / validation). Report each with its own wording.
        const noMatch = result.unchanged ?? 0;
        const failed = result.skipped ?? 0;
        addToast({
          type: failed > 0 ? 'warning' : 'success',
          title: t('boq.batch_find_replace_done', {
            defaultValue: 'Updated {{count}} descriptions',
            count: String(result.updated),
          } as Record<string, string>),
          message:
            failed > 0
              ? t('boq.batch_find_replace_failed_some', {
                  defaultValue: '{{count}} rows could not be updated.',
                  count: String(failed),
                } as Record<string, string>)
              : noMatch > 0
                ? t('boq.batch_find_replace_skipped', {
                    defaultValue: '{{count}} rows had no match.',
                    count: String(noMatch),
                  } as Record<string, string>)
                : undefined,
        });
      } catch (e) {
        const msg = e instanceof ApiError ? e.message : String(e);
        addToast({
          type: 'error',
          title: t('boq.batch_find_replace_failed', { defaultValue: 'Find and replace failed' }),
          message: msg,
        });
      }
    },
    [boqId, queryClient, addToast, t],
  );

  /**
   * v3.12.0 Stream A — set classification on every selected row. Writes
   * `{[standard]: code}` over the existing classification object so
   * pre-set codes in OTHER standards survive (a position can carry
   * DIN 276 + MasterFormat simultaneously).
   */
  const handleBatchSetClassification = useCallback(
    async (ids: string[], standard: string, code: string) => {
      if (!boqId || ids.length === 0) return;
      try {
        const classifications: Record<string, Record<string, string>> = {};
        for (const id of ids) {
          const existing = (boq?.positions.find((p) => p.id === id)?.classification ??
            {}) as Record<string, string>;
          classifications[id] = { ...existing, [standard]: code };
        }
        // Fan out via the per-row PATCH so each row keeps its other-standard
        // codes. The bulk endpoint cannot mass-merge a per-row dict; reusing
        // trackedUpdate also feeds the undo stack.
        for (const id of ids) {
          const oldData: UpdatePositionData = {
            classification: (boq?.positions.find((p) => p.id === id)
              ?.classification ?? {}) as Record<string, string>,
          };
          const newData: UpdatePositionData = {
            classification: classifications[id],
          };
          trackedUpdate(id, newData, oldData);
        }
        setSelectedPositionIds([]);
        boqGridRef.current?.clearSelection();
        addToast({
          type: 'success',
          title: t('boq.batch_class_done', {
            defaultValue: 'Classification {{standard}}:{{code}} set on {{count}} positions',
            standard,
            code,
            count: String(ids.length),
          } as Record<string, string>),
        });
      } catch (e) {
        const msg = e instanceof ApiError ? e.message : String(e);
        addToast({
          type: 'error',
          title: t('boq.batch_class_failed', {
            defaultValue: 'Classification update failed',
          }),
          message: msg,
        });
      }
    },
    [boqId, boq?.positions, trackedUpdate, addToast, t],
  );

  /* ── Bulk AI price search ───────────────────────────────────────────
   * Runs the SAME per-position copilot turn the "Намери цена" quick-prompt
   * sends (POST /positions/{id}/copilot/), sequentially, for every selected
   * leaf row. Each turn grounds against the catalogue and stores its
   * proposals as needs_review on the position's copilot thread - the
   * operator confirms them through the normal copilot review path, which
   * is exactly the weight a confirmed pending-review ruling carries.
   * Nothing is written to any position by this loop. */
  const [aiBulk, setAiBulk] = useState<{ done: number; total: number; proposals: number } | null>(null);
  const aiBulkCancelRef = useRef(false);
  const aiBulkRunningRef = useRef(false);
  /* Proposals the bulk run produced, grouped per position for the aggregate
   * review drawer. Each entry carries the assistant turn's message id so
   * Accept/Reject calls the same copilot/review endpoint - identical weight
   * to confirming inside the position copilot. */
  const [aiReviewEntries, setAiReviewEntries] = useState<BulkAIEntry[] | null>(null);
  /* Server-persisted pending proposals mapped onto the loaded positions -
   * the reopen list for the aggregate review drawer. */
  const pendingAiEntries = useMemo<BulkAIEntry[]>(() => {
    if (!boq || !copilotPending?.length) return [];
    const pmap = new Map(boq.positions.map((p) => [p.id, p]));
    return copilotPending.flatMap((g) => {
      const position = pmap.get(g.position_id);
      return position
        ? [{ position, messageId: g.message_id, actions: g.actions }]
        : [];
    });
  }, [boq, copilotPending]);

  const handleBatchAIFindPrice = useCallback(
    async (ids: string[]) => {
      if (!boq || ids.length === 0 || aiBulkRunningRef.current) return;
      const targets = ids
        .map((id) => boq.positions.find((p) => p.id === id))
        .filter((p): p is Position => !!p && !isSection(p) && !!(p.description || '').trim());
      if (targets.length === 0) {
        addToast({
          type: 'info',
          title: t('boq.batch_ai_nothing', {
            defaultValue: 'No selected position has a description to search on.',
          }),
        });
        return;
      }
      // Fail fast when no provider is configured - every turn would return
      // the friendly "not configured" message and zero proposals.
      try {
        const settings = await apiGet<{ ai_ready?: boolean }>('/v1/ai/settings/');
        if (settings && settings.ai_ready === false) {
          addToast({
            type: 'warning',
            title: t('boq.batch_ai_no_config', {
              defaultValue: 'AI is not configured - add an API key in Settings > AI first.',
            }),
          });
          return;
        }
      } catch {
        /* settings probe is best-effort; the chat degrades gracefully */
      }

      aiBulkRunningRef.current = true;
      aiBulkCancelRef.current = false;
      setSelectedPositionIds([]);
      boqGridRef.current?.clearSelection();
      setAiBulk({ done: 0, total: targets.length, proposals: 0 });

      const prompt = t('boq.copilot.qp_price_prompt', {
        defaultValue: 'Find and apply a unit rate from the catalogue.',
      });
      let proposals = 0;
      let errors = 0;
      let done = 0;
      const reviewEntries: BulkAIEntry[] = [];
      const order = new Map(targets.map((p, i) => [p.id, i]));
      try {
        // Bounded parallelism: the backend releases its DB connection before
        // each provider call and a self-hosted model turn takes minutes, so
        // sequential turns made the whole bill take turns*N. Four in flight
        // cuts the wait ~4x without flooding the provider. Cancellation is
        // still honoured between turns.
        const CONCURRENCY = 4;
        let cursor = 0;
        const worker = async () => {
          while (!aiBulkCancelRef.current) {
            const i = cursor++;
            if (i >= targets.length) return;
            const pos = targets[i];
            if (!pos) continue;
            try {
              const resp = await boqApi.positionCopilotChat(pos.id, prompt);
              const count = resp.actions?.length ?? 0;
              proposals += count;
              if (count > 0 && resp.assistant_message?.id) {
                reviewEntries.push({
                  position: pos,
                  messageId: resp.assistant_message.id,
                  actions: resp.actions,
                });
              }
            } catch {
              errors++;
            }
            done++;
            setAiBulk({ done, total: targets.length, proposals });
          }
        };
        await Promise.all(
          Array.from({ length: Math.min(CONCURRENCY, targets.length) }, () => worker()),
        );
      } finally {
        aiBulkRunningRef.current = false;
      }
      reviewEntries.sort(
        (a, b) => (order.get(a.position.id) ?? 0) - (order.get(b.position.id) ?? 0),
      );
      const cancelled = aiBulkCancelRef.current;
      setAiBulk(null);
      queryClient.invalidateQueries({ queryKey: ['boq-copilot-pending', boqId] });
      // Open every found suggestion at once: the operator reviews here instead
      // of opening each position's copilot one by one. Nothing is applied yet.
      if (reviewEntries.length > 0) setAiReviewEntries(reviewEntries);
      addToast({
        type: errors > 0 ? 'warning' : 'success',
        title: cancelled
          ? t('boq.batch_ai_cancelled', {
              defaultValue: 'AI price search stopped at {{done}} of {{total}} positions',
              done: String(done),
              total: String(targets.length),
            } as Record<string, string>)
          : t('boq.batch_ai_done', { defaultValue: 'AI price search finished' }),
        message:
          t('boq.batch_ai_done_detail', {
            defaultValue: '{{actions}} proposals waiting in the position copilots - review and confirm each there.',
            actions: String(proposals),
          }) + (errors > 0
            ? ' ' + t('boq.batch_ai_errors', {
                defaultValue: '{{count}} positions failed.',
                count: String(errors),
              })
            : ''),
      });
    },
    [boq, addToast, t],
  );

  const handleClearSelection = useCallback(() => {
    setSelectedPositionIds([]);
    setActivePositionId(null);
    boqGridRef.current?.clearSelection();
  }, []);

  /* ── Cross-highlight bridge to BIM viewer ───────────────────────── */
  const setBOQLinkSelection = useBIMLinkSelectionStore((s) => s.setBOQSelection);
  const clearBIMLinkSelection = useBIMLinkSelectionStore((s) => s.clear);
  const bimSelectedElementIds = useBIMLinkSelectionStore((s) => s.selectedBIMElementIds);
  /** Position ID to scroll-to-and-flash when a BIM mesh click arrives. */
  const [bimScrollTargetId, setBimScrollTargetId] = useState<string | undefined>(undefined);

  const handleSelectionChanged = useCallback(
    (ids: string[]) => {
      setSelectedPositionIds(ids);
      // Publish to the cross-highlight store so the BIM viewer lights up
      // linked elements in orange. Only single-row selection drives it —
      // multi-select clears any existing highlight.
      if (ids.length === 1) {
        const pos = boq?.positions.find((p) => p.id === ids[0]);
        const cadIds = pos?.cad_element_ids ?? [];
        setBOQLinkSelection(pos?.id ?? null, cadIds);
      } else {
        setBOQLinkSelection(null, []);
      }
    },
    [boq?.positions, setBOQLinkSelection],
  );

  // Clear the cross-highlight store on unmount or when switching BOQs so
  // the BIM viewer doesn't keep a stale highlight from a different BOQ.
  useEffect(() => {
    return () => clearBIMLinkSelection();
  }, [boqId, clearBIMLinkSelection]);

  // Viewer → editor: when the user clicks a mesh in the BIM viewer, scroll
  // to the first BOQ position whose `cad_element_ids` contains that ID.
  useEffect(() => {
    if (bimSelectedElementIds.length === 0) {
      setBimScrollTargetId(undefined);
      return;
    }
    const positions = boq?.positions ?? [];
    const bimIdSet = new Set(bimSelectedElementIds);
    const match = positions.find((p) =>
      (p.cad_element_ids ?? []).some((cid) => bimIdSet.has(cid)),
    );
    if (match) setBimScrollTargetId(match.id);
  }, [bimSelectedElementIds, boq?.positions]);

  const handleUndo = useCallback(() => {
    const entry = undoStackRef.current.pop();
    if (!entry) return;
    redoStackRef.current.push(entry);
    setUndoRedoVersion((v) => v + 1);

    if (entry.type === 'update' && entry.oldData) {
      updateMutation.mutate({ id: entry.positionId, data: entry.oldData });
    } else if (entry.type === 'add') {
      // Undo add = delete the position that was added
      isUndoRedoInProgressRef.current = true;
      deleteMutation.mutate(entry.positionId);
    } else if (entry.type === 'delete' && entry.positionSnapshot) {
      // Undo delete = re-create the position from snapshot
      isUndoRedoInProgressRef.current = true;
      const snap = entry.positionSnapshot;
      addMutation.mutate({
        boq_id: boqId!,
        ordinal: snap.ordinal,
        description: snap.description,
        unit: snap.unit,
        quantity: parseFloat(String(snap.quantity)) || 0,
        unit_rate: parseFloat(String(snap.unit_rate)) || 0,
        parent_id: snap.parent_id || undefined,
      });
    }
    addToast({ type: 'info', title: t('boq.undone', { defaultValue: 'Undone' }) });
  }, [updateMutation, deleteMutation, addMutation, boqId, addToast, t]);

  const handleRedo = useCallback(() => {
    const entry = redoStackRef.current.pop();
    if (!entry) return;
    undoStackRef.current.push(entry);
    setUndoRedoVersion((v) => v + 1);

    if (entry.type === 'update' && entry.newData) {
      updateMutation.mutate({ id: entry.positionId, data: entry.newData });
    } else if (entry.type === 'add' && entry.positionSnapshot) {
      // Redo add = re-create the position
      isUndoRedoInProgressRef.current = true;
      const snap = entry.positionSnapshot;
      addMutation.mutate({
        boq_id: boqId!,
        ordinal: snap.ordinal,
        description: snap.description,
        unit: snap.unit,
        quantity: parseFloat(String(snap.quantity)) || 0,
        unit_rate: parseFloat(String(snap.unit_rate)) || 0,
        parent_id: snap.parent_id || undefined,
      });
    } else if (entry.type === 'delete') {
      // Redo delete = delete the position again
      isUndoRedoInProgressRef.current = true;
      deleteMutation.mutate(entry.positionId);
    }
    addToast({ type: 'info', title: t('boq.redone', { defaultValue: 'Redone' }) });
  }, [updateMutation, deleteMutation, addMutation, boqId, addToast, t]);

  /** Container ref for keyboard shortcut listener. */
  const editorContainerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      // Which keystroke means what lives in boqShortcuts.ts, including why an
      // AltGr character is never a shortcut and why export / import / lock
      // wait until the cell editor is closed. This only carries it out.
      const action = resolveBoqShortcut(e, {
        // Focus in a cell editor or any other text entry. The event target is
        // asked too: in the capture phase it is the element being typed into.
        isEditing: isTextEntryElement(document.activeElement) || isTextEntryElement(e.target),
        hasSelection: selectedPositionIds.length > 0,
      });
      if (!action) return;

      switch (action) {
        case 'toggle_shortcuts':
          e.preventDefault();
          setShowShortcuts((v) => !v);
          return;
        case 'undo':
          e.preventDefault();
          handleUndo();
          return;
        case 'redo':
          e.preventDefault();
          handleRedo();
          return;
        case 'paste_from_excel':
          e.preventDefault();
          setExcelPasteOpen(true);
          return;
        case 'add_position':
          e.preventDefault();
          addPositionRef.current?.();
          return;
        case 'export_excel':
          e.preventDefault();
          e.stopPropagation();
          handleExportRef.current?.('excel');
          return;
        case 'import':
          e.preventDefault();
          e.stopPropagation();
          setShowImportPreview(true);
          return;
        case 'toggle_lock':
          e.preventDefault();
          e.stopPropagation();
          if (boq?.is_locked) {
            handleUnlock();
          } else {
            handleLock();
          }
          return;
        case 'toggle_ai_chat':
          e.preventDefault();
          e.stopPropagation();
          setAiChatOpen((prev) => {
            if (!prev) { setCostFinderOpen(false); setSmartPanelOpen(false); }
            return !prev;
          });
          return;
        case 'toggle_ai_copilot':
          e.preventDefault();
          e.stopPropagation();
          toggleAICopilotRef.current?.();
          return;
        case 'delete_selected':
          // Same tracked-delete pipeline as the context menu / batch bar, so
          // the undo toast and the 5 s deferred API call still apply.
          e.preventDefault();
          for (const id of selectedPositionIds) {
            trackedDeleteRef.current?.(id);
          }
          return;
        case 'duplicate':
          e.preventDefault();
          if (selectedPositionIds.length === 1) {
            duplicatePositionRef.current?.(selectedPositionIds[0]!);
          }
          return;
      }
    }

    // Use capture phase so AG Grid's cell-editor handlers can't swallow
    // these app-level shortcuts before we see them.
    document.addEventListener('keydown', handleKeyDown, true);
    return () => document.removeEventListener('keydown', handleKeyDown, true);
  }, [handleUndo, handleRedo, selectedPositionIds, handleLock, handleUnlock, boq?.is_locked]);

  /* ── Activity panel ───────────────────────────────────────────────── */

  const [activityOpen, setActivityOpen] = useState(false);

  const { data: activityData } = useQuery({
    queryKey: ['boq-activity', boqId],
    queryFn: () => boqApi.getActivity(boqId!),
    enabled: !!boqId,
    retry: (failCount, error) => {
      if (error instanceof ApiError && error.status === 404) return false;
      return failCount < 3;
    },
    refetchInterval: activityOpen ? 30_000 : false,
  });

  const activities: ActivityEntry[] = activityData?.activities ?? [];

  /* ── Export / Version History state ─────────────────────────────────── */

  const [showVersionHistory, setShowVersionHistory] = useState(false);
  const [exportWarning, setExportWarning] = useState<{ format: string; score: number } | null>(null);
  const [gaebPreviewOpen, setGaebPreviewOpen] = useState(false);

  /* ── Computed data ─────────────────────────────────────────────────── */

  const positions = boq?.positions ?? [];
  const grouped = useMemo(() => {
    if (!boq) return { sections: [], ungrouped: [] };
    return groupPositionsIntoSections(boq.positions);
  }, [boq]);

  /* ── Position drag-and-drop reordering ─────────────────────────── */

  const reorderMutation = useMutation({
    mutationFn: (positionIds: string[]) => boqApi.reorderPositions(boqId!, positionIds),
    onSuccess: () => {
      invalidateAll();
      addToast({
        type: 'success',
        title: t('boq.positions_reordered', { defaultValue: 'Positions reordered' }),
      });
    },
    onError: (e: Error) => {
      addToast({
        type: 'error',
        title: t('boq.reorder_failed', { defaultValue: 'Failed to reorder positions' }),
        message: e.message,
      });
    },
  });

  const handleReorderPositions = useCallback(
    (reorderedIds: string[]) => {
      if (!boq || reorderedIds.length === 0) return;
      reorderMutation.mutate(reorderedIds);
    },
    [boq, reorderMutation],
  );

  /* ── Section reorder (drag section onto another section) ─────── */
  const handleReorderSections = useCallback(
    (fromId: string, toId: string) => {
      if (!boq) return;
      const sectionIds = grouped.sections.map((g) => g.section.id);
      const fromIdx = sectionIds.indexOf(fromId);
      const toIdx = sectionIds.indexOf(toId);
      if (fromIdx === -1 || toIdx === -1) return;
      const reordered = [...sectionIds];
      reordered.splice(fromIdx, 1);
      reordered.splice(toIdx, 0, fromId);
      // Build full position order: sections interleaved with their children
      const fullOrder: string[] = [];
      for (const secId of reordered) {
        fullOrder.push(secId);
        const group = grouped.sections.find((g) => g.section.id === secId);
        if (group) {
          for (const child of group.children) fullOrder.push(child.id);
        }
      }
      // Include ungrouped at the end
      for (const pos of grouped.ungrouped) fullOrder.push(pos.id);
      reorderMutation.mutate(fullOrder);
    },
    [boq, grouped, reorderMutation],
  );

  /* ── Delete section with all its positions ──────────────────── */
  const handleDeleteSection = useCallback(
    async (sectionId: string) => {
      if (!boq) return;
      // Count descendants for the toast by walking the flat parent_id
      // tree — the `grouped` view is flat and never lists nested
      // sub-sections, so it can't be relied on here.
      const childrenByParent = new Map<string, string[]>();
      for (const p of boq.positions) {
        if (!p.parent_id) continue;
        const arr = childrenByParent.get(p.parent_id);
        if (arr) arr.push(p.id);
        else childrenByParent.set(p.parent_id, [p.id]);
      }
      let descendantCount = 0;
      const stack = [...(childrenByParent.get(sectionId) ?? [])];
      while (stack.length > 0) {
        const id = stack.pop()!;
        descendantCount += 1;
        const kids = childrenByParent.get(id);
        if (kids) stack.push(...kids);
      }
      const ok = await confirm({
        title: t('boq.delete_section_title', {
          defaultValue: 'Delete section?',
        }),
        message: t('boq.confirm_delete_section', {
          defaultValue:
            'Delete this section and all {{count}} positions inside it?',
          count: descendantCount,
        }),
        confirmLabel: t('common.delete', { defaultValue: 'Delete' }),
        variant: 'danger',
      });
      if (!ok) return;
      // One recursive cascade delete — the backend removes the whole
      // subtree (nested sub-sections + their positions) leaves-first.
      // The previous per-child loop relied on the flat `grouped` view,
      // which never lists nested sub-sections, so deleting a sub-section
      // that contained another sub-section 409'd and was silently
      // swallowed ("sub-section delete doesn't work").
      try {
        await boqApi.deletePosition(sectionId, { cascade: true });
      } catch (err) {
        addToast({
          type: 'error',
          title: t('boq.section_delete_failed', {
            defaultValue: 'Failed to delete section',
          }),
          message: err instanceof Error ? err.message : undefined,
        });
        return;
      }
      invalidateAll();
      addToast({
        type: 'success',
        title: t('boq.section_deleted', {
          defaultValue: 'Section deleted with {{count}} positions',
          count: descendantCount,
        }),
      });
    },
    [boq, confirm, invalidateAll, addToast, t],
  );

  /* Build flat position list for keyboard navigation — reserved for future use
  const flatPositionIds = useMemo(() => {
    const ids: string[] = [];
    for (const pos of grouped.ungrouped) ids.push(pos.id);
    for (const group of grouped.sections) {
      if (!collapsedSections.has(group.section.id)) {
        for (const child of group.children) ids.push(child.id);
      }
    }
    return ids;
  }, [grouped, collapsedSections]); */

  const directCost = useMemo(() => {
    if (!boq) return 0;
    // Issue #111 (skolodi follow-up): each line is rebased into the project
    // base currency before it is summed, and section headers are left out
    // (a change-order section stores its lines' sum on the header).
    return billDirectCost(boq.positions, currencyCode, fxRates);
  }, [boq, currencyCode, fxRates]);

  const markupTotals = useMemo(() => {
    let running = directCost;
    return markups
      .filter((m) => m.is_active !== false && m.category !== 'tax')
      .map((m) => {
        let amount = 0;
        if (m.markup_type === 'fixed') {
          // fixed_amount arrives as a Decimal-as-string ("500.00"); coerce
          // before arithmetic so ``running += amount`` adds rather than
          // string-concatenating (which poisoned the footer + Excel/PDF totals).
          amount = toNum(m.fixed_amount);
        } else if (m.apply_to === 'cumulative' || m.apply_to === 'subtotal') {
          // 'subtotal' shares the cumulative base on the server (direct cost +
          // preceding markups); keep the footer Net Total / VAT / gross in step
          // with the authoritative grand total for GAEB-imported tax markups.
          amount = running * (m.percentage / 100);
        } else {
          amount = directCost * (m.percentage / 100);
        }
        running += amount;
        return { ...m, amount, runningTotal: running };
      });
  }, [directCost, markups]);

  const netTotal = useMemo(() => {
    if (markupTotals.length === 0) return directCost;
    const last = markupTotals[markupTotals.length - 1];
    return last ? last.runningTotal : directCost;
  }, [directCost, markupTotals]);

  /* Client-side VAT / gross. This chain is NOT authoritative and must not be
   * printed under a "Grand Total" label — ``vatRate`` resolves a single tax
   * markup, so a BOQ with two tax lines (Brazil BDI) or a fixed-amount tax
   * loses the rest. It stays client-side because the grid footer and the
   * client PDF export need net / VAT / gross as three separate rows that
   * react to a cell edit instantly, which a server round-trip cannot do.
   * The authority for the total of everything is the server's
   * ``cost-breakdown.grand_total`` (see the ``costBreakdown`` query above),
   * which is what the toolbar card, the Markup panel and the Cost Breakdown
   * panel print. Audit #156. */
  const vatAmount = netTotal * vatRate;
  const grossTotal = netTotal + vatAmount;

  /* ── Display currency (Issue #88) ─────────────────────────────────────
   *  Lets the user flip the entire BOQ visualisation between the project's
   *  base currency and any FX-rate'd currency without persisting anything
   *  server-side. Empty string ⇒ render in base. Non-empty ⇒ convert all
   *  monetary aggregates (per-position total, section subtotals, footer
   *  rows, grand total) through the FX rate.
   *
   *  Editing-safety: per-position `unit_rate` is intentionally NOT
   *  reformatted because each position can have its own source currency
   *  (v2.6.1) — overriding it would break the per-position-currency model.
   *  `total` cells are already non-editable in the column definition, so
   *  no edit-while-converted hazards in this view-only mode.
   *
   *  Persistence: the choice is remembered per-BOQ in localStorage so the
   *  user doesn't have to re-pick on every page load. Cleared automatically
   *  when the picked currency disappears from the project's FX rate list. */
  const displayCurrencyKey = boqId ? `boq:displayCurrency:${boqId}` : null;
  const [displayCurrency, setDisplayCurrencyState] = useState<string>(() => {
    if (!displayCurrencyKey) return '';
    try {
      return localStorage.getItem(displayCurrencyKey) ?? '';
    } catch {
      return '';
    }
  });
  const setDisplayCurrency = useCallback((next: string) => {
    setDisplayCurrencyState(next);
    if (!displayCurrencyKey) return;
    try {
      if (next) localStorage.setItem(displayCurrencyKey, next);
      else localStorage.removeItem(displayCurrencyKey);
    } catch { /* localStorage unavailable / quota — silently ignore */ }
  }, [displayCurrencyKey]);
  /* ── Resource cost-driver split columns (Material/Labor/Equipment %) ──
   *  A view preference, remembered globally in localStorage so the user
   *  keeps their chosen layout across BOQs. Off by default - the three
   *  percentage columns only appear once the user enables them from the
   *  toolbar's Grid Settings menu. */
  const RESOURCE_SPLIT_KEY = 'oe_boq_resource_split_mode';
  const LEGACY_RESOURCE_SPLIT_KEY = 'oe_boq_show_resource_split';
  const [resourceSplitMode, setResourceSplitMode] = useState<ResourceSplitMode>(() => {
    try {
      const v = localStorage.getItem(RESOURCE_SPLIT_KEY);
      if (v === 'pill' || v === 'columns' || v === 'off') return v;
      // Migrate the old boolean preference: "on" meant the % columns.
      if (localStorage.getItem(LEGACY_RESOURCE_SPLIT_KEY) === '1') return 'columns';
      return 'pill';
    } catch {
      return 'pill';
    }
  });
  const cycleResourceSplit = useCallback(() => {
    setResourceSplitMode((prev) => {
      const next = nextResourceSplitMode(prev);
      try {
        localStorage.setItem(RESOURCE_SPLIT_KEY, next);
        localStorage.removeItem(LEGACY_RESOURCE_SPLIT_KEY);
      } catch { /* localStorage unavailable / quota — silently ignore */ }
      return next;
    });
  }, []);
  // Derived view flags: the grid reads `showResourceSplit` (columns) and the
  // description cell reads `showResourceSplitPill` (inline badge). At most one
  // is true; both false when the user cycled the button to `off`.
  const showResourceSplit = resourceSplitMode === 'columns';
  const showResourceSplitPill = resourceSplitMode === 'pill';

  const displayCurrencyMeta = useMemo(() => {
    if (!displayCurrency) return null;
    const fx = fxRates.find((f) => f.currency === displayCurrency);
    if (!fx || !Number.isFinite(fx.rate) || fx.rate <= 0) return null;
    return fx;
  }, [displayCurrency, fxRates]);
  // If the persisted choice no longer exists in the FX-rate list (rate
  // removed at project level), drop it transparently so the BOQ doesn't
  // get stuck rendering in a phantom currency. Wait until the project
  // query has actually loaded — otherwise the empty fxRates array on
  // initial render would wipe the persisted choice every reload.
  useEffect(() => {
    if (!project) return;
    if (displayCurrency && !displayCurrencyMeta) {
      setDisplayCurrency('');
    }
  }, [project, displayCurrency, displayCurrencyMeta, setDisplayCurrency]);
  /* Grand Total for the toolbar card, taken from the server (audit #156 — see
   * the ``costBreakdown`` query above for why). ``null`` until the server has
   * answered: the card then renders a placeholder rather than quietly falling
   * back to the client ``grossTotal``, because a silent fallback is how the
   * two figures came to disagree in the first place.
   *
   * FX rates store rate-to-base, so converting from base → display is
   * ``base_amount / rate``. Example: base ARS, rate.USD = 1200 ⇒ 12 000 ARS
   * shown as 10 USD. */
  const serverGrandTotal = costBreakdown ? toNum(costBreakdown.grand_total) : null;
  const grandTotalDisplay =
    serverGrandTotal == null
      ? null
      : displayCurrencyMeta
        ? serverGrandTotal / displayCurrencyMeta.rate
        : serverGrandTotal;
  const displaySymbol = displayCurrencyMeta ? displayCurrencyMeta.currency : currencySymbol;

  /* ── Quality score ───────────────────────────────────────────────── */

  const qualityBreakdown = useMemo(
    () => computeQualityScore(boq?.positions ?? [], markups),
    [boq?.positions, markups],
  );

  /* ── Mini summary bar stats ─────────────────────────────────────── */

  const miniSummaryStats = useMemo(() => {
    const allPositions = boq?.positions ?? [];
    const sectionCount = grouped.sections.length;
    // Counts the bill, not the grid: a row nobody has typed into yet is not a
    // position, and this figure has to agree with the one on the bill's card
    // in the listing. The "X of Y" count above deliberately does not use this
    // rule - it describes the rows the grid is rendering, blank ones included.
    const positionCount = allPositions.filter((p) => !isSection(p) && !isEmptyPosition(p)).length;
    const errorCount = allPositions.filter(
      (p) => !isSection(p) && p.validation_status === 'errors',
    ).length;
    const warningCount = allPositions.filter(
      (p) => !isSection(p) && p.validation_status === 'warnings',
    ).length;
    return { sectionCount, positionCount, errorCount, warningCount };
  }, [boq?.positions, grouped.sections.length]);

  /* ── Tips (contextual) ───────────────────────────────────────────── */

  const tips: Tip[] = useMemo(() => {
    const all: Tip[] = [
      {
        id: 'tip_sections',
        text: t('boq.tip_sections', { defaultValue: 'Add sections to organize your estimate (e.g., Foundations, Walls, Roof)' }),
        condition: 'no_sections',
      },
      {
        id: 'tip_keyboard',
        text: t('boq.tip_tab', { defaultValue: 'Use Tab to move between fields, Enter to save changes' }),
        condition: 'always',
      },
      {
        id: 'tip_context_menu',
        text: t('boq.tip_menu', { defaultValue: 'Click the (...) menu on a section to add positions or delete it' }),
        condition: 'always',
      },
      {
        id: 'tip_markups',
        text: t('boq.tip_markups', { defaultValue: 'Add markups for overhead costs and profit using the Markups section below the table' }),
        condition: 'no_markups',
      },
      {
        id: 'tip_descriptions',
        text: t('boq.tip_autocomplete', { defaultValue: 'Fill in descriptions for all positions - start typing to see suggestions from the cost database' }),
        condition: 'has_empty_descriptions',
      },
    ];

    const sectionCount = grouped.sections.length;
    const items = (boq?.positions ?? []).filter((p) => p.unit && p.unit.trim() !== '' && p.unit.trim().toLowerCase() !== 'section');
    const hasEmptyDescs = items.some((p) => !p.description || p.description.trim() === '');

    return all.filter((tip) => {
      if (tip.condition === 'always') return true;
      if (tip.condition === 'no_sections' && sectionCount === 0) return true;
      if (tip.condition === 'no_markups' && markups.length === 0 && items.length > 0) return true;
      if (tip.condition === 'has_empty_descriptions' && hasEmptyDescs) return true;
      return false;
    });
  }, [boq?.positions, markups, grouped.sections.length, t]);

  /* ── Handlers ──────────────────────────────────────────────────────── */

  const sectionMutation = useMutation({
    mutationFn: (data: { ordinal: string; description: string; parent_id?: string | null }) =>
      boqApi.addSection(boqId!, data),
    onSuccess: () => {
      invalidateAll();
      addToast({ type: 'success', title: t('boq.section_added', { defaultValue: 'Section added' }) });
    },
    onError: (err: Error) => {
      addToast({ type: 'error', title: t('boq.section_add_failed', { defaultValue: 'Failed to add section' }), message: err.message });
    },
  });

  /**
   * Issue #136 — create a sub-section nested under ``parentSectionId``.
   * Backend enforces the depth cap; the grid already disables the menu
   * item at the cap, so this is a straightforward nested create. The
   * ordinal is derived from the parent + its existing direct sub-sections
   * (gap-of-10, mirroring handleAddPosition).
   */
  const handleAddSubSection = useCallback(
    (parentSectionId: string) => {
      if (!boqId) return;
      const all = boq?.positions ?? [];
      const parent = all.find((p) => p.id === parentSectionId);
      const parentOrdinal = parent?.ordinal ?? '01';
      const ordinal = computeNextSubOrdinal(all, parentOrdinal);
      sectionMutation.mutate({ ordinal, description: '', parent_id: parentSectionId });
    },
    [boqId, boq?.positions, sectionMutation],
  );

  /** Section name modal */
  const [showSectionModal, setShowSectionModal] = useState(false);
  const [sectionNameInput, setSectionNameInput] = useState('');
  /**
   * Issue #136 — chosen parent for the new section ('' = top level).
   * Pre-fillable so the section row's "Add sub-section" action can open
   * this same modal with the parent already selected.
   */
  const [sectionParentInput, setSectionParentInput] = useState<string>('');

  /**
   * Issue #136 — every existing section offered as a parent, indented by
   * its depth so the hierarchy is obvious, and disabled when a child under
   * it would breach ``maxNestingDepth`` (server-enforced too).
   */
  const sectionParentChoices = useMemo(() => {
    const all = boq?.positions ?? [];
    const map = new Map(all.map((p) => [p.id, p]));
    return all
      .filter((p) => isSection(p))
      .sort((a, b) =>
        (a.ordinal || '').localeCompare(b.ordinal || '', undefined, { numeric: true }),
      )
      .map((p) => {
        const depth0 = getPositionDepth(p, map); // 0-based ancestor count
        const childTier = depth0 + 2; // parent tier (depth0+1) + 1 for the child
        const name = (
          p.description ||
          t('boq.untitled_section', { defaultValue: 'Untitled section' })
        ).slice(0, 48);
        return {
          id: p.id,
          disabled: childTier > maxNestingDepth,
          label: `${'  '.repeat(Math.min(depth0, 7))}${p.ordinal || ''}  ${name}`,
        };
      });
  }, [boq?.positions, maxNestingDepth, t]);

  const handleAddSection = useCallback(
    (parentSectionId?: unknown) => {
      if (!boqId) return;
      // Callers wired as onClick={onAddSection} pass a MouseEvent — only a
      // real string id preselects a parent; anything else = top level.
      const pid = typeof parentSectionId === 'string' ? parentSectionId : '';
      setSectionNameInput('');
      setSectionParentInput(pid);
      setShowSectionModal(true);
    },
    [boqId],
  );

  const handleConfirmAddSection = useCallback(() => {
    if (!boqId) return;
    const pid = sectionParentInput || '';
    if (pid) {
      // Nested section — collision-free ordinal under the parent
      // (shared with handleAddSubSection).
      const all = boq?.positions ?? [];
      const parent = all.find((p) => p.id === pid);
      const parentOrdinal = parent?.ordinal ?? '01';
      const ordinal = computeNextSubOrdinal(all, parentOrdinal);
      sectionMutation.mutate({ ordinal, description: sectionNameInput || '', parent_id: pid });
    } else {
      const ordinal = String(grouped.sections.length + 1).padStart(2, '0');
      sectionMutation.mutate({ ordinal, description: sectionNameInput || '' });
    }
    setShowSectionModal(false);
    setSectionNameInput('');
    setSectionParentInput('');
  }, [
    boqId,
    boq?.positions,
    grouped.sections.length,
    sectionMutation,
    sectionNameInput,
    sectionParentInput,
  ]);

  const handleAddPosition = useCallback(
    (parentId?: string) => {
      // A locked bill takes no new line; the keyboard shortcut reaches here too.
      if (!boqId || boq?.is_locked) return;
      const allPositions = boq?.positions ?? [];

      /* Generate the next ordinal using the standard "gap-of-10" scheme
       * common in German/Austrian AVA software:
       *
       *   01.10, 01.20, 01.30, …            ← child positions
       *   01, 02, 03, …                     ← top-level sections
       *   0010, 0020, …                     ← top-level positions (no section)
       *
       * The +10 gap lets the user later insert 01.15 between 01.10 and 01.20
       * without renumbering everything. We look at the LARGEST existing
       * sibling ordinal (parsed) and add 10 — that way ordinals stay sorted
       * even if previous ones were manually edited. */

      const nextChildOrdinal = (parentOrdinal: string, siblings: Position[]): string => {
        // Pick the largest numeric suffix among siblings (e.g. "01.30" → 30)
        let maxSuffix = 0;
        const prefix = `${parentOrdinal}.`;
        for (const sib of siblings) {
          if (!sib.ordinal?.startsWith(prefix)) continue;
          const suffix = parseInt(sib.ordinal.slice(prefix.length), 10);
          if (!isNaN(suffix) && suffix > maxSuffix) maxSuffix = suffix;
        }
        const nextSuffix = maxSuffix + 10;
        return `${parentOrdinal}.${String(nextSuffix).padStart(2, '0')}`;
      };

      /* Issue #139 — when inserting *between* two siblings, pick an ordinal
       * that sorts strictly between them by halving the gap on the trailing
       * numeric segment (e.g. "01.20" + "01.30" → "01.25"). Returns null
       * when the two share no common prefix or the integer gap is too tight
       * to fit a clean value — the caller then falls back to the gap-of-10
       * append ordinal (placement stays correct via sort_order regardless). */
      const splitOrdinal = (ord: string): [string, string] => {
        const dot = ord.lastIndexOf('.');
        return dot === -1 ? ['', ord] : [ord.slice(0, dot + 1), ord.slice(dot + 1)];
      };
      const interpolateOrdinal = (prev: string, next: string): string | null => {
        const [pPre, pNum] = splitOrdinal(prev);
        const [nPre, nNum] = splitOrdinal(next);
        if (pPre !== nPre) return null;
        const a = parseInt(pNum, 10);
        const b = parseInt(nNum, 10);
        if (isNaN(a) || isNaN(b)) return null;
        const mid = Math.floor((a + b) / 2);
        if (mid <= a || mid >= b) return null;
        const width = Math.max(pNum.length, nNum.length);
        return `${pPre}${String(mid).padStart(width, '0')}`;
      };

      // Issue #134 — when invoked without an explicit parent (the
      // Ctrl+Enter shortcut, or the toolbar "Add Position" button),
      // insert into the SELECTED row's section instead of always the
      // last section. A selected section → add as its child; a selected
      // child → add as a sibling in the same section. Falls through to
      // the last-section default below only when nothing is selected.
      //
      // Issue #139 — a selected *leaf* additionally pins the new partida
      // directly below that row (after_position_id) and gets an ordinal
      // interpolated between it and the next sibling, instead of being
      // appended at the section's end.
      const explicitParentId = parentId;
      let afterPositionId: string | undefined;
      if (!parentId && selectedPosition) {
        if (isSection(selectedPosition)) {
          parentId = selectedPosition.id;
        } else {
          parentId = selectedPosition.parent_id ?? undefined;
          afterPositionId = selectedPosition.id;
        }
      }

      let ordinal: string;

      if (afterPositionId && selectedPosition && !explicitParentId) {
        // Find the sibling rendered immediately after the selected leaf
        // (siblings ordered by sort_order, then ordinal — mirrors the grid).
        const siblings = allPositions
          .filter((p) => (p.parent_id ?? null) === (selectedPosition.parent_id ?? null))
          .sort((a, b) =>
            a.sort_order !== b.sort_order
              ? a.sort_order - b.sort_order
              : (a.ordinal ?? '').localeCompare(b.ordinal ?? '', undefined, { numeric: true }),
          );
        const selIdx = siblings.findIndex((p) => p.id === selectedPosition.id);
        const nextSibling = selIdx >= 0 ? siblings[selIdx + 1] : undefined;
        const interpolated =
          nextSibling && selectedPosition.ordinal && nextSibling.ordinal
            ? interpolateOrdinal(selectedPosition.ordinal, nextSibling.ordinal)
            : null;
        if (interpolated) {
          ordinal = interpolated;
        } else {
          // No clean room (or selected is the last sibling): keep the
          // gap-of-10 append label; sort_order still places it correctly.
          const parentSection = parentId
            ? allPositions.find((p) => p.id === parentId)
            : undefined;
          const parentOrdinal = parentSection?.ordinal ?? '01';
          ordinal = parentId
            ? nextChildOrdinal(
                parentOrdinal,
                allPositions.filter((p) => p.parent_id === parentId),
              )
            : (() => {
                let maxTop = 0;
                for (const p of allPositions) {
                  const num = parseInt(p.ordinal ?? '', 10);
                  if (!isNaN(num) && num > maxTop) maxTop = num;
                }
                return String((Math.floor(maxTop / 10) + 1) * 10).padStart(4, '0');
              })();
        }
      } else if (parentId) {
        const parentSection = allPositions.find((p) => p.id === parentId);
        const parentOrdinal = parentSection?.ordinal ?? '01';
        const siblings = allPositions.filter((p) => p.parent_id === parentId);
        ordinal = nextChildOrdinal(parentOrdinal, siblings);
      } else {
        // Add to last section, or generate top-level ordinal
        const lastSection = grouped.sections[grouped.sections.length - 1];
        if (lastSection) {
          parentId = lastSection.section.id;
          ordinal = nextChildOrdinal(lastSection.section.ordinal, lastSection.children);
        } else {
          // No sections — generate a unique top-level ordinal in 4-digit gap-of-10
          let maxTop = 0;
          for (const p of allPositions) {
            const num = parseInt(p.ordinal ?? '', 10);
            if (!isNaN(num) && num > maxTop) maxTop = num;
          }
          const next = (Math.floor(maxTop / 10) + 1) * 10;
          ordinal = String(next).padStart(4, '0');
        }
      }

      addMutation.mutate({
        boq_id: boqId,
        ordinal,
        description: '',
        unit: measurementSystem === 'imperial' ? 'ft2' : 'm2',
        quantity: 0,
        unit_rate: 0,
        parent_id: parentId,
        // Issue #127 — register a reusable code mirroring the ordinal so this
        // position can later be reused elsewhere via "Reuse existing code…".
        reference_code: ordinal,
        // Issue #139 — pin the new row directly below the selected leaf.
        after_position_id: afterPositionId ?? null,
      });
      addToast({
        type: 'info',
        title: t('boq.empty_position_quality_hint', {
          defaultValue: 'Empty position lowers Quality Score until quantity & rate are filled',
        }),
      });
    },
    [boqId, boq, grouped, selectedPosition, addMutation, addToast, t],
  );

  /**
   * Issue #127 — reuse an existing project code. Prompts for a code, then
   * creates a LINKED INSTANCE via the create endpoint (`link_mode: 'link'`).
   * The backend copies the master definition + child subtree, assigns a
   * fresh unique ordinal, and keeps an independently-editable quantity. The
   * addMutation.onSuccess handler surfaces the reuse toast.
   */
  const handleReuseCode = useCallback(
    (parentId?: string) => {
      if (!boqId) return;
      const allPositions = boq?.positions ?? [];
      const known = Array.from(
        new Set(
          allPositions
            .map((p) => p.reference_code || p.ordinal)
            .filter((c): c is string => !!c),
        ),
      ).sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
      const code = window
        .prompt(
          t('boq.reuse_code_prompt', {
            defaultValue:
              'Enter an existing code to reuse it here (its definition & sub-items are copied; quantity stays independent):',
          }) +
            (known.length > 0
              ? `\n\n${t('boq.reuse_code_existing', {
                  defaultValue: 'Existing codes: {{codes}}',
                  codes: fmtList(known.slice(0, 40)),
                })}`
              : ''),
          '',
        )
        ?.trim();
      if (!code) return;

      // Resolve a placement parent (mirror handleAddPosition's default).
      // Issue #134 — prefer the selected row's section over the last one.
      let targetParent = parentId;
      if (!targetParent && selectedPosition) {
        targetParent = isSection(selectedPosition)
          ? selectedPosition.id
          : (selectedPosition.parent_id ?? undefined);
      }
      if (!targetParent) {
        const lastSection = grouped.sections[grouped.sections.length - 1];
        if (lastSection) targetParent = lastSection.section.id;
      }

      // Provisional ordinal — the backend assigns its own unique ordinal for
      // a reused code; this is just the create payload's required field.
      let maxTop = 0;
      for (const p of allPositions) {
        const num = parseInt(p.ordinal ?? '', 10);
        if (!isNaN(num) && num > maxTop) maxTop = num;
      }
      const provisionalOrdinal = String(
        (Math.floor(maxTop / 10) + 1) * 10,
      ).padStart(4, '0');

      addMutation.mutate({
        boq_id: boqId,
        ordinal: provisionalOrdinal,
        description: '',
        unit: measurementSystem === 'imperial' ? 'ft2' : 'm2',
        quantity: 0,
        unit_rate: 0,
        parent_id: targetParent,
        reference_code: code,
        link_mode: 'link',
      });
    },
    [boqId, boq, grouped, selectedPosition, addMutation, t],
  );

  /* ── Issue #127: linked-positions modal + unlink ──────────────────── */
  const [linksModalFor, setLinksModalFor] = useState<{
    id: string;
    ordinal: string;
  } | null>(null);

  const handleShowLinks = useCallback(
    (positionId: string) => {
      const pos = (boq?.positions ?? []).find((p) => p.id === positionId);
      setLinksModalFor({ id: positionId, ordinal: pos?.ordinal ?? '' });
    },
    [boq],
  );

  // ── Feature 1: model→quantity binding + review ─────────────────────────
  const [modelLinkFor, setModelLinkFor] = useState<{
    id: string;
    ordinal: string;
  } | null>(null);
  const [modelReviewOpen, setModelReviewOpen] = useState(false);

  const handleModelLink = useCallback(
    (positionId: string) => {
      const pos = (boq?.positions ?? []).find((p) => p.id === positionId);
      setModelLinkFor({ id: positionId, ordinal: pos?.ordinal ?? '' });
    },
    [boq],
  );

  // ── Feature 2: estimate baseline / line-level compare ──────────────────
  const [compareOpen, setCompareOpen] = useState(false);

  // What-if scenario + send-to-tender dialogs, and the "jump to markups"
  // signal that re-opens the (collapsible) markup panel below the grid.
  const [scenarioOpen, setScenarioOpen] = useState(false);
  const [tenderOpen, setTenderOpen] = useState(false);
  const [markupOpenSignal, setMarkupOpenSignal] = useState(0);

  // ── Тръжен Пакет (ЕОП / ЗОП) — EOP Tender ID + 5-File Generator Modal ──
  const [eopModal, setEopModal] = useState<{
    open: boolean;
    tenderId: string;
    loadingIntel: boolean;
    generating: boolean;
    laborRate: number;
    drtPct: number;
    drmPct: number;
    dsrPct: number;
    profitPct: number;
    contingencyPct: number;
    budgetCap: number;
    topUpAmount: number;
    // null = automatic: the tender's stated term, else computed from the work (legal review
    // 2026-11-17: no statutory term or weather reserve - never a static default).
    durationDays: number | null;
    badWeatherPct: number | null;
    includeItrStaff: boolean;
    outputDir: string;
    intel: import('./api').EopTenderIntelligenceResponse | null;
    audit: import('./api').TenderPackageAuditResponse | null;
    error: string | null;
  }>({
    open: false,
    tenderId: '',
    loadingIntel: false,
    generating: false,
    laborRate: 7.5,
    drtPct: 100,
    drmPct: 30,
    dsrPct: 8,
    profitPct: 10,
    contingencyPct: 0,
    budgetCap: 0,
    topUpAmount: 0,
    durationDays: null,
    badWeatherPct: null,
    includeItrStaff: true,
    outputDir: '',
    intel: null,
    audit: null,
    error: null,
  });

  const handleFetchEopIntel = useCallback(async () => {
    const tid = eopModal.tenderId.trim();
    if (!tid) return;
    setEopModal((s) => ({ ...s, loadingIntel: true, error: null }));
    try {
      const intel = await boqApi.inspectEopTender(tid);
      setEopModal((s) => ({
        ...s,
        loadingIntel: false,
        intel,
        laborRate: intel.pricing_ceilings.labor_rate_eur ?? s.laborRate,
        drtPct: intel.pricing_ceilings.max_drt_pct ?? s.drtPct,
        drmPct: intel.pricing_ceilings.max_drm_pct ?? s.drmPct,
        dsrPct: intel.pricing_ceilings.max_dsr_pct ?? s.dsrPct,
        profitPct: intel.pricing_ceilings.max_profit_pct ?? s.profitPct,
        contingencyPct: intel.contingency_pct ?? s.contingencyPct,
        budgetCap: intel.budget_cap_no_vat_eur ?? s.budgetCap,
        durationDays: intel.schedule_constraints.recommended_calendar_days ?? s.durationDays,
        badWeatherPct: intel.schedule_constraints.bad_weather_reserve_pct ?? s.badWeatherPct,
      }));
    } catch (err) {
      setEopModal((s) => ({
        ...s,
        loadingIntel: false,
        error: err instanceof Error ? err.message : 'Грешка при извличане на ЕОП документацията',
      }));
    }
  }, [eopModal.tenderId]);

  const handleGenerateTenderPackage = useCallback(async () => {
    if (!boq?.id) return;
    setEopModal((s) => ({ ...s, generating: true, error: null, audit: null }));
    try {
      const audit = await boqApi.generateTenderPackage(boq.id, {
        tender_id: eopModal.tenderId.trim() || null,
        labor_rate: eopModal.laborRate,
        drt_pct: eopModal.drtPct,
        drm_pct: eopModal.drmPct,
        dsr_pct: eopModal.dsrPct,
        profit_pct: eopModal.profitPct,
        contingency_pct: eopModal.contingencyPct,
        budget_cap_no_vat: eopModal.budgetCap > 0 ? eopModal.budgetCap : null,
        top_up_amount: eopModal.topUpAmount,
        duration_days: eopModal.durationDays ?? null,
        bad_weather_pct: eopModal.badWeatherPct ?? null,
        include_itr_staff: eopModal.includeItrStaff,
        output_dir: eopModal.outputDir.trim() || null,
      });
      setEopModal((s) => ({ ...s, generating: false, audit }));
      if (audit.output_dir) {
        void boqApi.downloadTenderPackageZip(boq.id, audit.output_dir).catch(() => undefined);
      }
    } catch (err) {
      setEopModal((s) => ({
        ...s,
        generating: false,
        error: err instanceof Error ? err.message : 'Грешка при генериране на тръжния пакет',
      }));
    }
  }, [boq?.id, eopModal]);

  // Авто-нормирай и приведи КСС — the batch norm-apply dialog. Two gates:
  // opening the modal arms nothing; the checkbox (gate 1) enables the
  // "Потвърди и стартирай" button (gate 2 = the click). Chunked loop with
  // live progress; skipped lines accumulate in processed_ids so they are
  // never reprocessed. Norm library and corpus are never written.
  const [autoNorm, setAutoNorm] = useState<{
    open: boolean;
    running: boolean;
    stopping: boolean;
    awaitingDecision: boolean;
    resolving: boolean;
    resolution: 'kept' | 'discarded' | null;
    decisionJobId: string | null;
    armScale: boolean;
    applied: number;
    scaled: number;
    skipped: number;
    processed: number;
    candidates: number | null;
    remaining: number | null;
    lastOrdinal: string | null;
    checkpoint: NormAutoCheckpoint | null;
    done: boolean;
    error: string | null;
    items: {
      position_id: string;
      ordinal: string;
      description: string;
      jifwr: string;
      norm_name: string;
      score?: number;
      scaled_to_kcc?: boolean;
    }[];
  }>({
    open: false,
    running: false,
    stopping: false,
    awaitingDecision: false,
    resolving: false,
    resolution: null,
    decisionJobId: null,
    armScale: true,
    applied: 0,
    scaled: 0,
    skipped: 0,
    processed: 0,
    candidates: null,
    remaining: null,
    lastOrdinal: null,
    checkpoint: null,
    done: false,
    error: null,
    items: [],
  });

  const existingNormedLines = useMemo(() => {
    const out: {
      position_id: string;
      ordinal: string;
      description: string;
      jifwr: string;
      norm_name: string;
      scaled_to_kcc: boolean;
    }[] = [];
    for (const p of boq?.positions ?? []) {
      if (!(Number(p.unit_rate || 0) > 0)) continue;
      const md = (p.metadata as Record<string, unknown> | undefined) ?? {};
      const na = (md.norm_analysis as Record<string, unknown> | undefined) ?? {};
      const ns = (md.norm_suggestion as Record<string, unknown> | undefined) ?? {};
      const prec = na.precedent as Record<string, unknown> | undefined;
      const code =
        (md.norm_jifwr as string | undefined) ||
        (na.jifwr as string | undefined) ||
        (prec?.jifwr as string | undefined) ||
        (prec ? 'Анализ' : undefined);
      if (!code) continue;
      const nm =
        (prec?.name as string | undefined) ||
        (ns.name as string | undefined) ||
        '';
      out.push({
        position_id: p.id,
        ordinal: String(p.ordinal ?? ''),
        description: String(p.description ?? ''),
        jifwr: code,
        norm_name: nm,
        scaled_to_kcc: Boolean(na.scaled_to_kcc),
      });
    }
    return out;
  }, [boq?.positions]);

  // Batch A W4: the run is a server-side job. The dialog starts it (or re-attaches to the one
  // already running for this bill - e.g. after a refresh), polls it with the abortable,
  // visibility-aware sleep, and can stop it after the current chunk. Each applied line is
  // committed on the server as it lands, so closing the page never loses finished work.
  const autoNormAbort = useRef<AbortController | null>(null);
  const autoNormJobId = useRef<string | null>(null);
  useEffect(() => () => autoNormAbort.current?.abort(), []);

  const followAutoNormJob = useCallback(
    async (boqId: string, jobId: string): Promise<NormAutoJob> => {
      autoNormAbort.current?.abort();
      const ctrl = new AbortController();
      autoNormAbort.current = ctrl;
      autoNormJobId.current = jobId;
      const items: NormAutoApplyItem[] = [];
      for (;;) {
        const job = await boqApi.getAutoNormJob(boqId, jobId, items.length, ctrl.signal);
        items.push(...job.items);
        setAutoNorm((s) => ({
          ...s,
          stopping: Boolean(job.cancel_requested) && job.status === 'running',
          applied: job.applied,
          scaled: job.scaled_to_kcc,
          skipped: job.skipped,
          processed: job.processed,
          candidates: job.candidates,
          remaining: job.remaining,
          lastOrdinal: job.last_ordinal ?? s.lastOrdinal,
          items: [...items],
        }));
        if (job.status !== 'running') return job;
        await pollSleep(800, ctrl.signal);
      }
    },
    [],
  );

  const loadAutoNormCheckpoint = useCallback(async (boqId: string) => {
    try {
      const cp = await boqApi.getAutoNormCheckpoint(boqId, 0.8);
      setAutoNorm((s) => ({ ...s, checkpoint: cp }));
    } catch {
      /* optional checkpoint read - idle state works without it */
    }
  }, []);

  const runAutoNorm = useCallback(async (attachJobId?: string, resume = true) => {
    if (!boq) return;
    setAutoNorm((s) => ({
      ...s,
      open: true,
      running: true,
      stopping: false,
      awaitingDecision: false,
      resolving: false,
      resolution: null,
      decisionJobId: null,
      error: null,
      done: false,
      applied: 0,
      scaled: 0,
      skipped: 0,
      processed: 0,
      candidates: null,
      lastOrdinal: null,
      items: [],
    }));
    try {
      const jobId =
        attachJobId ??
        (
          await boqApi.startAutoNormJob(boq.id, {
            confirm: true,
            scale_confirm: autoNorm.armScale,
            min_score: 0.8,
            limit: 500,
            resume,
          })
        ).job_id;
      const job = await followAutoNormJob(boq.id, jobId);
      autoNormJobId.current = null;
      if (job.status === 'failed') {
        throw new Error(job.error || 'Авто-нормирай failed');
      }
      if (job.status === 'cancelled') {
        if (job.awaiting_decision) {
          setAutoNorm((s) => ({
            ...s,
            running: false,
            stopping: false,
            awaitingDecision: true,
            decisionJobId: job.job_id,
            done: false,
          }));
          return;
        }
        setAutoNorm((s) => ({
          ...s,
          running: false,
          stopping: false,
          awaitingDecision: false,
          resolution: job.resolution ?? 'kept',
          done: true,
        }));
        void loadAutoNormCheckpoint(boq.id);
        queryClient.invalidateQueries({ queryKey: ['boq'] });
        return;
      }
      const applied = job.applied;
      setAutoNorm((s) => ({
        ...s,
        running: false,
        stopping: false,
        awaitingDecision: false,
        resolution: null,
        checkpoint: null,
        done: true,
        remaining: 0,
      }));
      queryClient.invalidateQueries({ queryKey: ['boq'] });
      // Hidden-evidence guard: the batch just stamped resource decompositions,
      // but a sticky split-view preference can hide the pills that display
      // them (and a double-click on the toggle lands on `off` silently). When
      // the pill view isn't active, surface a one-shot notice with a direct
      // "Show" action - it offers the view, never flips the mode on its own.
      if (applied > 0 && resourceSplitMode !== 'pill') {
        addToast({
          type: 'info',
          title: t('boq.resource_split_hidden_title', {
            defaultValue: 'Resource decomposition applied',
          }),
          message: t('boq.resource_split_hidden_msg', {
            defaultValue:
              '{{count}} rows now carry a resource split - the pill view is "{{mode}}", so they render hidden.',
            count: applied,
            mode: resourceSplitMode,
          }),
          action: {
            label: t('boq.resource_split_show_pill', { defaultValue: 'Show pills' }),
            onClick: () => {
              setResourceSplitMode('pill');
              try {
                localStorage.setItem(RESOURCE_SPLIT_KEY, 'pill');
                localStorage.removeItem(LEGACY_RESOURCE_SPLIT_KEY);
              } catch {
                /* localStorage unavailable - view still flips for this session */
              }
            },
          },
        }, { duration: 30000 });
      }
    } catch (e) {
      // The page closed or another follow took over - nothing to report here.
      if (e instanceof DOMException && e.name === 'AbortError') return;
      autoNormJobId.current = null;
      setAutoNorm((s) => ({
        ...s,
        running: false,
        stopping: false,
        error: getErrorMessage(e),
      }));
    }
  }, [boq, autoNorm.armScale, queryClient, resourceSplitMode, addToast, t, followAutoNormJob, loadAutoNormCheckpoint]);

  const stopAutoNorm = useCallback(async () => {
    const jobId = autoNormJobId.current;
    if (!boq || !jobId) return;
    setAutoNorm((s) => ({ ...s, stopping: true, error: null }));
    try {
      await boqApi.cancelAutoNormJob(boq.id, jobId);
    } catch (e) {
      setAutoNorm((s) => ({ ...s, stopping: false, error: getErrorMessage(e) }));
    }
  }, [boq]);

  const resolveAutoNorm = useCallback(
    async (action: 'keep' | 'discard') => {
      const jobId = autoNorm.decisionJobId;
      if (!boq || !jobId) return;
      setAutoNorm((s) => ({ ...s, resolving: true, error: null }));
      try {
        const res = await boqApi.resolveAutoNormJob(boq.id, jobId, action);
        setAutoNorm((s) => ({
          ...s,
          resolving: false,
          awaitingDecision: false,
          decisionJobId: null,
          resolution: res.resolution ?? (action === 'keep' ? 'kept' : 'discarded'),
          applied: res.applied,
          scaled: res.scaled_to_kcc,
          items: action === 'discard' ? [] : s.items,
          done: true,
        }));
        queryClient.invalidateQueries({ queryKey: ['boq'] });
        void loadAutoNormCheckpoint(boq.id);
      } catch (e) {
        setAutoNorm((s) => ({ ...s, resolving: false, error: getErrorMessage(e) }));
      }
    },
    [boq, autoNorm.decisionJobId, queryClient, loadAutoNormCheckpoint],
  );

  // Refresh saved checkpoint whenever the modal opens in idle state.
  useEffect(() => {
    if (autoNorm.open && !autoNorm.running && !autoNorm.awaitingDecision && boq?.id) {
      void loadAutoNormCheckpoint(boq.id);
    }
  }, [autoNorm.open, autoNorm.running, autoNorm.awaitingDecision, boq?.id, loadAutoNormCheckpoint]);

  // Re-attach after a refresh / on return to the bill: a job still running or awaiting
  // Keep-vs-Discard decision reopens the dialog so no stopped run is left ambiguous.
  const boqIdForAutoNorm = boq?.id;
  useEffect(() => {
    if (!boqIdForAutoNorm) return;
    let gone = false;
    // Promise.resolve().then: a failure of any kind (even a synchronous throw) stays a rejected
    // promise - a re-attach check must never be able to break the editor's render.
    Promise.resolve()
      .then(() => boqApi.getActiveAutoNormJob(boqIdForAutoNorm))
      .then((job) => {
        if (gone) return;
        if (job.status === 'running' && autoNormJobId.current === null) {
          void runAutoNorm(job.job_id);
        } else if (job.status === 'cancelled' && job.awaiting_decision) {
          setAutoNorm((s) => ({
            ...s,
            open: true,
            running: false,
            stopping: false,
            awaitingDecision: true,
            decisionJobId: job.job_id,
            applied: job.applied,
            scaled: job.scaled_to_kcc,
            skipped: job.skipped,
            processed: job.processed,
            candidates: job.candidates,
            remaining: job.remaining,
            lastOrdinal: job.last_ordinal ?? null,
            items: job.items,
            done: false,
            error: null,
          }));
        }
      })
      .catch(() => {
        /* 404 = nothing running - the normal case */
      });
    return () => {
      gone = true;
    };
    // runAutoNorm changes identity with its deps; re-attach is decided once per bill.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [boqIdForAutoNorm]);

  // Top-level sections inside the current selection. Empty means the tender
  // dialog packages the whole BOQ (the backend treats [] as every section).
  const selectedSectionIds = useMemo(
    () =>
      (boq?.positions ?? [])
        .filter((p) => selectedPositionIds.includes(p.id) && isSection(p) && !p.parent_id)
        .map((p) => p.id),
    [boq?.positions, selectedPositionIds],
  );

  // The rows the send-to-tender dialog offers as scope: every top-level row,
  // in bill order, so one section can be tendered on its own.
  const tenderScopeRows = useMemo(
    () =>
      (boq?.positions ?? [])
        .filter((p) => !p.parent_id)
        .sort((a, b) =>
          a.sort_order !== b.sort_order
            ? a.sort_order - b.sort_order
            : (a.ordinal ?? '').localeCompare(b.ordinal ?? '', undefined, { numeric: true }),
        )
        .map((p) => ({ id: p.id, ordinal: p.ordinal ?? '', description: p.description ?? '' })),
    [boq?.positions],
  );

  const handleJumpToMarkups = useCallback(() => {
    setMarkupOpenSignal((n) => n + 1);
    // Defer so the panel re-expands before we scroll it into view.
    requestAnimationFrame(() => {
      document
        .getElementById('boq-markups-panel')
        ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  }, []);

  // Outline: jump the grid to a section header and flash it.
  const handleOutlineJump = useCallback((positionId: string) => {
    boqGridRef.current?.scrollToPosition(positionId);
  }, []);

  const handleScenarioCreated = useCallback(
    (newBoqId: string) => {
      setScenarioOpen(false);
      navigate(`/boq/${newBoqId}`);
    },
    [navigate],
  );

  const setActiveProject = useProjectContextStore((s) => s.setActiveProject);
  const handleTenderCreated = useCallback(
    (pkg: TenderPackageRef) => {
      setTenderOpen(false);
      // The package is created under the BOQ's project, which may differ from
      // the globally active project. Point the project context at it so the
      // tendering page's package list (keyed on the active project) includes
      // the new package before we deep-link to it.
      if (boq?.project_id) setActiveProject(boq.project_id, project?.name ?? '');
      navigate(`/tendering?package=${pkg.id}`);
    },
    [navigate, setActiveProject, boq?.project_id, project?.name],
  );

  const unlinkMutation = useMutation({
    mutationFn: (positionId: string) => boqApi.unlinkPosition(positionId),
    onSuccess: (updated) => {
      // Unlink may promote another instance to master and detaches this row
      // value-preserving — repaint the whole BOQ so every member's badge,
      // role and counts are correct.
      invalidateAll();
      setLinksModalFor(null);
      addToast({
        type: 'success',
        title: t('boq.unlink_done_title', {
          defaultValue: 'Position unlinked',
        }),
        message: t('boq.unlink_done_msg', {
          defaultValue:
            'Code {{code}} kept. This position no longer follows the shared code; its values were preserved.',
          code: updated.reference_code ?? updated.ordinal,
        }),
      });
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: t('boq.unlink_failed', {
          defaultValue: 'Failed to unlink position',
        }),
        message: err instanceof Error ? err.message : '',
      });
    },
  });

  const handleUnlinkPosition = useCallback(
    (positionId: string) => {
      unlinkMutation.mutate(positionId);
    },
    [unlinkMutation],
  );

  // Keep ref in sync for keyboard shortcut access
  addPositionRef.current = handleAddPosition;

  /** Actually perform the export (download file). */
  const doExport = useCallback(
    async (format: string) => {
      /* Excel is asked of the server, like CSV, GAEB and BC3, and unlike the
       * PDF below. The workbook a customer receives carries the company
       * letterhead, the header block the importers read back, a Position ID
       * column that survives a round trip, per-row currencies and the frozen
       * FX table, and the server is the only place any of that is written. A
       * browser-built spreadsheet had none of it: its second row was the
       * product name, its money came from the client net / VAT / gross chain
       * below, which is documented there as not authoritative and loses a
       * second tax line, and a letterhead assembled in two places drifts. */

      // Client-side PDF export via jsPDF (skip for very large BOQs to avoid
      // browser memory issues — let the server handle them with a simplified report)
      const LARGE_BOQ_THRESHOLD = 500;
      const nonSectionPositions = positions.filter((p) => !isSection(p));
      if (format === 'pdf' && nonSectionPositions.length > 0 && nonSectionPositions.length <= LARGE_BOQ_THRESHOLD) {
        try {
          const markupTotalsForExport = markupTotals.map((m) => ({
            name: m.name,
            percentage: m.percentage,
            amount: m.amount,
          }));
          // Loaded on demand (hunt 2026-11-23): the jsPDF stack (~180 KB gz) no longer rides
          // along with every BOQ editor open.
          const { generateBOQPdf } = await import('./pdfReport');
          generateBOQPdf({
            boqTitle: boq?.name ?? 'BOQ',
            projectName: project?.name,
            date: new Date().toISOString(),
            currency: currencySymbol,
            // Issue #150 — convert foreign-currency resources to the project
            // base in the PDF totals exactly as the grid does. ``directCost``
            // (passed above) is already resource-aware base-converted.
            baseCurrency: currencyCode,
            fxRates,
            positions,
            markupTotals: markupTotalsForExport,
            directCost,
            netTotal,
            vatRate,
            vatAmount,
            grossTotal,
            locale,
            // Issue #270 - emit quantities + unit labels in the user's system.
            measurementSystem,
          });
          addToast({ type: 'success', title: t('boq.file_downloaded', { defaultValue: 'File downloaded' }) });
          return;
        } catch {
          // Fall through to server-side export
        }
      }

      const token = useAuthStore.getState().accessToken;
      // Map frontend format names to API endpoints and query params
      const exportFormat = format === 'gaeb_x84' ? 'gaeb' : format;
      const exportParams = format === 'gaeb_x84' ? '?phase=84' : '';
      const r = await fetch(`/api/v1/boq/boqs/${boqId}/export/${exportFormat}/${exportParams}`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (r.ok) {
        const blob = await r.blob();
        const extensions: Record<string, string> = {
          excel: 'xlsx', csv: 'csv', pdf: 'pdf', gaeb: 'xml', gaeb_x84: 'xml', bc3: 'bc3',
        };
        triggerDownload(blob, `${boq?.name ?? 'boq'}.${extensions[format] ?? format}`);
        addToast({ type: 'success', title: t('boq.file_downloaded', { defaultValue: 'File downloaded' }) });
      } else {
        let errorMsg = t('boq.export_failed', { defaultValue: 'Export failed' });
        try {
          const errBody = await r.json();
          if (errBody?.detail) {
            errorMsg = errBody.detail;
          }
        } catch {
          // Response was not JSON — use default message
        }
        addToast({ type: 'error', title: errorMsg });
      }
    },
    /* Everything the body reads. The project and the four values derived from
     * it used to be missing, and the project query is gated on the bill having
     * arrived, so it always resolves after this callback was last built: the
     * export printed no project name, no currency and no rates. It was not a
     * race that sometimes went the other way, because nothing else changes
     * when the project lands unless the bill holds foreign-currency rows,
     * whose converted direct cost is what would rebuild this. */
    [
      boqId, boq, positions, markups, project, currencySymbol, currencyCode, fxRates, locale,
      directCost, markupTotals, netTotal, vatRate, vatAmount, grossTotal,
      addToast, t, measurementSystem,
    ],
  );

  /** Pre-export validation check: warn if quality < 60%, GAEB preview before export. */
  const handleExport = useCallback(
    (format: string) => {
      // Show GAEB confirmation dialog before quality check
      if (format === 'gaeb' || format === 'gaeb_x84') {
        setGaebPreviewOpen(true);
        return;
      }
      const score = qualityBreakdown.score;
      if (score < 60) {
        setExportWarning({ format, score });
      } else {
        doExport(format);
      }
    },
    [qualityBreakdown.score, doExport],
  );
  // Keep ref in sync for keyboard shortcut access
  handleExportRef.current = handleExport;

  /** Confirm GAEB export after preview dialog. */
  const confirmGaebExport = useCallback(() => {
    setGaebPreviewOpen(false);
    const score = qualityBreakdown.score;
    if (score < 60) {
      setExportWarning({ format: 'gaeb', score });
    } else {
      doExport('gaeb');
    }
  }, [qualityBreakdown.score, doExport]);

  const [isValidating, setIsValidating] = useState(false);
  const [lastValidationScore, setLastValidationScore] = useState<number | null>(null);

  const handleValidate = useCallback(async () => {
    const token = useAuthStore.getState().accessToken;
    setIsValidating(true);
    useProgressStore.getState().start();
    try {
      const r = await fetch(`/api/v1/boq/boqs/${boqId}/validate/`, {
        method: 'POST',
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (!r.ok) {
        const errBody = await r.json().catch(() => ({}));
        throw new Error(errBody?.detail || `Validation request failed (HTTP ${r.status})`);
      }
      const result = await r.json();
      const scoreNum = typeof result?.score === 'number' ? Math.round(result.score * 100) : null;
      setLastValidationScore(scoreNum);
      const counts = result?.counts ?? {};
      const errorCount: number = counts.errors ?? 0;
      const warningCount: number = counts.warnings ?? 0;
      const passedCount: number = counts.passed ?? 0;

      const toastType = errorCount > 0 ? 'error' : warningCount > 0 ? 'warning' : 'success';

      // Build human-readable summary
      const parts: string[] = [];
      if (scoreNum != null) {
        parts.push(t('boq.validation_score', { defaultValue: 'Quality score: {{score}}%', score: scoreNum }));
      }
      if (errorCount > 0) {
        parts.push(t('boq.validation_errors', { defaultValue: '{{count}} errors found', count: errorCount }));
        // Show first 2 error messages from results array
        const resultItems: Array<{ status: string; message: string }> = result?.results ?? [];
        resultItems.filter(r => r.status === 'error').slice(0, 2).forEach(e => parts.push(`  - ${e.message}`));
      }
      if (warningCount > 0) {
        parts.push(t('boq.validation_warnings', { defaultValue: '{{count}} warnings', count: warningCount }));
      }
      if (errorCount === 0 && warningCount === 0) {
        parts.push(t('boq.validation_all_passed', { defaultValue: 'All {{count}} checks passed', count: passedCount }));
      }

      addToast({
        type: toastType,
        title: toastType === 'success'
          ? t('boq.validation_passed', { defaultValue: 'Validation passed' })
          : toastType === 'warning'
            ? t('boq.validation_warnings_title', { defaultValue: 'Validation warnings' })
            : t('boq.validation_errors_title', { defaultValue: 'Validation errors' }),
        message: parts.join('\n'),
      });
      invalidateAll();
    } catch (err) {
      addToast({
        type: 'error',
        title: t('boq.validation_failed', { defaultValue: 'Validation failed' }),
        message:
          err instanceof Error && err.message
            ? err.message
            : t('boq.validation_failed_hint', { defaultValue: 'Could not connect to validation service.' }),
      });
    } finally {
      setIsValidating(false);
      useProgressStore.getState().done();
    }
  }, [boqId, addToast, t, invalidateAll]);

  const [isRecalculating, setIsRecalculating] = useState(false);
  const [showRecalcConfirm, setShowRecalcConfirm] = useState(false);

  const doRecalculate = useCallback(async () => {
    if (!boqId) return;
    setShowRecalcConfirm(false);
    setIsRecalculating(true);
    useProgressStore.getState().start();
    try {
      // Step 1: Enrich — match positions to cost database items and attach resource breakdowns
      let enrichedCount = 0;
      try {
        const enrichResult = await boqApi.enrichResources(boqId);
        enrichedCount = enrichResult.enriched_count;
        // enrichResult.total_positions available for future progress tracking
      } catch {
        // Enrich endpoint not available — skip
      }

      // Step 2: Recalculate — recompute unit_rate = sum(resource costs) for each position
      const result = await boqApi.recalculateRates(boqId);

      // Build informative summary
      const parts: string[] = [];
      if (enrichedCount > 0) {
        parts.push(t('boq.recalc_enriched', {
          defaultValue: '{{count}} positions matched to cost database',
          count: enrichedCount,
        }));
      }
      if (result.updated > 0) {
        parts.push(t('boq.recalc_updated', {
          defaultValue: '{{count}} unit rates recalculated from resources',
          count: result.updated,
        }));
      }
      if (result.skipped > 0) {
        parts.push(t('boq.recalc_skipped', {
          defaultValue: '{{count}} positions without cost data (manual rates kept)',
          count: result.skipped,
        }));
      }

      const hasChanges = enrichedCount > 0 || result.updated > 0;
      addToast({
        type: hasChanges ? 'success' : 'info',
        title: hasChanges
          ? t('boq.recalculate_complete', { defaultValue: 'Rates updated' })
          : t('boq.recalculate_no_changes', { defaultValue: 'No changes needed' }),
        message: parts.join('. ') || t('boq.recalculate_all_manual', {
          defaultValue: 'All positions use manual rates - add resources from cost database to enable automatic rate calculation.',
        }),
      });
      invalidateAll();
    } catch (err) {
      // Surface the actual error to the console so the user can see why
      // recalculate failed (auth, 404, 500…) instead of a generic toast.
      console.error('[Update Rates] recalculate failed:', err);
      const detail = err instanceof Error ? err.message : String(err);
      addToast({
        type: 'error',
        title: t('boq.recalculate_failed', { defaultValue: 'Recalculation failed' }),
        message: detail || t('boq.recalculate_failed_hint', { defaultValue: 'Check that the backend is running and cost database is loaded.' }),
      });
    } finally {
      setIsRecalculating(false);
      useProgressStore.getState().done();
    }
  }, [boqId, addToast, t, invalidateAll]);

  const handleRecalculate = useCallback(() => {
    setShowRecalcConfirm(true);
  }, []);

  // "s" shortcut → save / recalculate rates (when not typing in an input)
  useEffect(() => {
    const INTERACTIVE = new Set(['INPUT', 'TEXTAREA', 'SELECT']);
    const handler = (e: KeyboardEvent) => {
      const el = document.activeElement;
      if (el && (INTERACTIVE.has(el.tagName) || (el as HTMLElement).isContentEditable)) return;
      if (e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;
      if (e.key === 's') {
        e.preventDefault();
        handleRecalculate();
      }
    };
    document.addEventListener('keydown', handler);
    return () => document.removeEventListener('keydown', handler);
  }, [handleRecalculate]);

  /* ── Excel paste handler ──────────────────────────────────────────── */

  const handleExcelPaste = useCallback(async (rows: PastedRow[]) => {
    if (!boqId || rows.length === 0) return;
    setIsExcelPasteImporting(true);
    try {
      const items = rows.map((r) => ({
        boq_id: boqId,
        ordinal: r.ordinal,
        description: r.description,
        unit: r.unit,
        quantity: r.quantity,
        unit_rate: r.unit_rate,
      }));
      await apiPost(`/v1/boq/boqs/${boqId}/positions/bulk/`, { items });
      addToast({
        type: 'success',
        title: t('boq.paste_import_success', { defaultValue: 'Imported successfully' }),
        message: t('boq.paste_import_count', { defaultValue: '{{count}} positions added to BOQ', count: rows.length }),
      });
      setExcelPasteOpen(false);
      invalidateAll();
    } catch (err) {
      addToast({
        type: 'error',
        title: t('boq.paste_import_failed', { defaultValue: 'Import failed' }),
        message:
          err instanceof Error && err.message
            ? err.message
            : t('boq.paste_import_failed_hint', {
                defaultValue: 'Some rows could not be imported. Check the values and try again.',
              }),
      });
    } finally {
      setIsExcelPasteImporting(false);
    }
  }, [boqId, addToast, t, invalidateAll]);

  /* ── Resource management ────────────────────────────────────────────── */

  /** Derive a position's per-unit rate from its resource list, in the
   *  project BASE currency. Issue #88 / #111 — each resource may carry its
   *  own ``currency`` (per-resource currency picker), so every subtotal is
   *  converted via the project FX table BEFORE summing. Mirrors the grid
   *  render path (``BOQGrid.insertResourceRows`` line ~1288) so the value we
   *  persist matches what the editor displays — never a blended-currency sum.
   *  Resource currency wins; absent ⇒ project base (no conversion). */
  const perUnitRateInBase = useCallback(
    (resources: Array<Record<string, unknown>>): number => {
      let acc = 0;
      for (const r of resources) {
        const sub =
          (r.total as number) ?? (((r.quantity as number) ?? 0) * ((r.unit_rate as number) ?? 0));
        const ccy = ((r.currency as string) || '').trim() || currencyCode;
        acc += convertToBase(sub, ccy, currencyCode, fxRates ?? null);
      }
      return Math.round(acc * 10000) / 10000;
    },
    [currencyCode, fxRates],
  );

  /** A lone resource row at quantity 1 whose subtotal equals the
   *  position's unit_rate is not a cost component — it is the applied
   *  price itself parked in the resources list. New price evidence must
   *  REPLACE that carrier: appending reprices the line at old + new
   *  (the 130 + 65 = 195 accumulation bug). Multi-row lists are genuine
   *  decompositions and keep append semantics; a lone row that does not
   *  sum to the rate is a real first component, not a carrier. */
  const isPriceCarrierList = useCallback(
    (resources: Array<Record<string, unknown>>, unitRate: number | undefined): boolean => {
      if (resources.length !== 1) return false;
      const row = resources[0];
      if (row === undefined) return false;
      return (
        Number(row.quantity ?? 0) === 1 &&
        Math.abs(perUnitRateInBase(resources) - (unitRate ?? 0)) < 0.005
      );
    },
    [perUnitRateInBase],
  );

  /** Remove a resource from a position's metadata.resources array. */
  const handleRemoveResource = useCallback(
    (positionId: string, resourceIndex: number) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const resources = [...((pos.metadata?.resources ?? []) as Array<Record<string, unknown>>)];
      if (resourceIndex < 0 || resourceIndex >= resources.length) return;
      resources.splice(resourceIndex, 1);
      const newMeta = { ...pos.metadata, resources };
      // Recalculate unit_rate from remaining resources, currency-converted
      // into the project base (never blend currencies).
      const computedRate = perUnitRateInBase(resources);
      updatePositionMutate({
        id: positionId,
        data: { unit_rate: computedRate, metadata: newMeta },
      });
    },
    [boq?.positions, updatePositionMutate, perUnitRateInBase],
  );

  /** Apply one or more field updates to a resource in a single mutation.
   *
   *  Two sequential `handleUpdateResource(field, value)` calls would race on
   *  the React Query cache — both would read the same pre-change snapshot and
   *  the second would overwrite the first (observed bug: editing a catalogued
   *  resource's name reverted to the original because the immediate `code: ''`
   *  follow-up wrote the stale `name` back). This function takes a field map
   *  and merges everything into one PATCH. */
  const handleUpdateResourceFields = useCallback(
    (positionId: string, resourceIndex: number, fields: Record<string, number | string>) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const resources = [...((pos.metadata?.resources ?? []) as Array<Record<string, unknown>>)];
      if (resourceIndex < 0 || resourceIndex >= resources.length) return;
      resources[resourceIndex] = { ...resources[resourceIndex], ...fields };
      const rQty = (resources[resourceIndex].quantity as number) ?? 0;
      const rRate = (resources[resourceIndex].unit_rate as number) ?? 0;
      resources[resourceIndex].total = Math.round(rQty * rRate * 100) / 100;
      const newMeta = { ...pos.metadata, resources };
      // Convert each resource subtotal into the project base before summing
      // (a resource may be priced in a foreign currency) — never blend.
      const derivedUnitRate = perUnitRateInBase(resources);
      updatePositionMutate({
        id: positionId,
        data: { unit_rate: derivedUnitRate, metadata: newMeta },
      });
    },
    [boq?.positions, updatePositionMutate, perUnitRateInBase],
  );

  /** Single-field shim — delegates to the batched implementation. */
  const handleUpdateResource = useCallback(
    (positionId: string, resourceIndex: number, field: string, value: number | string) => {
      handleUpdateResourceFields(positionId, resourceIndex, { [field]: value });
    },
    [handleUpdateResourceFields],
  );

  /** Per-resource custom-field write. Stores the value at
   *  ``position.metadata.resources[i].metadata.custom_fields[fieldName]``
   *  with a deep merge so it doesn't clobber the resource's other fields
   *  (qty, rate, type, etc) or its own metadata blob. The position-level
   *  ``unit_rate`` is NOT recomputed — custom fields don't feed into the
   *  derived rate. */
  const handleUpdateResourceCustomField = useCallback(
    (positionId: string, resourceIndex: number, fieldName: string, value: number | string) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const resources = [...((pos.metadata?.resources ?? []) as Array<Record<string, unknown>>)];
      if (resourceIndex < 0 || resourceIndex >= resources.length) return;
      const res = { ...resources[resourceIndex] };
      const resMeta = (res.metadata as Record<string, unknown> | undefined) ?? {};
      const cf = (resMeta.custom_fields as Record<string, unknown> | undefined) ?? {};
      res.metadata = { ...resMeta, custom_fields: { ...cf, [fieldName]: value } };
      resources[resourceIndex] = res;
      const newMeta = { ...pos.metadata, resources };
      updatePositionMutate({ id: positionId, data: { metadata: newMeta } });
    },
    [boq?.positions, updatePositionMutate],
  );

  /** Save a resource from a position to the user's catalog. */
  const handleSaveResourceToCatalog = useCallback(
    async (positionId: string, resourceIndex: number) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const resources = (pos.metadata?.resources ?? []) as Array<Record<string, unknown>>;
      const res = resources[resourceIndex];
      if (!res) return;
      try {
        const code = `MY-${((res.type as string) ?? 'OTH').toUpperCase().slice(0, 3)}-${Date.now().toString(36).toUpperCase()}`;
        await apiPost('/v1/catalog/', {
          resource_code: code,
          name: res.name,
          resource_type: res.type || 'material',
          category: ((res.type as string) ?? 'other').charAt(0).toUpperCase() + ((res.type as string) ?? 'other').slice(1),
          unit: res.unit,
          base_price: res.unit_rate,
          min_price: res.unit_rate,
          max_price: res.unit_rate,
          // The project's own code, not a code reconstructed from its symbol.
          // The reconstruction recognised three symbols and answered EUR for
          // everything else, so a project in CLP, BRL, PLN or INR wrote its
          // catalogue rows in euros. It could also be confidently wrong rather
          // than merely wrong: the Chilean peso's symbol is a dollar sign.
          // When the project never set a currency the field is omitted rather
          // than sent blank, so the catalogue applies its own declared default.
          // Nothing on that path backfills from the region, and an empty string
          // passes validation and lands in the column as a currencyless row.
          currency: currencyCode || undefined,
          source: 'boq_import',
          region: 'CUSTOM',
          specifications: {
            source_position: pos.description,
            source_boq_id: boqId,
            saved_at: new Date().toISOString(),
          },
          metadata: {},
        });
        addToast({
          type: 'success',
          title: t('boq.saved_to_catalog', { defaultValue: 'Saved to catalog' }),
          message: res.name as string,
        });
      } catch {
        addToast({
          type: 'error',
          title: t('boq.save_to_catalog_failed', { defaultValue: 'Save failed' }),
        });
      }
    },
    [boq?.positions, boqId, currencyCode, addToast, t],
  );

  /** Save the variant-header row to the user's catalog under a custom name.
   *
   *  The variant header is a SYNTHETIC grid row — it has no entry in
   *  ``position.metadata.resources`` — so ``handleSaveResourceToCatalog``
   *  can't reach it via index. This handler reads the chosen variant
   *  directly off the position (``metadata.cost_item_variants`` +
   *  ``metadata.variant``) and POSTs the user's edited name as a brand-new
   *  catalog article so the user keeps a private copy ("превратится в
   *  обычный артикул"). */
  const handleSaveVariantHeaderToCatalog = useCallback(
    async (positionId: string, customName: string) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const meta = (pos.metadata ?? {}) as Record<string, unknown>;
      const variants = (meta.cost_item_variants as Array<Record<string, unknown>> | undefined) ?? [];
      const chosenCode = (meta.variant as string | undefined) ?? null;
      const chosen =
        (chosenCode ? variants.find((v) => (v.code as string) === chosenCode) : null) ??
        variants[0];
      if (!chosen) return;
      const trimmed = customName.trim();
      if (!trimmed) return;
      // Currency resolution chain: per-variant override (rare) → position
      // metadata.currency (set when the CWICR row was applied to the
      // position) → the project's own currency code. The catalog should keep
      // the article in its native currency, not the project base — that
      // matches the rest of the variant pipeline.
      //
      // The last link used to rebuild a code out of the display symbol and
      // answer EUR for every symbol it did not recognise, which is most of
      // them. It reads as a fallback and behaves as an assertion. Undefined
      // when the project set no currency either, so the field is left out of
      // the payload and the catalogue applies its own default.
      const posMetaCurrency = (meta.currency as string | undefined) || undefined;
      const catalogCurrency =
        (chosen.currency as string | undefined) || posMetaCurrency || currencyCode || undefined;
      const code = `MY-VAR-${Date.now().toString(36).toUpperCase()}`;
      try {
        await apiPost('/v1/catalog/', {
          resource_code: code,
          name: trimmed,
          resource_type: 'material',
          category: 'Variant',
          unit: pos.unit,
          base_price: chosen.price ?? pos.unit_rate,
          min_price: chosen.price ?? pos.unit_rate,
          max_price: chosen.price ?? pos.unit_rate,
          currency: catalogCurrency,
          source: 'boq_variant_promote',
          region: 'CUSTOM',
          specifications: {
            source_position: pos.description,
            source_boq_id: boqId,
            promoted_from_variant: chosen.code ?? null,
            saved_at: new Date().toISOString(),
          },
          metadata: {},
        });
        addToast({
          type: 'success',
          title: t('boq.saved_to_catalog', { defaultValue: 'Saved to catalog' }),
          message: trimmed,
        });
      } catch {
        addToast({
          type: 'error',
          title: t('boq.save_to_catalog_failed', { defaultValue: 'Save failed' }),
        });
      }
    },
    [boq?.positions, boqId, currencyCode, addToast, t],
  );

  /** Re-pick the variant on an already-added resource entry (v2.6.26+).
   *
   *  Reads ``available_variants`` cached on the resource at apply-time (see
   *  ``handleCostDbAddResource``) and PATCHes the dedicated re-pick endpoint
   *  so the backend's ``_stamp_resource_variant_snapshots`` re-stamps only
   *  the swapped row. Optimistic update + cache invalidation mirror the
   *  pattern used by ``updateMutation`` for plain field edits.
   */
  const handleRepickResourceVariant = useCallback(
    async (positionId: string, resourceIndex: number, variantCode: string) => {
      try {
        const updated = await boqApi.repickResourceVariant(
          positionId,
          resourceIndex,
          variantCode,
        );
        // React Query cache invalidation — the BOQ-with-positions query is
        // the source of truth for the grid, so re-fetching it picks up the
        // server-stamped variant_snapshot + recomputed totals.
        await queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
        addToast({
          type: 'success',
          title: t('boq.variant_resource_repicked', {
            defaultValue: 'Variant updated: {{label}}',
            label: variantCode,
          }),
          message: updated?.description as string | undefined,
        });
      } catch (err) {
        const detail =
          err instanceof ApiError ? err.message : 'Variant re-pick failed';
        addToast({
          type: 'error',
          title: t('boq.variant_resource_repick_failed', {
            defaultValue: 'Variant re-pick failed',
          }),
          message: detail,
        });
      }
    },
    [boqId, queryClient, addToast, t],
  );

  /** Open cost DB modal from the position menu — the pick REPLACES the
   *  position's price basis (operator contract: selecting a database price
   *  for a priced position must change the price, never sum on top of it). */
  const handleOpenCostDbForPosition = useCallback(
    (positionId: string) => {
      setCostDbMergeMode('replace');
      setCostDbForPositionId(positionId);
      setCostDbModalOpen(true);
    },
    [],
  );

  /** Open cost DB modal from the resource "+" surface — the pick ADDS a
   *  component to the position's composition (append semantics). */
  const handleOpenCostDbForResource = useCallback(
    (positionId: string) => {
      setCostDbMergeMode('append');
      setCostDbForPositionId(positionId);
      setCostDbModalOpen(true);
    },
    [],
  );

  /** When a cost item is selected and we're in "add resource" mode, add it as a resource. */
  const handleCostDbAddResource = useCallback(
    (
      item: CostAutocompleteItem,
      picked?:
        | { kind: 'variant'; variant: { label: string; price: number; index: number } }
        | { kind: 'default'; strategy: 'mean' | 'median' },
    ) => {
      if (!costDbForPositionId) return;
      const pos = boq?.positions.find((p) => p.id === costDbForPositionId);
      if (!pos) return;

      // Variant pick: collapse the cost-item's components into ONE priced
      // resource at the chosen variant rate. CWICR variants represent
      // alternate price points for the same rate-code (e.g. C25/C30/C35),
      // not per-component breakdowns, so a single synthesized resource
      // preserves variant semantics without scaling-vs-not-scaling
      // ambiguity. Variant marker travels on the resource entry so the
      // backend `_stamp_resource_variant_snapshots` freezes the rate.
      const components = item.components || [];
      let newResources: Array<Record<string, unknown>>;

      // Cache the full variant catalog on the resource so the BOQ row's
      // re-pick pill can swap variants without re-fetching the cost item.
      // Only meaningful when the item carries 2+ variants (matches the
      // EditableResourceRow visibility rule).
      const itemVariants = item.metadata_?.variants;
      const itemVariantStats = item.metadata_?.variant_stats;
      const variantCache: Record<string, unknown> = {};
      if (itemVariants && itemVariants.length >= 2 && itemVariantStats) {
        variantCache.available_variants = itemVariants;
        variantCache.available_variant_stats = itemVariantStats;
      }

      // Catalog currency stamp — when the cost item carries an explicit
      // currency, propagate it to every synthesized resource entry so the
      // BOQ row's per-resource currency cell + the variant picker both
      // show the catalog's native currency instead of falling back to the
      // BOQ base. ``itemCurrency`` is omitted (not falsified) when the
      // catalog row didn't supply one — that lets the existing baseCurrency
      // fallback still apply for purely manual rows.
      const itemCurrency = item.currency && item.currency.trim() ? item.currency : undefined;
      const currencyStamp = itemCurrency ? { currency: itemCurrency } : {};
      // Corpus linkage stamp — a cost rate edit (PATCH /v1/costs/{id} +
      // propagate-cost-item) can then re-price every resource entry that
      // still inherits this item's rate.
      const itemIdStamp = item.id ? { cost_item_id: item.id } : {};

      if (picked?.kind === 'variant') {
        const v = picked.variant;
        // Resource name resolution priority (matches BOQModals + cellRenderers):
        //   1. ``v.full_label`` — backend-composed ``common_start + variable_part``,
        //      truncated to 400 chars.
        //   2. ``${common_start} ${variant.label}`` when full_label is absent
        //      (pre-v2.6.30 imports) but common_start is captured.
        //   3. ``v.label`` alone — for CWICR rows whose abstract resource has
        //      no separate common_start (the label already carries the full
        //      display text). NEVER fall back to ``item.description`` here:
        //      that just duplicates the rate-code text in front of an
        //      already-full variant label and produced the
        //      "Realizzazione di piattaforme... Bandstahl warmgewalzt..." mess
        //      the user reported (dev DB pos 01.045 / 01.046).
        const fullVariant = itemVariants?.find((x) => x.label === v.label);
        const commonBase = (itemVariantStats?.common_start ?? '').trim();
        const labelTrim = (v.label || '').trim();
        const labelStartsWithBase =
          commonBase.length > 0 &&
          labelTrim.length > 0 &&
          labelTrim.toLowerCase().startsWith(commonBase.toLowerCase());
        const resolvedName =
          (fullVariant?.full_label || '').trim() ||
          (commonBase && labelTrim && !labelStartsWithBase
            ? `${commonBase} ${labelTrim}`.trim()
            : labelTrim) ||
          item.description;
        newResources = [{
          name: resolvedName,
          code: item.code,
          type: 'material',
          unit: item.unit,
          quantity: 1,
          unit_rate: v.price,
          total: v.price,
          variant: { label: v.label, price: v.price, index: v.index },
          ...currencyStamp,
          ...variantCache,
          ...itemIdStamp,
        }];
      } else if (picked?.kind === 'default') {
        newResources = [{
          name: item.description,
          code: item.code,
          type: 'material',
          unit: item.unit,
          quantity: 1,
          unit_rate: item.rate,
          total: item.rate,
          variant_default: picked.strategy,
          ...currencyStamp,
          ...variantCache,
          ...itemIdStamp,
        }];
      } else {
        newResources = components.length > 0
          ? components.map((c) => {
              // Per-component variant catalog (v2.6.30+): when a component
              // carries its OWN ``available_variants`` slot, forward it so
              // the BOQ resource row exposes its dedicated re-pick pill.
              // A position can host MANY independent variant components
              // (e.g. concrete grade + rebar type + formwork type) — each
              // gets its own picker without affecting the others.
              const compVariants = c.available_variants;
              const compStats = c.available_variant_stats;
              const hasCompVariants =
                Array.isArray(compVariants) &&
                compVariants.length >= 2 &&
                compStats != null;
              // Auto-default to the median variant so the user has a
              // working price out of the box. The amber provenance bar +
              // the per-resource pill make it discoverable for refinement.
              const defaultStrategy: 'median' | undefined = hasCompVariants
                ? 'median'
                : undefined;
              return {
                name: c.name,
                code: c.code || '',
                type: c.type || 'other',
                unit: c.unit,
                quantity: c.quantity,
                unit_rate: c.unit_rate,
                total: c.cost || c.quantity * c.unit_rate,
                ...(defaultStrategy ? { variant_default: defaultStrategy } : {}),
                ...(hasCompVariants
                  ? {
                      available_variants: compVariants,
                      available_variant_stats: compStats,
                    }
                  : {}),
                ...currencyStamp,
                ...itemIdStamp,
              };
            })
          : [{
              name: item.description, code: item.code, type: 'material',
              unit: item.unit, quantity: 1, unit_rate: item.rate,
              total: item.rate,
              // No variant marker here, but we still cache the variants if
              // the item has them — that lets the user "promote" a plain
              // single-rate resource into an explicit variant pick later
              // via the row's re-pick pill.
              ...currencyStamp,
              ...variantCache,
              ...itemIdStamp,
            }];
      }

      const existingResources = [...((pos.metadata?.resources ?? []) as Array<Record<string, unknown>>)];
      // Two merge contracts by entry surface (operator-confirmed):
      //   'replace' (position menu) — the pick IS the new price basis;
      //     it replaces ALL existing resources. Summing a whole-work pick
      //     on top of a recipe/carrier double-counts the same scope — the
      //     78.48 + 138.50 = 216.98 bug this fixes.
      //   'append' (resource "+" row) — adds a component; a lone carrier
      //     row IS the previously applied price, so it is replaced rather
      //     than letting the new evidence sum on top of the old rate.
      const merged = mergeCostDbResources(
        costDbMergeMode,
        existingResources,
        newResources,
        isPriceCarrierList(existingResources, pos.unit_rate),
      );
      const newMeta: Record<string, unknown> = { ...pos.metadata, resources: merged };
      // Carry the scope-of-work bullets from the catalog over to the
      // BOQ position so the grid's (i) hint shows what work is included
      // in the freshly applied rate. Only overwrite when the position
      // has no scope yet — preserves a richer manual override.
      const sowFromCatalog = item.metadata_?.scope_of_work;
      if (
        Array.isArray(sowFromCatalog) &&
        sowFromCatalog.length > 0 &&
        !(Array.isArray(pos.metadata?.scope_of_work) && (pos.metadata?.scope_of_work as unknown[]).length > 0)
      ) {
        newMeta.scope_of_work = sowFromCatalog;
      }
      // Recalculate unit_rate
      let computedRate = 0;
      for (const r of merged) {
        computedRate += ((r.quantity as number) ?? 0) * ((r.unit_rate as number) ?? 0);
      }
      computedRate = Math.round(computedRate * 100) / 100;
      updateMutation.mutate({
        id: costDbForPositionId,
        data: { unit_rate: computedRate, metadata: newMeta },
      });
      setCostDbForPositionId(null);
      setCostDbModalOpen(false);
      const successMsg = costDbMergeMode === 'replace'
        ? t('boq.price_applied_from_db', { defaultValue: 'Price applied from database' })
        : picked?.kind === 'variant'
          ? t('boq.variant_resource_added', {
              defaultValue: 'Resource added: {{label}}',
              label: picked.variant.label,
            })
          : t('boq.resources_added', { defaultValue: 'Resources added to position' });
      addToast({ type: 'success', title: successMsg });
    },
    [costDbForPositionId, costDbMergeMode, boq?.positions, updateMutation, addToast, t, isPriceCarrierList],
  );

  /** Open catalog picker modal in "add resource to position" mode. */
  const handleOpenCatalogForPosition = useCallback(
    (positionId: string) => {
      setCatalogForPositionId(positionId);
      setCatalogPickerOpen(true);
    },
    [],
  );

  /** When a catalog resource is selected, add it as a resource to the target position. */
  const handleCatalogSelect = useCallback(
    (catalogRes: CatalogResource) => {
      if (!catalogForPositionId || !boq) return;
      const pos = boq.positions.find((p) => p.id === catalogForPositionId);
      if (!pos) return;

      const newResource = {
        name: catalogRes.name,
        code: catalogRes.resource_code,
        type: catalogRes.resource_type,
        unit: catalogRes.unit,
        quantity: 1,
        unit_rate: catalogRes.base_price || 0,
        total: catalogRes.base_price || 0,
      };

      const prevResources = (pos.metadata?.resources ?? []) as Array<Record<string, unknown>>;
      const existing = isPriceCarrierList(prevResources, pos.unit_rate)
        ? [newResource]
        : [...prevResources, newResource];

      // Recalculate unit_rate from all resources
      let newRate = 0;
      for (const r of existing) {
        newRate += ((r.quantity as number) ?? 0) * ((r.unit_rate as number) ?? 0);
      }
      newRate = Math.round(newRate * 100) / 100;

      // Optimistic cache write: reflect the new resource instantly in the grid.
      // Without this, the user sees no feedback until the server round-trip
      // completes, and onMutate in updateMutation skips non-quantity payloads.
      queryClient.setQueryData(['boq', boqId], (old: unknown) => {
        if (!old || typeof old !== 'object') return old;
        const cur = old as { positions: Position[]; [k: string]: unknown };
        return {
          ...cur,
          positions: cur.positions.map((p) =>
            p.id === catalogForPositionId
              ? {
                  ...p,
                  unit_rate: newRate,
                  total: newRate * (p.quantity ?? 1),
                  metadata: { ...p.metadata, resources: existing },
                }
              : p,
          ),
        };
      });

      updateMutation.mutate({
        id: catalogForPositionId,
        data: {
          unit_rate: newRate,
          metadata: { ...pos.metadata, resources: existing },
        },
      });

      setCatalogPickerOpen(false);
      setCatalogForPositionId(null);
      addToast({
        type: 'success',
        title: t('boq.resource_added_from_catalog', { defaultValue: 'Resource added from catalog' }),
      });
    },
    [catalogForPositionId, boq, boqId, queryClient, updateMutation, addToast, t, isPriceCarrierList],
  );

  /** Add a manual resource (not from database) to a position. */
  const handleAddManualResource = useCallback(
    (
      positionId: string,
      resource: {
        name: string;
        type: string;
        unit: string;
        quantity: number;
        unit_rate: number;
        currency?: string;
        code?: string;
      },
    ) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const newRes = {
        name: resource.name,
        // Issue #133 — persist the reusable code so it stays
        // referenceable for future reuse / collision detection.
        code: (resource.code ?? '').trim(),
        type: resource.type,
        unit: resource.unit,
        quantity: resource.quantity,
        unit_rate: resource.unit_rate,
        ...(resource.currency ? { currency: resource.currency } : {}),
        total: Math.round(resource.quantity * resource.unit_rate * 100) / 100,
      };
      const existing = [...((pos.metadata?.resources ?? []) as Array<Record<string, unknown>>)];
      // Carrier rule identical to the pickers: the lone row being replaced
      // is the old price, not a component to keep.
      const merged = isPriceCarrierList(existing, pos.unit_rate) ? [newRes] : [...existing, newRes];
      // Convert each resource subtotal into the project base before summing
      // (the new resource may carry a foreign currency) — never blend.
      const computedRate = perUnitRateInBase(merged);
      updatePositionMutate({
        id: positionId,
        data: { unit_rate: computedRate, metadata: { ...pos.metadata, resources: merged } },
      });
      addToast({ type: 'success', title: t('boq.resource_added', { defaultValue: 'Resource added' }) });
    },
    [boq?.positions, updatePositionMutate, addToast, t, perUnitRateInBase, isPriceCarrierList],
  );

  /** Issue #133 — project-wide resource-code lookup for the manual
   *  resource form's "this code is already used" prompt. Returns the
   *  existing resource's reusable definition, or null when the code is
   *  free / unresolvable. */
  const handleLookupResourceByCode = useCallback(
    async (code: string) => {
      const projectId = boq?.project_id;
      if (!projectId || !code.trim()) return null;
      try {
        const res = await boqApi.lookupResourceByCode(projectId, code.trim());
        return res.found && res.match ? res.match : null;
      } catch {
        return null;
      }
    },
    [boq?.project_id],
  );

  /** Duplicate a position (copy description, unit, rate, resources). */
  const handleDuplicatePosition = useCallback(
    (positionId: string) => {
      if (!boqId) return;
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      // Use collision-safe ordinal computation instead of simple +1
      const allPositions = boq?.positions ?? [];
      const used = new Set(allPositions.map((p) => p.ordinal));
      const parts = pos.ordinal.split('.');
      const lastNum = parseInt(parts[parts.length - 1] || '0', 10);
      let nextNum = lastNum + 1;
      let candidate: string;
      do {
        const newParts = [...parts];
        newParts[newParts.length - 1] = String(nextNum).padStart(parts[parts.length - 1]!.length, '0');
        candidate = newParts.join('.');
        nextNum++;
      } while (used.has(candidate));
      const newOrdinal = candidate;
      addMutation.mutate({
        boq_id: boqId,
        ordinal: newOrdinal,
        description: pos.description,
        unit: pos.unit,
        quantity: pos.quantity,
        unit_rate: pos.unit_rate,
        parent_id: pos.parent_id ?? undefined,
        ...(pos.metadata ? { metadata: pos.metadata } as Record<string, unknown> : {}),
      } as CreatePositionData);
      addToast({ type: 'success', title: t('boq.position_duplicated', { defaultValue: 'Position duplicated' }) });
    },
    [boqId, boq?.positions, addMutation, addToast, t],
  );
  // Keep ref in sync for keyboard shortcut access
  duplicatePositionRef.current = handleDuplicatePosition;

  /* ── AI features: Suggest Rate, Classify, Anomaly Detection ─────── */

  const [anomalyMap, setAnomalyMap] = useState<
    Map<string, { severity: string; message: string; suggestion: number }>
  >(new Map());

  // Vector DB status — check if AI features can work
  const [showVectorSetup, setShowVectorSetup] = useState(false);
  const [vectorIndexing, setVectorIndexing] = useState(false);

  // Esc closes the AI Features Setup modal — standard modal behaviour (Bug 10).
  useEffect(() => {
    if (!showVectorSetup) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setShowVectorSetup(false);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [showVectorSetup]);

  const { data: vectorStatus } = useQuery({
    queryKey: ['vector-status'],
    queryFn: () => apiGet<{
      connected: boolean;
      engine?: string;
      cost_collection?: { vectors_count: number; points_count: number } | null;
    }>('/v1/costs/vector/status/'),
    staleTime: 60_000,
    retry: false,
  });

  const vectorReady = (vectorStatus?.cost_collection?.vectors_count ?? 0) > 100;

  const ensureVectorDB = useCallback((): boolean => {
    if (vectorReady) return true;
    setShowVectorSetup(true);
    return false;
  }, [vectorReady]);

  const handleIndexNow = useCallback(async () => {
    setVectorIndexing(true);
    // Read the count BEFORE the write. The fallback below can only prove the
    // work landed by watching this number grow, and it must not mistake
    // vectors that were already there for the ones this run created.
    const baseline = await readVectorCount();
    const announceReady = () => {
      queryClient.invalidateQueries({ queryKey: ['vector-status'] });
      addToast({
        type: 'success',
        title: t('boq.vector_indexed', { defaultValue: 'Vector Database Ready' }),
        message: t('boq.vector_indexed_msg', { defaultValue: 'Cost database indexed. AI features are now available.' }),
      });
      setShowVectorSetup(false);
    };
    try {
      // Long budget: the endpoint can spend 30s loading the embedding model before
      // it embeds the first of ~55K items, so 45s is unwinnable at any catalogue
      // size (GitHub #436). No global timeout toast either: the catch below owns
      // the reporting, and on the exact path the fallback exists for the wrapper's
      // "Request timed out" would land a minute before our own "Ready".
      await apiPost('/v1/costs/vector/index/', undefined, {
        longRunning: true,
        suppressTimeoutToast: true,
      });
      announceReady();
    } catch (err: unknown) {
      // The client gave up; the server did not. That handler has no disconnect
      // cancellation, so it keeps embedding and commits. Watch the vector count
      // for about a minute before calling this a failure - and hold it to the
      // same threshold `vectorReady` uses above, so we never announce a ready
      // index that the next AI action would bounce straight back to this modal.
      const landed = mayStillBeRunning(err)
        ? await pollVectorIndexLanded({ baseline, minCount: VECTOR_READY_MIN_COUNT })
        : null;
      if (landed !== null) {
        announceReady();
        return;
      }
      addToast({
        type: 'error',
        title: t('boq.vector_index_error', { defaultValue: 'Indexing Failed' }),
        // Say what actually went wrong - the server's own reason, or that we
        // timed out waiting. The old copy advised importing a database first,
        // which is misleading for a user who already has one loaded.
        message: getErrorMessage(err),
      });
    } finally {
      setVectorIndexing(false);
    }
  }, [queryClient, addToast, t]);

  const handleSuggestRate = useCallback(
    async (positionId: string) => {
      if (!ensureVectorDB()) return;
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      try {
        const result = await boqApi.suggestRate({
          description: pos.description,
          unit: pos.unit,
          classification: (pos.classification ?? {}) as Record<string, string>,
          region: project?.region ?? undefined,
        });
        if (result.suggested_rate > 0) {
          // AI proposes, human confirms — show toast with Apply action button
          const rateStr = fmtWithCurrency(result.suggested_rate, locale, currencyCode);
          const conf = Math.round(result.confidence * 100);
          addToast(
            {
              type: 'info',
              title: t('boq.ai_rate_suggestion', { defaultValue: 'AI Rate Suggestion' }),
              message: `${rateStr} (${conf}%, ${result.matches.length} matches)`,
              action: {
                label: t('boq.apply_rate', { defaultValue: 'Apply' }),
                onClick: () => {
                  updatePositionMutate({
                    id: positionId,
                    data: { unit_rate: result.suggested_rate },
                  });
                  addToast({ type: 'success', title: t('boq.rate_applied', { defaultValue: 'Rate Applied' }), message: rateStr });
                },
              },
            },
            { duration: 10000 },
          );
        } else {
          addToast({
            type: 'warning',
            title: t('boq.ai_no_rate', { defaultValue: 'No Rate Found' }),
            message: t('boq.ai_no_rate_msg', { defaultValue: 'No similar items found in the cost database.' }),
          });
        }
      } catch (err) {
        const detail = err instanceof Error ? err.message : String(err);
        addToast({
          type: 'error',
          title: t('boq.ai_rate_error', { defaultValue: 'Rate suggestion failed' }),
          message: detail.includes('API') ? detail : t('boq.ai_error_generic', { defaultValue: 'Could not connect to AI service. Check that the embedding model is available.' }),
        });
      }
    },
    [boq?.positions, project?.region, currencySymbol, fmt, updatePositionMutate, addToast, t, ensureVectorDB],
  );

  const handleClassify = useCallback(
    async (positionId: string) => {
      if (!ensureVectorDB()) return;
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      try {
        // Empty when project hasn't set a standard — backend's
        // _resolve_classification_order picks region-native default.
        // Hardcoding 'din276' here forced DACH classification on every
        // unset US/UK/LATAM project.
        const projectStandard = (project as unknown as Record<string, unknown>)?.classification_standard as string ?? '';
        const result = await boqApi.classify({
          description: pos.description,
          unit: pos.unit,
          project_standard: projectStandard,
        });
        if (result.suggestions.length > 0) {
          const top = result.suggestions[0]!;
          const classification: Record<string, string> = {};
          for (const s of result.suggestions) {
            classification[s.standard] = s.code;
          }
          addToast({
            type: 'info',
            title: t('boq.ai_classification', { defaultValue: 'AI Classification' }),
            message: `${top.standard.toUpperCase()}: ${top.code} - ${top.label} (${Math.round(top.confidence * 100)}%)`,
          });
          updatePositionMutate({
            id: positionId,
            data: { classification },
          });
        } else {
          addToast({
            type: 'warning',
            title: t('boq.ai_no_classification', { defaultValue: 'No Classification Found' }),
            message: t('boq.ai_no_classification_msg', { defaultValue: 'Could not determine classification from cost database.' }),
          });
        }
      } catch (err) {
        const detail = err instanceof Error ? err.message : String(err);
        addToast({
          type: 'error',
          title: t('boq.ai_classify_error', { defaultValue: 'Classification failed' }),
          message: detail.includes('API') ? detail : t('boq.ai_error_generic', { defaultValue: 'Could not connect to AI service. Check that the embedding model is available.' }),
        });
      }
    },
    [boq?.positions, updatePositionMutate, addToast, t, ensureVectorDB],
  );

  const [isCheckingAnomalies, setIsCheckingAnomalies] = useState(false);
  const anomalyAbortRef = useRef<AbortController | null>(null);

  const handleCancelAnomalies = useCallback(() => {
    anomalyAbortRef.current?.abort();
    setIsCheckingAnomalies(false);
    addToast({ type: 'info', title: t('boq.anomaly_cancelled', { defaultValue: 'Price check cancelled' }) });
  }, [addToast, t]);

  const handleCheckAnomalies = useCallback(async () => {
    if (!boqId) return;
    if (!ensureVectorDB()) return;
    anomalyAbortRef.current?.abort();
    const controller = new AbortController();
    anomalyAbortRef.current = controller;

    // Auto-timeout after 30 seconds
    const timeout = setTimeout(() => controller.abort(), 30000);

    setIsCheckingAnomalies(true);
    useProgressStore.getState().start();
    try {
      const result = await boqApi.checkAnomalies(boqId);
      const map = new Map<string, { severity: string; message: string; suggestion: number }>();
      for (const a of result.anomalies) {
        map.set(a.position_id, {
          severity: a.severity,
          message: a.message,
          suggestion: a.suggestion,
        });
      }
      setAnomalyMap(map);
      if (result.anomalies.length > 0) {
        addToast({
          type: 'warning',
          title: t('boq.anomalies_found', { defaultValue: 'Pricing Anomalies Found' }),
          message: t('boq.anomalies_count', {
            defaultValue: '{{count}} anomalies detected in {{total}} positions',
            count: result.anomalies.length,
            total: result.positions_checked,
          }),
        });
      } else {
        addToast({
          type: 'success',
          title: t('boq.no_anomalies', { defaultValue: 'No Anomalies' }),
          message: t('boq.all_rates_normal', { defaultValue: 'All rates are within normal market range.' }),
        });
      }
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      addToast({
        type: 'error',
        title: t('boq.anomaly_check_error', { defaultValue: 'Anomaly check failed' }),
        message: detail.includes('API') ? detail : t('boq.ai_error_generic', { defaultValue: 'Could not connect to AI service. Check that the embedding model is available.' }),
      });
    } finally {
      clearTimeout(timeout);
      setIsCheckingAnomalies(false);
      anomalyAbortRef.current = null;
      useProgressStore.getState().done();
    }
  }, [boqId, addToast, t, ensureVectorDB]);

  /* ── AI Cost Finder handlers ────────────────────────────────────── */

  const handleCostFinderApplyRate = useCallback(
    (positionId: string, rate: number, source: string) => {
      updateMutation.mutate({
        id: positionId,
        data: { unit_rate: rate, source: 'cost_database' },
      });
      addToast({
        type: 'success',
        title: t('boq.cost_finder_applied', { defaultValue: 'Rate Applied' }),
        message: `${fmtWithCurrency(rate, locale, currencyCode)} (${source})`,
      });
    },
    [updateMutation, addToast, t, locale, currencyCode],
  );

  /**
   * Candidates-hub Apply — the operator picked one row off the advisory
   * top-10. Same guarded write as the cost-finder apply: unit_rate +
   * corpus provenance (code + item id) stamped into metadata, so the
   * description cell's provenance chip keeps tracing the price.
   */
  const handleCandidateApply = useCallback(
    (positionId: string, match: CwicrMatchResult) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const prevMeta = (pos.metadata as Record<string, unknown> | undefined) ?? {};
      const newMeta: Record<string, unknown> = {
        ...prevMeta,
        cost_item_code: match.code,
        cost_item_id: match.cost_item_id,
        source: match.source === 'precedent' ? 'precedent' : 'cost_database',
      };
      if (Array.isArray(prevMeta.resources) && prevMeta.resources.length === 1) {
        const r0 = prevMeta.resources[0] as Record<string, unknown>;
        newMeta.resources = [
          {
            ...r0,
            code: match.code || r0.code,
            name: match.description || r0.name,
            unit: match.unit || pos.unit || r0.unit,
            quantity: 1,
            unit_rate: match.unit_rate,
            total: match.unit_rate,
            currency: match.currency || r0.currency || 'EUR',
          },
        ];
      }
      if (match.applied_variant) {
        newMeta.variant = {
          label: match.applied_variant.label,
          price: match.applied_variant.price,
          index: match.applied_variant.index,
        };
      }
      updatePositionMutate({
        id: positionId,
        data: { unit_rate: match.unit_rate, metadata: newMeta },
      });
      addToast({
        type: 'success',
        title: t('boq.cost_finder_applied', { defaultValue: 'Rate Applied' }),
        message: `${fmtWithCurrency(match.unit_rate, locale, currencyCode)} (${match.code})`,
      });
    },
    [boq?.positions, updatePositionMutate, addToast, t, locale, currencyCode],
  );

  /* Norm / precedent picked in the candidates drawer — the pick is applied
   * AS THE POSITION'S ANALYSIS: the server recomputes quantities from the
   * norm's own recipe (client rates are never trusted) and writes
   * metadata.resources + norm_analysis in one write. A 422 from the gate
   * means the recipe is incomplete — surface it, never invent a fill. */
  /* Quick-apply cannot satisfy the deliberate supply gate silently: when a
     доставка line is applied from the candidates drawer, the server rightly
     refuses without a delivered-object pick or an explicit skip. The honest
     route is to fetch the analysis' own supply block and let the operator
     choose - the dialog below carries that decision back into the apply. */
  const [supplyPrompt, setSupplyPrompt] = useState<{
    positionId: string;
    req: { jifwr?: string | null; precedent_id?: string };
    supply: NormSupplyBlock;
  } | null>(null);

  /* The precedent apply gate refused: the bill's declared total and the
   * recipe's recomputed sum diverge >2x — the operator names which lands. */
  const [divergencePrompt, setDivergencePrompt] = useState<{
    positionId: string;
    req: { jifwr?: string | null; precedent_id?: string };
    detail: PrecedentDivergenceDetail;
  } | null>(null);

  const applyAnalysis = useCallback(
    async (
      positionId: string,
      req: { jifwr?: string | null; precedent_id?: string },
      extras?: {
        supply?: { rate: string; card_code?: string; unit?: string; description?: string; quantity?: string } | null;
        supply_skipped?: boolean;
        divergence_choice?: 'observed' | 'recipe';
      },
    ) => {
      const res = await boqApi.applyNormAnalysis(positionId, {
        jifwr: req.jifwr ?? null,
        precedent_id: req.precedent_id,
        rates: {},
        set_unit_rate: true,
        ...(extras ?? {}),
      });
      invalidateAll();
      const rate = res.derived_unit_rate != null ? Number(res.derived_unit_rate) : null;
      const unpricedN = res.unpriced?.length ?? 0;
      addToast({
        type: unpricedN > 0 ? 'info' : 'success',
        title: t('boq.analysis_applied', { defaultValue: 'Analysis Applied' }),
        message:
          `${rate != null && rate > 0 ? fmtWithCurrency(rate, locale, currencyCode) : '—'}` +
          // res.label carries the precedent's own name on the аналог path
          // (jifwr is null there - "(null)" used to print literally).
          ` (${req.jifwr ?? res.label ?? res.jifwr})` +
          (unpricedN > 0
            ? ` · ${t('boq.analysis_unpriced', { defaultValue: '{{n}} без цена', n: unpricedN })}`
            : ''),
      });
    },
    [invalidateAll, addToast, t, locale, currencyCode],
  );

  const handleCandidateApplyAnalysis = useCallback(
    async (positionId: string, req: { jifwr?: string | null; precedent_id?: string }) => {
      try {
        await applyAnalysis(positionId, req);
      } catch (err) {
        if (isSupplyMissingError(err)) {
          try {
            const analysis = await boqApi.getNormAnalysis(positionId, req.jifwr ?? null);
            if (analysis.supply?.declared) {
              setSupplyPrompt({ positionId, req, supply: analysis.supply });
              return;
            }
          } catch {
            /* fall through to the plain error toast */
          }
        }
        // The precedent's two honest prices disagree >2x - ask which lands.
        const divergence = precedentDivergenceDetail(err);
        if (divergence) {
          setDivergencePrompt({ positionId, req, detail: divergence });
          return;
        }
        addToast({
          type: 'error',
          title: t('boq.analysis_apply_failed', { defaultValue: 'Analysis apply failed' }),
          message: getErrorMessage(err),
        });
      }
    },
    [applyAnalysis, addToast, t],
  );

  const handleCostFinderAddPosition = useCallback(
    (data: CreatePositionData) => {
      addMutation.mutate(data);
      addToast({
        type: 'success',
        title: t('boq.cost_finder_added', { defaultValue: 'Position Added' }),
        message: data.description?.slice(0, 60) ?? '',
      });
    },
    [addMutation, addToast, t],
  );

  const handleApplyAnomalySuggestion = useCallback(
    (positionId: string, suggestedRate: number) => {
      updatePositionMutate({
        id: positionId,
        data: { unit_rate: suggestedRate },
      });
      setAnomalyMap((prev) => {
        const next = new Map(prev);
        next.delete(positionId);
        return next;
      });
      addToast({
        type: 'success',
        title: t('boq.anomaly_rate_applied', { defaultValue: 'Suggested Rate Applied' }),
        message: fmtWithCurrency(suggestedRate, locale, currencyCode),
      });
    },
    [updatePositionMutate, addToast, t, locale, currencyCode],
  );

  const handleIgnoreAnomaly = useCallback((positionId: string) => {
    setAnomalyMap((prev) => {
      const next = new Map(prev);
      next.delete(positionId);
      return next;
    });
  }, []);

  const handleDismissAnomalies = useCallback(() => {
    setAnomalyMap(new Map());
  }, []);

  const handleAcceptAllAnomalies = useCallback(() => {
    for (const [positionId, anomaly] of anomalyMap.entries()) {
      updateMutation.mutate({
        id: positionId,
        data: { unit_rate: anomaly.suggestion },
      });
    }
    const count = anomalyMap.size;
    setAnomalyMap(new Map());
    addToast({
      type: 'success',
      title: t('boq.all_anomalies_resolved', {
        defaultValue: 'All {{count}} suggested rates applied',
        count,
      }),
    });
  }, [anomalyMap, updateMutation, addToast, t]);

  /* ── Smart import ───────────────────────────────────────────────────── */

  const importInputRef = useRef<HTMLInputElement>(null);
  const [isImporting, setIsImporting] = useState(false);
  const [showImportPreview, setShowImportPreview] = useState(false);

  const handleImportFile = useCallback(
    async (file: File) => {
      if (!boqId) return;
      setIsImporting(true);
      const token = useAuthStore.getState().accessToken;
      const form = new FormData();
      form.append('file', file);

      // GAEB DA XML files (.x81/.x83/.x84/.xml) have a dedicated parser on
      // the backend (``/import/gaeb/``) that understands the GAEB-specific
      // structure — namespace-agnostic, X81/X83/X84 schema-aware. Smart
      // import doesn't recognise these, so the file would be silently
      // rejected. Route by extension before posting.
      const ext = (file.name.split('.').pop() ?? '').toLowerCase();
      const isGaeb = ['x81', 'x83', 'x84'].includes(ext) ||
        (ext === 'xml' && /\.(x8[134]|gaeb)\.xml$/i.test(file.name));
      const endpoint = isGaeb
        ? `/api/v1/boq/boqs/${boqId}/import/gaeb/`
        : `/api/v1/boq/boqs/${boqId}/import/smart/`;

      // Tell the user *immediately* that the import is in flight — the server
      // can take 30+ seconds for large XLSX/PDF/CAD files, and without this
      // toast the UI looks frozen (Bug 2).
      addToast({
        type: 'info',
        title: t('boq.import_started', { defaultValue: 'Importing {{name}}…', name: file.name }),
        message: isGaeb
          ? t('boq.import_started_gaeb_hint', {
              defaultValue: 'Parsing GAEB XML - namespace-agnostic, X81/X83/X84 supported.',
            })
          : t('boq.import_started_hint', {
              defaultValue: 'Large files (PDF / CAD / 1000+ rows) may take up to 60 seconds.',
            }),
      });

      // Abort if the server doesn't respond within 5 minutes. Without a timeout
      // the fetch hangs and the user thinks the page froze (Bug 2).
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 300_000);

      try {
        const lang = activeLanguageTag();
        const res = await fetch(endpoint, {
          method: 'POST',
          // A raw fetch gets no Accept-Language from the api client, and the
          // refusal it may bring back (a locked bill's 409) is worded by the
          // server, so name the UI language or it comes in the browser's.
          headers: {
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
            ...(lang ? { 'Accept-Language': lang } : {}),
          },
          body: form,
          signal: controller.signal,
        });
        clearTimeout(timeoutId);

        if (!res.ok) {
          const body = await res.json().catch(() => ({ detail: res.statusText }));
          throw new Error(extractErrorMessageFromBody(body) ?? 'Import failed');
        }

        const result: ImportToastResult = await res.json();
        const toast = importToastText(result, isGaeb, t);
        addToast({
          type: importLanded(result) ? 'success' : 'warning',
          title: toast.title,
          message: toast.message,
        });

        invalidateAll();
      } catch (err) {
        clearTimeout(timeoutId);
        const isTimeout = err instanceof DOMException && err.name === 'AbortError';
        addToast({
          type: 'error',
          title: t('boq.import_failed', { defaultValue: 'Import failed' }),
          message: isTimeout
            ? t('boq.import_timeout', {
                defaultValue: 'Server did not respond within 5 minutes. The file may be too large - try splitting it.',
              })
            : err instanceof Error ? err.message : 'Unknown error',
        });
      } finally {
        setIsImporting(false);
      }
    },
    [boqId, addToast, queryClient, t],
  );

  const handleImportInputChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0];
      if (file) handleImportFile(file);
      e.target.value = '';
    },
    [handleImportFile],
  );

  /* ── AG Grid footer rows (must be before early returns — Rules of Hooks) */
  const hasPositions = boq ? boq.positions.length > 0 : false;

  const boqFooterRows = useMemo(() => {
    type FooterRow = { _isFooter: true; _footerType: string; id: string; description: string; total: number; ordinal: string; unit: string; quantity: number; unit_rate: number; _resourceSplitMoney?: Record<string, number> };
    const rows: FooterRow[] = [];
    if (!hasPositions) return rows;
    const base = { _isFooter: true as const, ordinal: '', unit: '', quantity: 0, unit_rate: 0 };
    // Estimate-wide money per resource type (Material / Labor / Equipment):
    // for every leaf position with a split, money(type) = share(type) x
    // unit_rate x quantity, rebased into the project base currency (same
    // convertToBase path as directCost) so mixed-currency positions sum
    // correctly. Rendered on the DIRECT COST footer row of the M/L/E split
    // columns so the estimator sees absolute cost-driver totals, not just
    // per-position percentages.
    const splitMoney = resourceSplitMoneyTotals(
      boq?.positions ?? [],
      undefined,
      currencyCode,
      fxRates,
    );
    rows.push({ ...base, _footerType: 'direct_cost', id: '_direct_cost', description: t('boq.direct_cost', { defaultValue: 'DIRECT COST' }), total: directCost, ...(splitMoney ? { _resourceSplitMoney: splitMoney } : {}) });
    for (const m of markupTotals) {
      rows.push({ ...base, _footerType: `markup_${m.id}`, id: `_markup_${m.id}`, description: `${m.name} ${fmt.format(m.percentage)}%`, total: m.amount });
    }
    rows.push({ ...base, _footerType: 'net_total', id: '_net_total', description: t('boq.net_total', { defaultValue: 'NET TOTAL' }), total: netTotal });
    if (vatRate > 0) {
      rows.push({ ...base, _footerType: 'vat', id: '_vat', description: `${t('boq.vat', { defaultValue: 'VAT' })} ${fmt.format(vatRate * 100)}%`, total: vatAmount });
      rows.push({ ...base, _footerType: 'gross_total', id: '_gross_total', description: t('boq.gross_total', { defaultValue: 'GROSS TOTAL' }), total: grossTotal });
    }
    return rows;
  }, [hasPositions, boq?.positions, directCost, markupTotals, netTotal, vatRate, vatAmount, grossTotal, t, fmt, currencyCode, fxRates]);

  /** Handle cost suggestion selected from AG Grid autocomplete editor */
  const handleGridSelectSuggestion = useCallback(
    (positionId: string, item: CostAutocompleteItem) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const components = item.components || [];
      const resources = components.map((c) => ({
        name: c.name, code: c.code || '', type: c.type || 'other',
        unit: c.unit, ...catalogComponentAmounts(c),
      }));
      const newMeta: Record<string, unknown> = { ...pos.metadata, cost_item_code: item.code, source: 'cost_database' };
      if (resources.length > 0) newMeta.resources = resources;
      // Carry through the scope-of-work bullets from the catalog so the
      // BOQ grid can surface them as a readable (i) hint next to the
      // description. Only stamps when the catalog row actually carried
      // the data — empty/missing keeps the position metadata clean.
      const sow = item.metadata_?.scope_of_work;
      if (Array.isArray(sow) && sow.length > 0) {
        newMeta.scope_of_work = sow;
      } else {
        delete newMeta.scope_of_work;
      }
      let computedRate = item.rate;
      if (resources.length > 0) {
        computedRate = resources.reduce((s, r) => s + (r.total || r.quantity * r.unit_rate), 0);
        computedRate = Math.round(computedRate * 100) / 100;
      }
      updatePositionMutate({
        id: positionId,
        data: { description: item.description, unit: item.unit, unit_rate: computedRate, classification: item.classification || {}, metadata: newMeta },
      });
    },
    [boq?.positions, updatePositionMutate],
  );

  /** Handle save position to database from AG Grid actions */
  const handleGridSaveToDatabase = useCallback(
    async (positionId: string) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      try {
        const resources = (pos.metadata?.resources as Array<{ name: string; code?: string; type: string; unit: string; quantity: number; unit_rate: number }>) || [];
        await apiPost('/v1/costs/', {
          code: `MY-${Date.now().toString(36).toUpperCase()}`,
          description: pos.description, unit: pos.unit, rate: pos.unit_rate,
          source: 'custom', region: 'CUSTOM',
          components: resources.map((r) => ({ name: r.name, code: r.code || '', type: r.type, unit: r.unit, quantity: r.quantity, unit_rate: r.unit_rate, cost: r.quantity * r.unit_rate })),
          metadata: { saved_from_boq: true, saved_date: new Date().toISOString() },
        });
        addToast({ type: 'success', title: t('boq.saved_to_database', { defaultValue: 'Saved to My Database' }) });
      } catch {
        addToast({ type: 'error', title: t('boq.save_failed', { defaultValue: 'Failed to save' }) });
      }
    },
    [boq?.positions, t, addToast],
  );

  /** Build the import payload for "Save as Assembly" for one position.
   *
   * Uses the import endpoint because it takes the assembly AND its
   * components in a single round-trip (the per-component POST loop was
   * O(N) sequential requests and left a half-built recipe behind when a
   * later component failed), and because it auto-suffixes a duplicate
   * code instead of 409-ing - two positions that share an ordinal used
   * to collide on ``FROM-BOQ-<ordinal>`` and surface as a bare
   * "Failed to create assembly". */
  const buildAssemblyImportPayload = useCallback(
    (pos: Position) => {
      const resources = (pos.metadata?.resources as Array<{
        name: string; code?: string; type?: string; unit: string;
        quantity: number; unit_rate: number; total?: number;
      }>) || [];
      return {
        assembly: {
          code: `FROM-BOQ-${(pos.ordinal || '').replace(/[^a-zA-Z0-9]/g, '-') || Date.now().toString(36).toUpperCase()}`,
          name: (pos.description || 'Assembly from BOQ').slice(0, 500),
          unit: pos.unit || 'm2',
          category: 'custom',
          currency: currencyCode || 'EUR',
          bid_factor: 1.0,
          components: resources.length
            ? resources.map((r, i) => ({
                description: r.name || '',
                resource_type: r.type || undefined,
                factor: 1.0,
                quantity: r.quantity || 1,
                unit: r.unit || pos.unit || 'm2',
                unit_cost: r.unit_rate || 0,
                sort_order: i,
              }))
            : [
                {
                  description: pos.description || 'Main item',
                  factor: 1.0,
                  quantity: 1,
                  unit: pos.unit || 'm2',
                  unit_cost: pos.unit_rate || 0,
                },
              ],
        },
      };
    },
    [currencyCode],
  );

  /** Handle "Save as Assembly" from the BOQ position context menu */
  const handleSaveAsAssembly = useCallback(
    async (positionId: string) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;

      try {
        const assemblyResp = await apiPost<{ id: string; name: string }>(
          '/v1/assemblies/import/',
          buildAssemblyImportPayload(pos),
        );
        addToast({
          type: 'success',
          title: t('boq.saved_as_assembly', { defaultValue: 'Saved as Assembly' }),
          message: assemblyResp.name,
        });
      } catch {
        addToast({
          type: 'error',
          title: t('boq.save_as_assembly_failed', { defaultValue: 'Failed to create assembly' }),
        });
      }
    },
    [boq?.positions, buildAssemblyImportPayload, t, addToast],
  );

  /** Batch "Save as Assembly" for every selected position.
   *
   * One import call per position, run in small parallel batches - each
   * assembly is independent (a malformed position must not sink the
   * rest), so the result is a per-position tally rather than all-or-
   * nothing. */
  const handleBatchSaveAsAssembly = useCallback(
    async (ids: string[]) => {
      const positions = ids
        .map((id) => boq?.positions.find((p) => p.id === id))
        .filter((p): p is NonNullable<typeof p> => p != null);
      if (!positions.length) return;

      const CONCURRENCY = 5;
      let saved = 0;
      let failed = 0;
      for (let i = 0; i < positions.length; i += CONCURRENCY) {
        const results = await Promise.allSettled(
          positions
            .slice(i, i + CONCURRENCY)
            .map((pos) => apiPost('/v1/assemblies/import/', buildAssemblyImportPayload(pos))),
        );
        saved += results.filter((r) => r.status === 'fulfilled').length;
        failed += results.filter((r) => r.status === 'rejected').length;
      }

      addToast(
        failed === 0
          ? {
              type: 'success',
              title: t('boq.batch_assembly_saved', {
                defaultValue: '{{count}} assemblies saved',
                count: saved,
              }),
            }
          : {
              type: saved > 0 ? 'warning' : 'error',
              title: t('boq.batch_assembly_saved_partial', {
                defaultValue: '{{saved}} assemblies saved, {{failed}} failed',
                saved,
                failed,
              }),
            },
      );
    },
    [boq?.positions, buildAssemblyImportPayload, t, addToast],
  );

  /** Handle formula applied from AG Grid quantity editor.
   *
   * Issue #90: when ``formula`` is non-empty we persist it under
   * ``metadata.formula`` so the ƒx badge + round-trip edit work. When it's
   * empty (the user replaced an existing formula with a plain number) we
   * strip the key so a stale formula doesn't outlive its source. */
  const handleGridFormulaApplied = useCallback(
    (positionId: string, formula: string, _result: number) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      const existingMeta = (pos.metadata ?? {}) as Record<string, unknown>;
      const nextMeta = { ...existingMeta };
      if (formula) {
        nextMeta.formula = formula;
      } else {
        delete nextMeta.formula;
      }
      updatePositionMutate({
        id: positionId,
        data: { metadata: nextMeta },
      });
    },
    [boq?.positions, updatePositionMutate],
  );

  /** Price-analysis drawer state (unit-rate build-up of one position) */
  const [priceAnalysisPositionId, setPriceAnalysisPositionId] = useState<string | null>(null);
  const [candidatesPositionId, setCandidatesPositionId] = useState<string | null>(null);

  /**
   * Position-actuals drawer state (what the site has recorded against one
   * position). Lives here rather than in the grid because the endpoint is
   * project scoped and only this page knows the project.
   */
  const [actualsPositionId, setActualsPositionId] = useState<string | null>(null);

  /** Take-off sheet state. The panel reads and computes on its own; this
   *  page keeps the id because it owns the position mutation the sheet is
   *  saved through, and a second mutation over the same cache would be one
   *  writer too many. */
  const [measurementPositionId, setMeasurementPositionId] = useState<string | null>(null);

  /* ── Issue #435: provenance of the lines of a variation's bill ─────────
   * Only a bill raised for a variation request carries traces, so the query
   * is off on every other bill and the grid gets no trace map, which is what
   * hides the chip and the menu entry there. The map is the request's own
   * trace rows keyed by position; saving one in the drawer invalidates it,
   * and the grid repaints the ordinal column when it changes. */
  const variationRequestId = boq?.variation_request_id ?? null;
  const variationBoqQ = useQuery({
    queryKey: ['variations', 'request-boq', variationRequestId],
    queryFn: () => getVariationRequestBOQ(variationRequestId as string),
    enabled: Boolean(variationRequestId),
    staleTime: 60_000,
    refetchOnWindowFocus: false,
  });
  const variationTraceByPosition = useMemo(() => {
    const map = new Map<string, VariationBOQTrace>();
    for (const trace of variationBoqQ.data?.traces ?? []) map.set(trace.position_id, trace);
    return map;
  }, [variationBoqQ.data?.traces]);
  const variationTraceBadges = useMemo<Record<string, VariationLineTraceBadge> | undefined>(() => {
    if (!variationRequestId) return undefined;
    const shortFor = (kind: string) =>
      kind === 'removed'
        ? t('boq.variation_kind_short_removed', { defaultValue: 'R' })
        : kind === 'modified'
          ? t('boq.variation_kind_short_modified', { defaultValue: 'M' })
          : t('boq.variation_kind_short_added', { defaultValue: 'A' });
    const out: Record<string, VariationLineTraceBadge> = {};
    for (const trace of variationTraceByPosition.values()) {
      const traced = Boolean(trace.contract_line_id || trace.source_position_id);
      const source = trace.contract_line_id
        ? t('boq.variation_trace_to_contract_line', { defaultValue: 'a contract line' })
        : t('boq.variation_trace_to_position', { defaultValue: 'an estimate position' });
      out[trace.position_id] = {
        kind: trace.change_kind,
        traced,
        short: traced ? shortFor(trace.change_kind) : '?',
        title: traced
          ? t('boq.variation_trace_badge_traced', {
              defaultValue: 'Traced to {{source}} as {{kind}}. Right-click to change.',
              source,
              kind: changeKindLabel(trace.change_kind, t).toLowerCase(),
            })
          : t('boq.variation_trace_badge_untraced', {
              defaultValue: 'Not traced to a contract line or estimate position yet. Right-click to trace.',
            }),
      };
    }
    return out;
  }, [variationRequestId, variationTraceByPosition, t]);
  const variationUntracedBadge = useMemo<VariationLineTraceBadge | undefined>(
    () =>
      variationRequestId
        ? {
            kind: 'added',
            traced: false,
            short: '?',
            title: t('boq.variation_trace_badge_untraced', {
              defaultValue: 'Not traced to a contract line or estimate position yet. Right-click to trace.',
            }),
          }
        : undefined,
    [variationRequestId, t],
  );
  /** The line whose provenance drawer is open. */
  const [tracePositionId, setTracePositionId] = useState<string | null>(null);

  /** Comment drawer state */
  const [commentPositionId, setCommentPositionId] = useState<string | null>(null);
  const userEmail = useAuthStore((s) => s.userEmail) ?? '';
  const userRole = useAuthStore((s) => s.userRole);
  const isManager = userRole === 'admin' || userRole === 'manager';

  const handleAddComment = useCallback(
    (positionId: string) => {
      setCommentPositionId(positionId);
    },
    [],
  );

  const handleSaveComments = useCallback(
    (positionId: string, updatedComments: CommentEntry[]) => {
      const pos = boq?.positions.find((p) => p.id === positionId);
      if (!pos) return;
      // Store new array format; also keep legacy `comment` field for backward compat
      const lastText = updatedComments.length > 0 ? updatedComments[updatedComments.length - 1]!.text : undefined;
      updateMutation.mutate({
        id: positionId,
        data: {
          metadata: {
            ...pos.metadata,
            comments: updatedComments,
            comment: lastText, // backward compat
          },
        },
      });
    },
    [boq?.positions, updateMutation],
  );

  /* ── Stable props for BOQGrid ──────────────────────────────────────
     These used to be written inline in the JSX below, so every render of
     this page handed the grid new objects and functions. The display
     currency feeds the grid's column defs, where a new object rebuilt every
     column on every render of the page. */
  const gridDisplayCurrencyCode = displayCurrencyMeta?.currency;
  const gridDisplayCurrencyRate = displayCurrencyMeta?.rate;
  const gridDisplayCurrency = useMemo(
    () =>
      gridDisplayCurrencyCode !== undefined && gridDisplayCurrencyRate !== undefined
        ? { code: gridDisplayCurrencyCode, rate: gridDisplayCurrencyRate }
        : null,
    [gridDisplayCurrencyCode, gridDisplayCurrencyRate],
  );
  const fxSettingsProjectId = boq?.project_id;
  const handleOpenFxRateSettings = useCallback(() => {
    if (fxSettingsProjectId) navigate(`/projects/${fxSettingsProjectId}/settings#fx-rates`);
  }, [navigate, fxSettingsProjectId]);
  const handleAddChildPosition = useCallback(
    (parentId: string) => handleAddPosition(parentId),
    [handleAddPosition],
  );
  const handleHighlightBIMElements = useCallback(
    (elementIds: string[]) => {
      setBOQLinkSelection(null, elementIds);
    },
    [setBOQLinkSelection],
  );

  /* ── Loading state ─────────────────────────────────────────────────── */

  if (isLoading) {
    return (
      <div className="w-full py-8 animate-fade-in">
        <div className="space-y-4">
          <div className="h-8 w-48 rounded-lg bg-surface-secondary animate-shimmer bg-gradient-to-r from-surface-secondary via-surface-tertiary to-surface-secondary bg-[length:200%_100%]" />
          <div className="h-4 w-80 rounded-md bg-surface-secondary animate-shimmer bg-gradient-to-r from-surface-secondary via-surface-tertiary to-surface-secondary bg-[length:200%_100%]" />
          <div className="mt-6 rounded-xl border border-border-light bg-surface-elevated overflow-hidden">
            {Array.from({ length: 8 }).map((_, i) => (
              <div
                key={i}
                className="h-12 border-b border-border-light animate-shimmer bg-gradient-to-r from-surface-secondary via-surface-tertiary to-surface-secondary bg-[length:200%_100%]"
                style={{ animationDelay: `${i * 80}ms` }}
              />
            ))}
          </div>
        </div>
      </div>
    );
  }

  if (isError) {
    return (
      <div className="w-full py-16 text-center">
        <p className="text-content-secondary">{t('boq.load_error', { defaultValue: 'Failed to load BOQ. Please try again.' })}</p>
      </div>
    );
  }

  if (!boq) {
    return (
      <div className="w-full py-16 text-center">
        <p className="text-content-secondary">{t('boq.not_found', { defaultValue: 'BOQ not found' })}</p>
      </div>
    );
  }

  /* ── Render ────────────────────────────────────────────────────────── */

  return (
    <div
      ref={editorContainerRef}
      tabIndex={-1}
      className="w-full animate-fade-in pb-12 outline-none"
    >
      {/* ── Breadcrumb ────────────────────────────────────────────────── */}
      <Breadcrumb
        className="mb-5"
        items={[
          ...(project ? [{ label: project.name, to: `/projects/${project.id}` }] : []),
          { label: t('boq.title', 'Bill of Quantities'), to: '/boq' },
          { label: boq.name },
        ]}
      />

      {/* ── Info card ─────────────────────────────────────────────────────
          Full-bleed grid editor (style guide §1 viewer exception): the
          canonical DismissibleInfo lives in the header zone above the grid,
          never over it. */}
      <DismissibleInfo
        storageKey="boq-editor"
        className="mb-4"
        title={t('boq_editor.intro_title', { defaultValue: 'Edit the estimate without losing the thread' })}
        more={t('boq_editor.intro_more', { defaultValue: '' }) ? <IntroRichText text={t('boq_editor.intro_more')} /> : undefined}
        links={[
          { label: t('nav.assemblies', { defaultValue: 'Assemblies' }), onClick: () => navigate('/assemblies') },
          { label: t('nav.costs', { defaultValue: 'Cost Database' }), onClick: () => navigate('/costs') },
          {
            label: t('nav.cost_explorer', { defaultValue: 'Cost Explorer' }),
            onClick: () => navigate('/cost-explorer'),
          },
          { label: t('nav.validation', { defaultValue: 'Validation' }), onClick: () => navigate('/validation') },
          // CONN-83 — outbound AI affordances. Draft a fresh set of positions
          // with the AI Quick Estimate, or ask the Cost Advisor about rates
          // while pricing. The Quick Estimate save dialog already defaults to
          // the globally active project, so no project param is emitted here.
          // The advisor consumes a ?q= prefill separately under its own batch.
          {
            label: t('boq.draft_with_ai', { defaultValue: 'Draft positions with AI' }),
            onClick: () => navigate('/ai-estimate'),
          },
          {
            label: t('boq.ask_cost_advisor', { defaultValue: 'Ask the Cost Advisor' }),
            onClick: () => navigate('/advisor'),
          },
        ]}
      >
        {t('boq_editor.intro_body', {
          defaultValue:
            'This is the working grid where you add, renumber and price positions in a hierarchy, paste from Excel, apply assemblies and link rows to cost-database items or BIM elements. Changes recompute the total instantly and stay available to validation and the cost rollup.',
        })}
      </DismissibleInfo>

      {/* ── Header bar ─────────────────────────────────────────────────── */}
      <div className="mb-4 space-y-2">
        <div className="flex items-center gap-3 min-w-0">
          <h1 className="text-xl font-bold text-content-primary truncate">{boq.name}</h1>
          <Badge
            variant={
              boq.status === 'final' ? 'success' : boq.status === 'draft' ? 'blue' : 'neutral'
            }
            size="md"
          >
            {boq.status === 'draft' ? t('boq.draft', { defaultValue: 'draft' }) : boq.status === 'final' ? t('boq.final', { defaultValue: 'final' }) : boq.status}
          </Badge>
          {boq.is_locked && (
            <Badge variant="warning" size="sm" className="ml-2">
              <Lock size={12} className="mr-1" /> {t('boq.locked', { defaultValue: 'LOCKED' })}
            </Badge>
          )}
          {boq.estimate_type && (
            <Badge variant="neutral" size="sm" className="ml-2">
              {t(`boq.estimate_type_${boq.estimate_type}`, { defaultValue: boq.estimate_type })}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-2">
          {boq.description && (
            <p className="text-sm text-content-secondary truncate flex-1">{boq.description}</p>
          )}
          <div className="flex items-center gap-2 flex-shrink-0">
            {!boq.is_locked && boq.status === 'draft' && (
              <Button
                variant="secondary"
                size="sm"
                onClick={async () => {
                  try {
                    await apiPatch(`/v1/boq/boqs/${boqId}`, { status: 'final' });
                    queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
                    addToast({ type: 'success', title: t('boq.submitted_for_review', { defaultValue: 'Submitted for review' }) });
                  } catch (err) {
                    addToast({ type: 'error', title: t('boq.submit_review_failed', { defaultValue: 'Could not submit for review' }), message: err instanceof Error ? err.message : '' });
                  }
                }}
                title={t('boq.submit_review_tooltip', { defaultValue: 'Submit this estimate for review and approval' })}
              >
                <CheckCircle size={14} className="mr-1" />
                {t('boq.submit_for_review', { defaultValue: 'Submit for Review' })}
              </Button>
            )}
            {!boq.is_locked && boq.status === 'final' && !isManager && (
              <Badge variant="blue" size="sm">{t('boq.in_review', { defaultValue: 'In Review' })}</Badge>
            )}
            {!boq.is_locked && boq.status === 'final' && isManager && (
              <Button
                variant="ghost"
                size="sm"
                onClick={async () => {
                  try {
                    await apiPatch(`/v1/boq/boqs/${boqId}`, { status: 'draft' });
                    queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
                    addToast({ type: 'info', title: t('boq.returned_to_draft', { defaultValue: 'Returned to draft for changes' }) });
                  } catch (err) {
                    addToast({ type: 'error', title: t('boq.request_changes_failed', { defaultValue: 'Could not return the estimate to draft' }), message: err instanceof Error ? err.message : '' });
                  }
                }}
              >
                <ArrowLeft size={14} className="mr-1" />
                {t('boq.request_changes', { defaultValue: 'Request Changes' })}
              </Button>
            )}
            {!boq.is_locked && isManager && (
              <Button variant="secondary" size="sm" onClick={handleLock} disabled={lockMutation.isPending} title={t('boq.lock_tooltip', { defaultValue: 'Lock prevents edits. Create a revision to make changes to a locked estimate.' })}>
                <Lock size={14} className="mr-1" />
                {t('boq.lock', { defaultValue: 'Lock Estimate' })}
              </Button>
            )}
            {boq.is_locked && isManager && (
              <Button variant="ghost" size="sm" onClick={handleUnlock} disabled={unlockMutation.isPending}>
                <Lock size={14} className="mr-1" />
                {t('boq.unlock', { defaultValue: 'Unlock' })}
              </Button>
            )}
            {boq.is_locked && (
              <Button variant="secondary" size="sm" onClick={handleCreateBudget} disabled={createBudgetMutation.isPending}>
                <Wallet size={14} className="mr-1" />
                {t('boq.create_budget', { defaultValue: 'Create Budget' })}
              </Button>
            )}
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setModelReviewOpen(true)}
              title={t('boq.model_review_btn_hint', {
                defaultValue: 'Re-pull quantities from linked BIM models',
              })}
            >
              <RefreshCw size={14} className="mr-1" />
              {t('boq.model_review_btn', { defaultValue: 'Model sync' })}
            </Button>
            {/* Deep link OUT to the Validation dashboard, carrying this BOQ and
                its project so the target lands pre-selected (2 clicks to a
                result). The dashboard persists a server-side report; the
                toolbar's inline Validate keeps the quick in-grid check. */}
            <Button
              variant="ghost"
              size="sm"
              to={`/validation?boq_id=${boq.id}&project=${boq.project_id}`}
              title={t('boq.validate_dashboard_hint', {
                defaultValue: 'Open the Validation dashboard for this BOQ',
              })}
            >
              <ShieldCheck size={14} className="mr-1" />
              {t('boq.validate_dashboard_btn', { defaultValue: 'Validate' })}
            </Button>
            <Button
              variant="secondary"
              size="sm"
              to={`/schedule?project_id=${encodeURIComponent(boq.project_id)}&generateBoqId=${encodeURIComponent(boq.id)}&view=linear`}
              title={t('boq.linear_schedule_hint', {
                defaultValue: 'Генерирай Линеен Календарен График (СМР + Работна ръка + Механизация) от тази КСС',
              })}
            >
              <Layers size={14} className="mr-1" />
              {t('boq.linear_schedule_btn', { defaultValue: 'Линеен график' })}
            </Button>
            <Button
              variant="secondary"
              size="sm"
              onClick={() =>
                setAutoNorm((s) => ({
                  ...s,
                  open: true,
                  done: false,
                  error: null,
                }))
              }
              className={
                existingNormedLines.length > 0
                  ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 hover:bg-emerald-500/20 dark:text-emerald-300'
                  : undefined
              }
              title={t('boq.auto_norm_hint', {
                defaultValue:
                  'Автоматично прикачи най-добрата УСН норма / спечелен анализ (≥80%) на всички редове без норма и по избор приведи анализите към цените от КСС. Базата норми не се променя.',
              })}
            >
              <Wand2 size={14} className="mr-1" />
              {t('boq.auto_norm_btn', { defaultValue: 'Авто-нормирай КСС' })}
              {existingNormedLines.length > 0 && (
                <span className="ml-1.5 inline-flex items-center rounded-full bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-bold text-emerald-700 dark:text-emerald-300 tabular-nums">
                  {existingNormedLines.length}
                </span>
              )}
            </Button>
            <Button
              variant="secondary"
              size="sm"
              data-testid="boq-eop-tender-package-btn"
              onClick={() =>
                setEopModal((s) => ({
                  ...s,
                  open: true,
                  error: null,
                }))
              }
              className="border-oe-blue/40 bg-oe-blue/10 text-oe-blue hover:bg-oe-blue/20 dark:text-blue-300"
              title="Въведи ЕОП Тръжен ID (напр. T610421), извлечи правилата от документацията и генерирай 5-те файла за подаване по ЗОП (КСС, Анализи, Линеен график, Работна ръка, Механизация)"
            >
              <FileSpreadsheet size={14} className="mr-1" />
              Тръжен пакет (ЕОП)
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setCompareOpen(true)}
              title={t('boq.compare_btn_hint', {
                defaultValue: 'Compare this estimate against another BOQ',
              })}
            >
              <GitCompare size={14} className="mr-1" />
              {t('boq.compare_btn', { defaultValue: 'Compare' })}
            </Button>
            <Button variant="secondary" size="sm" onClick={handleCreateRevision} disabled={createRevisionMutation.isPending}>
              <Copy size={14} className="mr-1" />
              {t('boq.create_revision', { defaultValue: 'Create Revision' })}
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setScenarioOpen(true)}
              title={t('boq.scenario_btn_hint', {
                defaultValue: 'Clone this estimate into a what-if scenario and adjust it freely',
              })}
            >
              <FlaskConical size={14} className="mr-1" />
              {t('boq.scenario_btn', { defaultValue: 'What-if' })}
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={handleJumpToMarkups}
              title={t('boq.markups_btn_hint', {
                defaultValue: 'Overhead, profit, tax and contingency (OH&P)',
              })}
            >
              <Percent size={14} className="mr-1" />
              {t('boq.markups_btn', { defaultValue: 'Markups' })}
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setTenderOpen(true)}
              title={t('boq.tender_btn_hint', {
                defaultValue: 'Create a tender package from this estimate',
              })}
            >
              <Send size={14} className="mr-1" />
              {t('boq.tender_btn', { defaultValue: 'To tender' })}
            </Button>
            <BOQOutline positions={boq.positions} onJump={handleOutlineJump} />
            {/* Per-module Tour CTA — launches the BOQ-specific guided tour
                via the registered TOUR_REGISTRY entry, independent of any
                global / first-login tour state. The Guide button sits in the
                same cluster: Tour walks the live UI, Guide explains the
                concepts and the data-entry flow. Its closing CTA opens the
                Add position flow. */}
            <ModuleHelpButton tourId="boq" />
            <ModuleGuideButton
              content={boqGuide}
              onCta={() => handleAddPosition()}
            />
          </div>
        </div>

        {boq.is_locked && (
          <div
            role="status"
            data-testid="boq-locked-banner"
            className="mb-3 flex flex-wrap items-center gap-3 rounded-xl border border-amber-300 bg-amber-50 px-4 py-3
                       text-amber-900 dark:border-amber-700/60 dark:bg-amber-950/40 dark:text-amber-100"
          >
            <Lock size={16} className="shrink-0" />
            <div className="min-w-0 flex-1">
              <p className="text-sm font-semibold">
                {t('boq.locked_banner_title', { defaultValue: 'This estimate is locked' })}
              </p>
              <p className="text-xs">
                {t('boq.locked_banner_body', {
                  defaultValue:
                    'Positions cannot be added, edited or deleted. Create a revision to change it, or ask a manager to unlock it.',
                })}
              </p>
            </div>
            <Button
              variant="secondary"
              size="sm"
              onClick={handleCreateRevision}
              disabled={createRevisionMutation.isPending}
            >
              <Copy size={14} className="mr-1" />
              {t('boq.create_revision', { defaultValue: 'Create Revision' })}
            </Button>
          </div>
        )}

        <BOQToolbar
          readOnly={Boolean(boq.is_locked)}
          t={t}
          projectId={boq.project_id}
          boqId={boq.id}
          canUndo={canUndo}
          canRedo={canRedo}
          onUndo={handleUndo}
          onRedo={handleRedo}
          onShowVersionHistory={() => setShowVersionHistory(true)}
          onAddPosition={() => handleAddPosition()}
          onAddSection={handleAddSection}
          onOpenCostDb={() => setCostDbModalOpen(true)}
          onOpenAssembly={() => setAssemblyModalOpen(true)}
          onImportClick={() => setShowImportPreview(true)}
          isImporting={isImporting}
          importInputRef={importInputRef}
          onImportInputChange={handleImportInputChange}
          onPasteFromExcel={() => setExcelPasteOpen(true)}
          onExport={handleExport}
          onCarbonFootprint={() =>
            navigate(
              `/sustainability?project_id=${boq.project_id}&boq_id=${boq.id}`,
            )
          }
          onValidate={handleValidate}
          isValidating={isValidating}
          lastValidationScore={lastValidationScore}
          onRecalculate={handleRecalculate}
          isRecalculating={isRecalculating}
          isCheckingAnomalies={isCheckingAnomalies}
          aiChatOpen={aiChatOpen}
          onToggleAiChat={() => {
            setAiChatOpen((prev) => !prev);
            if (!aiChatOpen) { setCostFinderOpen(false); setSmartPanelOpen(false); }
          }}
          costFinderOpen={costFinderOpen}
          onToggleCostFinder={() => {
            setCostFinderOpen((prev) => !prev);
            if (!costFinderOpen) { setAiChatOpen(false); setSmartPanelOpen(false); }
          }}
          smartPanelOpen={smartPanelOpen}
          onToggleSmartPanel={() => {
            setSmartPanelOpen((prev) => !prev);
            if (!smartPanelOpen) { setAiChatOpen(false); setCostFinderOpen(false); }
          }}
          onCheckAnomalies={handleCheckAnomalies}
          onCancelAnomalies={isCheckingAnomalies ? handleCancelAnomalies : undefined}
          anomalyCount={anomalyMap.size}
          onAcceptAllAnomalies={anomalyMap.size > 0 ? handleAcceptAllAnomalies : undefined}
          onManageColumns={() => setCustomColumnsOpen(true)}
          customColumnCount={boqCustomColumns.length}
          resourceSplitMode={resourceSplitMode}
          onCycleResourceSplit={cycleResourceSplit}
          onManageVariables={() => setVariablesOpen(true)}
          onRenumber={handleRenumber}
          isRenumbering={renumberMutation.isPending}
          hasPositions={hasPositions}
          qualityScoreRing={<QualityScoreRing score={qualityBreakdown.score} breakdown={qualityBreakdown} t={t} />}
          onShowShortcuts={() => setShowShortcuts(true)}
          onToggleCollapseAll={handleToggleAllSections}
          allSectionsCollapsed={allSectionsCollapsed}
          onToggleAllResources={handleToggleAllResources}
          resourcesAllExpanded={resourcesAllExpanded}
          expandableResourceCount={resourceExpansion.expandable}
          summary={hasPositions ? {
            sectionCount: miniSummaryStats.sectionCount,
            positionCount: miniSummaryStats.positionCount,
            errorCount: miniSummaryStats.errorCount,
            warningCount: miniSummaryStats.warningCount,
            currencySymbol,
            currencyCode,
            fxRates,
            displayCurrency,
            onChangeDisplayCurrency: setDisplayCurrency,
            grandTotalDisplay,
            displaySymbol,
            displayRate: displayCurrencyMeta?.rate ?? null,
          } : null}
        />
      </div>

      {/* ── Tips panel (collapsed by default, compact) ──────────────── */}
      {tips.length > 0 && !hasPositions && (
        <div className="mb-3">
          <TipsPanel tips={tips} t={t} />
        </div>
      )}

      {/* ── BOQ Table (AG Grid) ───────────────────────────────────────── */}
      {/* Mini-summary bar (sections/positions/errors/warnings + Grand Total +
          Display-in selector) was merged into BOQToolbar above so the toolbar
          reads as a single visual band on wide screens. The toolbar's
          flex-wrap still lets it spill onto a second row on narrow viewports
          gracefully — but the source of truth lives in one place now. */}
      {hasPositions && (
        <CorpusMatchBanner
          boqId={boq.id}
          projectId={boq.project_id}
          disabled={Boolean(boq.is_locked)}
          selectedPositionIds={selectedPositionIds}
          unconfirmedCount={unconfirmedCorpusCount}
          onSelectionConsumed={() => setSelectedPositionIds([])}
          onMatchFinished={() => setNoPriceAlarm(true)}
        />
      )}
      {hasPositions ? (
        // `min-w-0` prevents the BOQ grid from forcing this column wider
        // than the viewport when many custom columns are added — the grid
        // keeps its own internal horizontal scrollbar, which is what the
        // user expects (toolbar and headers stay aligned with the page).
        <div className="mb-2 min-w-0" data-testid="boq-grid">
        <BOQFilterBar
          search={boqSearch}
          onSearch={setBoqSearch}
          filter={boqFilter}
          onFilter={(f) => {
            setBoqFilter(f);
            if (f === 'no_price') setNoPriceAlarm(false);
          }}
          shown={filteredLeafCount}
          total={totalLeafCount}
          active={filterActive}
          alarmNoPrice={noPriceAlarm && unpricedLeafCount > 0}
          onClear={() => {
            setBoqSearch('');
            setBoqFilter('all');
          }}
        />
        <BOQGrid
          ref={boqGridRef}
          positions={filteredGridPositions}
          onUpdatePosition={trackedUpdate}
          onDeletePosition={trackedDelete}
          onAddPosition={handleAddPosition}
          readOnly={Boolean(boq.is_locked)}
          onSelectSuggestion={handleGridSelectSuggestion}
          onSaveToDatabase={handleGridSaveToDatabase}
          onAddComment={handleAddComment}
          onFormulaApplied={handleGridFormulaApplied}
          onReorderPositions={handleReorderPositions}
          onReorderSections={handleReorderSections}
          onDeleteSection={handleDeleteSection}
          collapsedSections={effectiveCollapsedSections}
          onToggleSection={toggleSection}
          // `positions` here is the FILTERED set, so the toggle counts and acts
          // on what the user can actually see - searching down to eight rows and
          // hitting "show resources" opens those eight, not the whole BOQ.
          onResourceExpansionChange={setResourceExpansion}
          highlightPositionId={newPositionId ?? bimScrollTargetId ?? urlHighlightId ?? highlightPositionId ?? undefined}
          currencySymbol={currencySymbol}
          currencyCode={currencyCode}
          fxRates={fxRates}
          onUpsertProjectFxRate={handleUpsertProjectFxRate}
          displayCurrency={gridDisplayCurrency}
          sectionTotalBasis={directCost}
          onOpenFxRateSettings={boq?.project_id ? handleOpenFxRateSettings : undefined}
          locale={locale}
          footerRows={boqFooterRows}
          onSelectionChanged={handleSelectionChanged}
          onActiveRowChange={handleActiveRowChange}
          activePositionId={activePositionId}
          onAiPriceLookup={handleAiPriceLookup}
          onRemoveResource={handleRemoveResource}
          onUpdateResource={handleUpdateResource}
          onUpdateResourceFields={handleUpdateResourceFields}
          onUpdateResourceCustomField={handleUpdateResourceCustomField}
          onSaveResourceToCatalog={handleSaveResourceToCatalog}
          onSaveVariantHeaderToCatalog={handleSaveVariantHeaderToCatalog}
          onRepickResourceVariant={handleRepickResourceVariant}
          onOpenCostDbForPosition={handleOpenCostDbForPosition}
          onOpenCostDbForResource={handleOpenCostDbForResource}
          onOpenCatalogForPosition={handleOpenCatalogForPosition}
          onOpenAICopilot={handleOpenAICopilot}
          onPriceAnalysis={setPriceAnalysisPositionId}
          onCandidates={setCandidatesPositionId}
          onShowPositionActuals={setActualsPositionId}
          onShowMeasurement={setMeasurementPositionId}
          classificationStandard={project?.classification_standard}
          onTraceLine={variationRequestId ? setTracePositionId : undefined}
          variationTraces={variationTraceBadges}
          variationUntracedBadge={variationUntracedBadge}
          aiCopilotPositionId={aiCopilotOpen ? aiCopilotPositionId : null}
          renderInlineCopilot={renderInlineCopilot}
          onAddManualResource={handleAddManualResource}
          onLookupResourceByCode={handleLookupResourceByCode}
          onDuplicatePosition={handleDuplicatePosition}
          onReuseCode={handleReuseCode}
          onAddChildPosition={handleAddChildPosition}
          onAddSubSection={handleAddSubSection}
          maxNestingDepth={maxNestingDepth}
          onShowLinks={handleShowLinks}
          onUnlinkPosition={handleUnlinkPosition}
          onModelLink={handleModelLink}
          onSuggestRate={handleSuggestRate}
          onClassify={handleClassify}
          onCheckAnomalies={handleCheckAnomalies}
          anomalyMap={anomalyMap}
          onApplyAnomalySuggestion={handleApplyAnomalySuggestion}
          onSaveAsAssembly={handleSaveAsAssembly}
          onSaveQuantityAsVariable={handleSaveQuantityAsVariable}
          customColumns={boqCustomColumns}
          showResourceSplit={showResourceSplit}
          showResourceSplitPill={showResourceSplitPill}
          boqVariables={boqVariables}
          bimModelId={bimModelId}
          onHighlightBIMElements={handleHighlightBIMElements}
        /></div>
      ) : boq.is_locked ? null : (
        <div className="rounded-xl border border-border-light bg-surface-elevated shadow-xs overflow-hidden p-8">
          <EmptyBOQOnboarding
            onAddSection={handleAddSection}
            onAddPosition={() => handleAddPosition()}
            hasMarkups={markups.length > 0}
            sectionCount={grouped.sections.length}
            positionCount={0}
            t={t}
          />
        </div>
      )}

      {/* The per-position AI copilot renders inline as a full-width row
          directly under its position inside the grid (renderInlineCopilot +
          BOQGrid aiCopilotPositionId), not as a dock under the grid. */}

      {/* ── Price Review Panel (shown after Price Check) ────────────── */}
      {anomalyMap.size > 0 && (
        <PriceReviewPanel
          anomalyMap={anomalyMap}
          positions={positions}
          currencyCode={currencyCode}
          locale={locale}
          onApply={handleApplyAnomalySuggestion}
          onIgnore={handleIgnoreAnomaly}
          onApplyAll={handleAcceptAllAnomalies}
          onDismiss={handleDismissAnomalies}
        />
      )}

      {/* ── Markup Management Panel ──────────────────────────────────── */}
      {boqId && (
        <div data-testid="boq-markup-panel">
          <MarkupPanel
            boqId={boqId}
            markups={markups}
            directCost={directCost}
            currencySymbol={currencySymbol}
            currencyCode={currencyCode}
            locale={locale}
            fmt={fmt}
            openSignal={markupOpenSignal}
          />
        </div>
      )}

      {/* ── Cost per m2 benchmark strip ──────────────────────────────────
          Self-hides when the BOQ has no $GFA variable to divide by. */}
      {boqId && hasPositions && (
        <CostPerAreaBenchmark
          directCost={directCost}
          currencyCode={currencyCode}
          grossFloorArea={grossFloorArea}
          locale={locale}
        />
      )}

      {/* ── Resource Summary ──────────────────────────────────────────── */}
      {boqId && hasPositions && <div className="mt-6" data-testid="boq-resource-summary"><ResourceSummary boqId={boqId} locale={locale} currency={currencyCode} /></div>}

      {/* ── Cost Breakdown Panel ─────────────────────────────────────── */}
      {boqId && hasPositions && <div className="mt-6"><CostBreakdownPanel boqId={boqId} locale={locale} /></div>}

      {/* ── AACE Estimate Classification ──────────────────────────────── */}
      {/* Mounted after the deferred warm-up so its request stays out of the
          first-paint burst; the strip appears a moment later below the fold. */}
      {boqId && hasPositions && deferredReady && <div className="mt-6"><EstimateClassification boqId={boqId} /></div>}

      {/* ── Sensitivity Analysis (Tornado Chart) ──────────────────────── */}
      {boqId && hasPositions && (positions?.some((p) => p.unit_rate > 0) ?? false) && (
        <div className="mt-6"><SensitivityChart boqId={boqId} locale={locale} /></div>
      )}

      {/* ── Monte Carlo Cost Risk ─────────────────────────────────────── */}
      {boqId && hasPositions && (positions?.some((p) => p.unit_rate > 0) ?? false) && (
        <div className="mt-6"><CostRiskPanel boqId={boqId} locale={locale} /></div>
      )}

      {/* ── Activity Log Panel ────────────────────────────────────────── */}
      <ActivityPanel
        activities={activities}
        isOpen={activityOpen}
        onToggle={() => setActivityOpen((prev) => !prev)}
        t={t}
      />

      {/* ── AI Chat Panel ──────────────────────────────────────────────── */}
      <AIChatPanel
        boqId={boqId!}
        context={aiChatContext}
        isOpen={aiChatOpen}
        onClose={() => setAiChatOpen(false)}
        onAddPositions={handleAIAddPositions}
      />

      {/* ── AI Cost Finder Panel ───────────────────────────────────── */}
      <AICostFinderPanel
        boqId={boqId!}
        isOpen={costFinderOpen}
        onClose={() => setCostFinderOpen(false)}
        selectedPosition={selectedPosition}
        onAddPosition={handleCostFinderAddPosition}
        onApplyRate={handleCostFinderApplyRate}
        projectRegion={project?.region}
        currencyCode={currencyCode}
        locale={locale}
      />

      {/* ── AI Smart Panel ───────────────────────────────────────── */}
      <AISmartPanel
        boqId={boqId!}
        isOpen={smartPanelOpen}
        onClose={() => setSmartPanelOpen(false)}
        selectedPosition={selectedPosition}
        allPositions={boq?.positions ?? []}
        onUpdatePosition={(posId, data) => {
          updateMutation.mutate({ id: posId, data });
          addToast({
            type: 'success',
            title: t('boq.ai_applied', { defaultValue: 'AI Suggestion Applied' }),
          });
        }}
        onAddPosition={handleCostFinderAddPosition}
        currencyCode={currencyCode}
        locale={locale}
        projectRegion={project?.region}
      />

      {/* ── Cost Database Search Modal ──────────────────────────────── */}
      {costDbModalOpen && boqId && (
        <CostDatabaseSearchModal
          boqId={boqId}
          contextPosition={(() => {
            const pos = costDbForPositionId
              ? boq?.positions.find((p) => p.id === costDbForPositionId)
              : undefined;
            if (!pos) return null;
            const cm = (pos.metadata?.cost_match ?? null) as {
              cost_item_id?: string | null;
              code?: string | null;
              decided_code?: string | null;
              state?: string | null;
            } | null;
            return {
              description: pos.description ?? '',
              unit: pos.unit ?? '',
              costMatch: cm,
            };
          })()}
          onClose={() => {
            setCostDbModalOpen(false);
            setCostDbForPositionId(null);
          }}
          onAdded={() => {
            // The picker stays open after a batch — it is a workspace
            // (search → tick → add → search again), not a one-shot dialog.
            // The modal clears its own selection; Esc / X / Cancel close it.
            invalidateAll();
            addToast({ type: 'success', title: t('boq.positions_added', { defaultValue: 'Positions added from cost database' }) });
          }}
          onSelectForResources={costDbForPositionId ? (item, picked) => {
            handleCostDbAddResource({
              id: item.id,
              code: item.code,
              description: item.description,
              unit: item.unit,
              rate: item.rate,
              // Forward the catalog currency so the resource entry keeps
              // its native currency (the picker + repick endpoint then
              // honour it instead of silently coercing to the BOQ base).
              currency: item.currency,
              classification: item.classification || {},
              components: (item.components || []).map((c) => {
                // Forward per-component variant catalog (v2.6.30+).
                // Backend stamps ``available_variants`` /
                // ``available_variant_stats`` on each abstract-resource
                // component slot — see ``costs/router.py`` `_extract_components`.
                const av = c.available_variants;
                const avs = c.available_variant_stats;
                return {
                  name: c.name,
                  code: c.code,
                  unit: c.unit,
                  quantity: c.quantity,
                  unit_rate: c.unit_rate,
                  cost: c.cost,
                  type: c.type,
                  ...(Array.isArray(av) && av.length >= 2
                    ? { available_variants: av }
                    : {}),
                  ...(avs != null ? { available_variant_stats: avs } : {}),
                };
              }),
              // v2.6.26+: forward the variant catalog so the resource entry
              // can cache ``available_variants`` for later re-pick.
              metadata_: item.metadata_,
            }, picked);
          } : undefined}
        />
      )}

      {/* ── Assembly Picker Modal ──────────────────────────────────── */}
      {assemblyModalOpen && boqId && (
        <AssemblyPickerModal
          boqId={boqId}
          onClose={() => setAssemblyModalOpen(false)}
          onApplied={() => {
            setAssemblyModalOpen(false);
            invalidateAll();
            addToast({ type: 'success', title: t('boq.toasts.assembly_applied', { defaultValue: 'Assembly applied to BOQ' }) });
          }}
        />
      )}

      {/* ── Catalog Picker Modal ─────────────────────────────────────── */}
      <CatalogPickerModal
        open={catalogPickerOpen}
        onClose={() => {
          setCatalogPickerOpen(false);
          setCatalogForPositionId(null);
        }}
        onSelect={handleCatalogSelect}
      />

      {/* ── Quick Add FAB ─────────────────────────────────────────────── */}
      {!boq.is_locked && (
        <QuickAddFAB
          onAddPosition={() => handleAddPosition()}
          onAddSection={handleAddSection}
          onImportFromCosts={() => setCostDbModalOpen(true)}
          sidePanelOpen={aiChatOpen || costFinderOpen || smartPanelOpen}
          t={t}
        />
      )}

      {/* ── Batch Action Bar ──────────────────────────────────────── */}
      {!boq.is_locked && (
        <BatchActionBar
          selectedIds={selectedPositionIds}
          onBatchDelete={handleBatchDelete}
          onBatchChangeUnit={handleBatchChangeUnit}
          onClearSelection={handleClearSelection}
          onBatchFactor={handleBatchFactor}
          onBatchSetClassification={handleBatchSetClassification}
          onBatchFindReplace={handleBatchFindReplace}
          onBatchSetValue={handleBatchSetValue}
          onBatchAIFindPrice={handleBatchAIFindPrice}
          onBatchSaveAsAssembly={handleBatchSaveAsAssembly}
          onBatchPriceAnalysis={(ids) =>
            ids[0] && setPriceAnalysisPositionId(ids[0])
          }
        />
      )}

      {/* ── Bulk AI price search progress ─────────────────────────── */}
      {aiBulk && (
        <div className="fixed bottom-6 left-1/2 -translate-x-1/2 z-40" role="status" aria-live="polite">
          <div className="flex items-center gap-3 rounded-2xl border border-border-light bg-surface-elevated shadow-xl px-5 py-3">
            <Loader2 size={15} className="animate-spin text-violet-600" />
            <span className="text-sm font-medium text-content-primary tabular-nums whitespace-nowrap">
              {t('boq.batch_ai_progress', {
                defaultValue: 'AI price search: {{done}} of {{total}}',
                done: aiBulk.done,
                total: aiBulk.total,
              })}
              {aiBulk.proposals > 0 && (
                <span className="text-content-tertiary">
                  {' · '}
                  {t('boq.batch_ai_proposals', {
                    defaultValue: '{{count}} proposals',
                    count: aiBulk.proposals,
                  })}
                </span>
              )}
            </span>
            <button
              type="button"
              onClick={() => {
                aiBulkCancelRef.current = true;
              }}
              aria-label={t('common.cancel', { defaultValue: 'Cancel' })}
              className="flex h-7 w-7 items-center justify-center rounded-md text-content-tertiary hover:text-red-600 dark:hover:text-red-400 hover:bg-red-100 dark:hover:bg-red-900/30 transition-colors"
            >
              <X size={14} />
            </button>
          </div>
        </div>
      )}

      {/* ── Pending AI proposals: reopen the aggregate review ─────────── */}
      {!aiBulk && !aiReviewEntries && pendingAiEntries.length > 0 && (
        <div className="fixed bottom-6 left-1/2 -translate-x-1/2 z-40">
          <button
            type="button"
            onClick={() => setAiReviewEntries(pendingAiEntries)}
            className="flex items-center gap-2 rounded-2xl border border-violet-300 dark:border-violet-800 bg-surface-elevated shadow-xl px-5 py-3 text-sm font-medium text-content-primary hover:border-violet-500 transition-colors"
            data-testid="bulk-ai-pending-reopen"
          >
            <Sparkles size={15} className="text-violet-600" />
            {t('boq.batch_ai_pending_reopen', {
              defaultValue: 'AI price suggestions awaiting review ({{count}})',
              count: pendingAiEntries.reduce(
                (s, e) => s + e.actions.filter((a) => a.status === 'needs_review').length,
                0,
              ),
            })}
          </button>
        </div>
      )}

      {/* ── Bulk AI proposals: aggregate review across all found lines ── */}
      {aiReviewEntries && (
        <BulkAIReviewDrawer
          entries={aiReviewEntries}
          onReviewApplied={handleCopilotReviewApplied}
          onClose={() => setAiReviewEntries(null)}
        />
      )}

      {/* ── Export Quality Warning Dialog ──────────────────────────── */}
      {exportWarning && (
        <ExportWarningDialog
          exportWarning={exportWarning}
          onCancel={() => setExportWarning(null)}
          onConfirm={(fmt) => {
            setExportWarning(null);
            doExport(fmt);
          }}
          t={t}
        />
      )}

      {/* ── Update Rates Confirmation Dialog ────────────────────────── */}
      {showRecalcConfirm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-lg animate-fade-in" onClick={() => setShowRecalcConfirm(false)}>
          <div role="dialog" aria-modal="true" aria-labelledby="boq-recalc-confirm-title" className="w-full max-w-md mx-4 rounded-2xl bg-surface-primary shadow-2xl border border-border-light overflow-hidden animate-scale-in" onClick={(e) => e.stopPropagation()}>
            <div className="px-6 py-5">
              <div className="flex items-center gap-3 mb-3">
                <div className="h-10 w-10 rounded-xl bg-blue-50 dark:bg-blue-950/30 flex items-center justify-center">
                  <Database size={20} className="text-oe-blue" />
                </div>
                <div>
                  <h3 id="boq-recalc-confirm-title" className="text-base font-semibold">{t('boq.recalc_confirm_title', { defaultValue: 'Update Unit Rates' })}</h3>
                  <p className="text-xs text-content-secondary">{t('boq.recalc_confirm_subtitle', { defaultValue: 'Match positions to cost database' })}</p>
                </div>
              </div>
              <div className="space-y-2 text-sm text-content-secondary">
                <p>{t('boq.recalc_confirm_step1', { defaultValue: '1. Search cost database for matching items by description' })}</p>
                <p>{t('boq.recalc_confirm_step2', { defaultValue: '2. Attach resource breakdowns (materials, labor, equipment)' })}</p>
                <p>{t('boq.recalc_confirm_step3', { defaultValue: '3. Recalculate unit rates from resource components' })}</p>
              </div>
              <div className="mt-3 rounded-lg bg-amber-50 dark:bg-amber-950/20 border border-amber-200/50 dark:border-amber-800/30 px-3 py-2">
                <p className="text-xs text-amber-700 dark:text-amber-300">
                  {t('boq.recalc_confirm_warning', { defaultValue: 'Positions with manual rates that have no match in the cost database will not be changed.' })}
                </p>
              </div>
            </div>
            <div className="flex items-center justify-end gap-2 px-6 py-4 border-t border-border-light bg-surface-secondary/30">
              <Button variant="ghost" size="sm" onClick={() => setShowRecalcConfirm(false)}>
                {t('common.cancel', { defaultValue: 'Cancel' })}
              </Button>
              <Button variant="primary" size="sm" onClick={doRecalculate} loading={isRecalculating}>
                {t('boq.recalc_confirm_button', { defaultValue: 'Update Rates' })}
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* ── GAEB Export Preview Dialog ─────────────────────────────── */}
      {gaebPreviewOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/40"
          onClick={() => setGaebPreviewOpen(false)}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="boq-gaeb-export-title"
            className="bg-surface-elevated rounded-xl border border-border-light shadow-lg w-[420px] p-6 animate-scale-in"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-4">
              <h3 id="boq-gaeb-export-title" className="text-sm font-semibold text-content-primary">
                {t('boq.gaeb_export_title', { defaultValue: 'Export GAEB XML (X83)' })}
              </h3>
              <button
                onClick={() => setGaebPreviewOpen(false)}
                className="p-1 rounded-lg text-content-tertiary hover:bg-surface-secondary transition-colors"
                aria-label={t('common.close', { defaultValue: 'Close' })}
              >
                <X size={16} />
              </button>
            </div>

            <p className="text-xs text-content-secondary leading-relaxed mb-4">
              {t('boq.gaeb_export_desc', {
                defaultValue:
                  'This will export your BOQ as GAEB XML 3.3 format, compatible with standard tender workflows.',
              })}
            </p>

            <div className="rounded-lg bg-surface-secondary p-3 mb-5 space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <span className="text-content-tertiary">
                  {t('boq.gaeb_positions', { defaultValue: 'Positions' })}
                </span>
                <span className="font-medium text-content-primary">
                  {/* Counts what the GAEB file will actually contain, so this
                      preview cannot promise a position the export then drops. */}
                  {exportablePositions(positions).filter((p) => !isSection(p)).length}
                </span>
              </div>
              <div className="flex items-center justify-between text-xs">
                <span className="text-content-tertiary">
                  {t('boq.gaeb_grand_total', { defaultValue: 'Grand Total' })}
                </span>
                <span className="font-medium text-content-primary">
                  {fmt.format(grossTotal)} {currencySymbol}
                </span>
              </div>
            </div>

            <div className="flex justify-end gap-2">
              <Button variant="ghost" size="sm" onClick={() => setGaebPreviewOpen(false)}>
                {t('common.cancel', { defaultValue: 'Cancel' })}
              </Button>
              <Button variant="primary" size="sm" onClick={confirmGaebExport}>
                {t('boq.export', { defaultValue: 'Export' })}
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* ── Version History Drawer ──────────────────────────────────── */}
      {boqId && (
        <VersionHistoryDrawer
          boqId={boqId}
          isOpen={showVersionHistory}
          onClose={() => setShowVersionHistory(false)}
        />
      )}

      {/* ── Feature 1: Model link panel (per-position binding) ───────── */}
      {modelLinkFor && boq?.project_id && (
        <ModelLinkPanel
          positionId={modelLinkFor.id}
          positionOrdinal={modelLinkFor.ordinal}
          projectId={boq.project_id}
          onClose={() => setModelLinkFor(null)}
        />
      )}

      {/* ── Feature 1: Model quantity review (BOQ-wide refresh/apply) ── */}
      {boqId && (
        <ModelLinkReviewPanel
          boqId={boqId}
          locale={locale}
          isOpen={modelReviewOpen}
          onClose={() => setModelReviewOpen(false)}
          onApplied={() => invalidateAll()}
        />
      )}

      {/* ── Feature 2: Estimate baseline / line-level compare ───────── */}
      {boqId && boq?.project_id && (
        <BOQCompareDrawer
          boqId={boqId}
          projectId={boq.project_id}
          isOpen={compareOpen}
          onClose={() => setCompareOpen(false)}
          parentEstimateId={boq.parent_estimate_id}
        />
      )}

      {/* ── What-if scenario dialog ───────────────────────────────── */}
      {boqId && (
        <ScenarioDialog
          boqId={boqId}
          baseName={boq?.name ?? ''}
          isOpen={scenarioOpen}
          onClose={() => setScenarioOpen(false)}
          onCreated={handleScenarioCreated}
        />
      )}

      {/* ── Send to tender dialog ─────────────────────────────────── */}
      {boqId && boq?.project_id && (
        <SendToTenderDialog
          boqId={boqId}
          projectId={boq.project_id}
          baseName={boq?.name ?? ''}
          sectionIds={selectedSectionIds}
          scopeRows={tenderScopeRows}
          isOpen={tenderOpen}
          onClose={() => setTenderOpen(false)}
          onCreated={handleTenderCreated}
        />
      )}

      {/* ── Excel Paste Modal ─────────────────────────────────────── */}
      <ExcelPasteModal
        open={excelPasteOpen}
        onClose={() => setExcelPasteOpen(false)}
        onImport={handleExcelPaste}
        loading={isExcelPasteImporting}
      />

      {/* ── Custom Columns Manager ────────────────────────────────── */}
      {boqId && (
        <CustomColumnsDialog
          open={customColumnsOpen}
          onClose={() => setCustomColumnsOpen(false)}
          boqId={boqId}
          positions={boq?.positions}
          variables={boqVariables}
        />
      )}

      {/* ── BOQ Variables Manager ($GFA, $LABOR_RATE, …) ────────────── */}
      {boqId && (
        <BOQVariablesDialog
          open={variablesOpen}
          onClose={() => { setVariablesOpen(false); setVariableSeed(null); }}
          boqId={boqId}
          seed={variableSeed}
        />
      )}

      {/* ── Renumber Dialog (multi-scheme picker with live preview) ── */}
      <RenumberDialog
        open={renumberDialogOpen}
        onClose={() => setRenumberDialogOpen(false)}
        onApply={handleRenumberApply}
        isApplying={renumberMutation.isPending}
        samplePositions={(boq?.positions ?? []).slice(0, 30).map((p) => ({
          ordinal: p.ordinal ?? '',
          description: p.description ?? '',
          unit: p.unit ?? '',
          parent_id: p.parent_id ?? null,
        }))}
      />

      {/* ── Linked Positions Modal (Issue #127) ───────────────────── */}
      {linksModalFor && (
        <LinkedPositionsModal
          positionId={linksModalFor.id}
          positionOrdinal={linksModalFor.ordinal}
          locale={locale}
          currencyCode={currencyCode}
          onClose={() => setLinksModalFor(null)}
          onUnlink={handleUnlinkPosition}
          unlinking={unlinkMutation.isPending}
        />
      )}

      {/* ── Rate propagation ask: identical unpriced lines ──────────── */}
      {propagatePrompt && (
        <PropagateRateModal
          data={propagatePrompt.data}
          rate={propagatePrompt.rate}
          currencyCode={currencyCode}
          onClose={() => setPropagatePrompt(null)}
        />
      )}

      {/* ── Section Name Modal ────────────────────────────────────── */}
      {showSectionModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40" onClick={() => setShowSectionModal(false)}>
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="boq-add-section-title"
            className="bg-surface-elevated rounded-xl border border-border-light shadow-lg w-96 p-5 animate-scale-in"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 id="boq-add-section-title" className="text-sm font-semibold text-content-primary mb-3">
              {t('boq.add_section', { defaultValue: 'Add Section' })}
            </h3>
            {/* Issue #407 — this dialog is not inside a <form>, so an input with
                no name and no id gets grouped page-wide by the browser's autofill
                heuristics and was offering saved payment data over a chapter name.
                A stable name/id plus an accessible name identify the field, which
                is what actually defeats the heuristic; `autoComplete="off"` alone
                is routinely overridden on fields the browser thinks are payment
                or address fields. */}
            <input
              type="text"
              id="boq-section-name"
              name="boq-section-name"
              autoComplete="off"
              aria-label={t('boq.section_name_prompt', { defaultValue: 'Enter section name:' })}
              value={sectionNameInput}
              onChange={(e) => setSectionNameInput(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') handleConfirmAddSection(); }}
              className="w-full rounded-lg border border-border-light bg-surface-primary px-3 py-2 text-sm text-content-primary placeholder:text-content-tertiary focus:outline-none focus:ring-2 focus:ring-oe-blue/30 focus:border-oe-blue"
              placeholder={t('boq.section_name_placeholder', { defaultValue: 'e.g. Structural Works, MEP, Finishes...' })}
              autoFocus
            />
            {/* Issue #136 — explicit parent picker so a sub-section at any
                level (up to the {{max}} cap) can be created right here,
                without hunting for the row right-click menu. */}
            <label className="block text-[11px] font-medium text-content-secondary mt-3 mb-1">
              {t('boq.section_parent', { defaultValue: 'Parent section' })}
              <span className="text-content-tertiary font-normal ml-1">
                ({t('common.optional', { defaultValue: 'optional' })})
              </span>
            </label>
            <select
              value={sectionParentInput}
              onChange={(e) => setSectionParentInput(e.target.value)}
              className="w-full rounded-lg border border-border-light bg-surface-primary px-3 py-2 text-sm text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue/30 focus:border-oe-blue"
            >
              <option value="">
                {t('boq.section_parent_top', { defaultValue: '- Top level (no parent) -' })}
              </option>
              {sectionParentChoices.map((c) => (
                <option key={c.id} value={c.id} disabled={c.disabled}>
                  {c.label}
                  {c.disabled
                    ? ` · ${t('boq.section_parent_max', { defaultValue: 'max depth' })}`
                    : ''}
                </option>
              ))}
            </select>
            <p className="text-[11px] text-content-tertiary mt-1">
              {t('boq.section_parent_hint', {
                defaultValue:
                  'Leave empty for a top-level section, or pick a parent to nest it (up to {{max}} levels).',
                max: maxNestingDepth,
              })}
            </p>
            <div className="flex justify-end gap-2 mt-3">
              <button
                onClick={() => setShowSectionModal(false)}
                className="px-3 py-1.5 text-xs font-medium rounded-lg text-content-secondary hover:bg-surface-secondary transition-colors"
              >
                {t('common.cancel', { defaultValue: 'Cancel' })}
              </button>
              <button
                onClick={handleConfirmAddSection}
                className="px-3 py-1.5 text-xs font-medium rounded-lg bg-oe-blue text-white hover:bg-oe-blue-hover transition-colors"
              >
                {t('common.add', { defaultValue: 'Add' })}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* ── Price Analysis Drawer ───────────────────────────────────── */}
      {/* ── Candidates hub ("Кандидати" beacon on unpriced rows) ─── */}
      {candidatesPositionId && (() => {
        const pos = boq?.positions.find((p) => p.id === candidatesPositionId);
        if (!pos) return null;
        return (
          <CandidatesDrawer
            positionId={candidatesPositionId}
            positionOrdinal={pos.ordinal ?? ''}
            positionDescription={pos.description ?? ''}
            positionUnit={pos.unit ?? ''}
            positionRate={pos.unit_rate}
            positionCurrency={currencyCode}
            suggestion={
              (pos.metadata as Record<string, unknown> | undefined)
                ?.price_suggestion as PriceSuggestion | undefined
            }
            onClose={() => setCandidatesPositionId(null)}
            onApply={(match) => handleCandidateApply(candidatesPositionId, match)}
            onApplyAnalysis={(req) =>
              void handleCandidateApplyAnalysis(candidatesPositionId, req)
            }
            onOpenPriceAnalysis={() => setPriceAnalysisPositionId(candidatesPositionId)}
            onOpenCostDb={() => handleOpenCostDbForPosition(candidatesPositionId)}
          />
        );
      })()}

      {priceAnalysisPositionId && (() => {
        const allPos = boq?.positions ?? [];
        const pos = allPos.find((p) => p.id === priceAnalysisPositionId);
        if (!pos) return null;
        const leafPos = allPos.filter((p) => !isSection(p));
        const isPosNormed = (p: Position): boolean => {
          const md = (p.metadata ?? {}) as Record<string, unknown>;
          if (md.norm_jifwr) return true;
          const na = md.norm_analysis as Record<string, unknown> | undefined;
          if (na?.precedent || na?.jifwr) return true;
          const resList = Array.isArray(md.resources)
            ? (md.resources as Array<Record<string, unknown>>)
            : [];
          return resList.some(
            (r) => r.source === 'gaudi_norm' || r.source === 'precedent_recipe',
          );
        };
        const curIdx = leafPos.findIndex((p) => p.id === priceAnalysisPositionId);
        const prevPos = curIdx > 0 ? leafPos[curIdx - 1] : null;
        const nextPos =
          curIdx >= 0 && curIdx < leafPos.length - 1 ? leafPos[curIdx + 1] : null;
        const unnormedCount = leafPos.filter((p) => !isPosNormed(p)).length;
        let nextUnnormedPos: Position | null = null;
        if (curIdx >= 0) {
          for (let offset = 1; offset < leafPos.length; offset++) {
            const cand = leafPos[(curIdx + offset) % leafPos.length];
            if (cand && !isPosNormed(cand)) {
              nextUnnormedPos = cand;
              break;
            }
          }
        }
        const goToPos = (targetId: string) => {
          setPriceAnalysisPositionId(targetId);
          boqGridRef.current?.scrollToPosition(targetId);
        };
        const resources = (pos.metadata?.resources ?? []) as Array<Record<string, unknown>>;
        const hasRealResourceSplit =
          Array.isArray(resources) &&
          resources.length > 0 &&
          !isPriceCarrierList(resources, pos.unit_rate);
        return (
          <PriceAnalysisPanel
            positionId={priceAnalysisPositionId}
            positionOrdinal={pos.ordinal ?? ''}
            positionDescription={pos.description ?? ''}
            hasResourceSplit={hasRealResourceSplit}
            onClose={() => setPriceAnalysisPositionId(null)}
            onPrev={prevPos ? () => goToPos(prevPos.id) : undefined}
            onNext={nextPos ? () => goToPos(nextPos.id) : undefined}
            onNextUnnormed={
              nextUnnormedPos ? () => goToPos(nextUnnormedPos.id) : undefined
            }
            unnormedCount={unnormedCount}
            positionIndexLabel={
              curIdx >= 0 ? `${curIdx + 1} / ${leafPos.length}` : undefined
            }
          />
        );
      })()}

      {/* ── Авто-нормирай и приведи КСС — batch confirm dialog ──────────
          Two gates: the checkbox arms scaling (gate 1), the button click
          runs the batch (gate 2). Recipes conform to each line's own
          committed KCC price - количества and ladder %s stay identical,
          nothing in the norm library or price corpus is ever written. */}
      {autoNorm.open && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center"
          onClick={() =>
            !autoNorm.running &&
            !autoNorm.awaitingDecision &&
            !autoNorm.resolving &&
            setAutoNorm((s) => ({ ...s, open: false }))
          }
        >
          <div className="absolute inset-0 bg-black/30 backdrop-blur-[2px]" />
          <div
            role="dialog"
            aria-modal="true"
            className="relative w-full max-w-lg rounded-xl border border-border-light bg-surface-elevated p-6 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start gap-3">
              <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-oe-blue/10 text-oe-blue shrink-0">
                <Wand2 size={18} />
              </div>
              <div className="flex-1">
                <h3 className="text-base font-semibold text-content-primary">
                  {t('boq.auto_norm_title', { defaultValue: 'Авто-нормирай и приведи КСС' })}
                </h3>
                <p className="mt-1 text-sm text-content-secondary">
                  {t('boq.auto_norm_desc', {
                    defaultValue:
                      'Ще се прикрепи най-добрата УСН норма или спечелен анализ (≥80% съвпадение) към всеки ред без норма. Редове със съставни дейности или без достатъчно сигурен кандидат остават за ръчен избор.',
                  })}
                </p>
              </div>
              <button
                type="button"
                disabled={autoNorm.running || autoNorm.awaitingDecision || autoNorm.resolving}
                onClick={() => setAutoNorm((s) => ({ ...s, open: false }))}
                className="flex h-8 w-8 items-center justify-center rounded-lg text-content-tertiary hover:bg-surface-secondary disabled:opacity-40"
              >
                <X size={16} />
              </button>
            </div>

            {!autoNorm.done && !autoNorm.running && !autoNorm.awaitingDecision && (
              <div className="mt-4 space-y-4">
                {autoNorm.checkpoint?.has_checkpoint && autoNorm.checkpoint.remaining_resume > 0 && (
                  <div className="rounded-md border border-oe-blue/40 bg-oe-blue/10 px-3 py-2.5 text-xs text-content-primary space-y-1">
                    <div className="font-semibold text-oe-blue">
                      Предишно пускане беше спряно
                      {autoNorm.checkpoint.last_ordinal ? ` на ред #${autoNorm.checkpoint.last_ordinal}` : ''}
                    </div>
                    <div className="text-content-secondary tabular-nums">
                      Остават <strong>{autoNorm.checkpoint.remaining_resume}</strong> необработени реда
                      {autoNorm.checkpoint.skipped_count > 0
                        ? ` (${autoNorm.checkpoint.skipped_count} вече пропуснати ще бъдат прескочени, освен ако не сте ги редактирали).`
                        : '.'}
                    </div>
                  </div>
                )}
                {existingNormedLines.length > 0 && (
                  <div className="space-y-2">
                    <div className="flex items-center justify-between rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs font-medium text-emerald-700 dark:text-emerald-300">
                      <span>
                        Приложени/съпоставени норми в тази КСС:{' '}
                        <strong className="font-bold tabular-nums">{existingNormedLines.length}</strong> реда
                      </span>
                      <span className="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-bold uppercase">
                        А.Ц. активно
                      </span>
                    </div>
                    <div className="max-h-48 overflow-y-auto rounded-md border border-border-light bg-surface-secondary/50 divide-y divide-border-light text-xs">
                      {existingNormedLines.slice(0, 150).map((it) => (
                        <div
                          key={it.position_id}
                          onClick={() => {
                            setAutoNorm((s) => ({ ...s, open: false }));
                            setPriceAnalysisPositionId(it.position_id);
                          }}
                          className="flex items-center justify-between gap-2 px-2.5 py-1.5 hover:bg-surface-elevated cursor-pointer"
                          title="Кликни, за да отвориш анализа на цената за този ред"
                        >
                          <div className="truncate text-content-primary">
                            <span className="font-semibold text-content-secondary mr-1.5">
                              #{it.ordinal || '—'}
                            </span>
                            {it.description}
                          </div>
                          <span className="shrink-0 inline-flex items-center gap-1 rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400 border border-emerald-500/30">
                            {it.jifwr}
                            {it.norm_name ? ` · ${it.norm_name.slice(0, 28)}` : ''}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                <label className="flex items-start gap-2.5 rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2.5 text-sm cursor-pointer">
                  <input
                    type="checkbox"
                    checked={autoNorm.armScale}
                    onChange={(e) =>
                      setAutoNorm((s) => ({ ...s, armScale: e.target.checked }))
                    }
                    className="mt-0.5 rounded"
                  />
                  <span className="text-content-secondary">
                    {t('boq.auto_norm_scale_arm', {
                      defaultValue:
                        'Приведи анализите към цените от КСС — променя само анализите на тези редове; цената по КСС, нормите в базата и количествата остават непроменени',
                    })}
                  </span>
                </label>
                <div className="flex flex-wrap items-center justify-end gap-2">
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => setAutoNorm((s) => ({ ...s, open: false }))}
                  >
                    {t('common.cancel', { defaultValue: 'Отказ' })}
                  </Button>
                  {autoNorm.checkpoint?.has_checkpoint && autoNorm.checkpoint.skipped_count > 0 && (
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => void runAutoNorm(undefined, false)}
                    >
                      Провери и пропуснатите ({autoNorm.checkpoint.remaining_all})
                    </Button>
                  )}
                  <Button
                    variant="primary"
                    size="sm"
                    onClick={() => void runAutoNorm(undefined, true)}
                  >
                    <CheckCircle size={14} className="mr-1" />
                    {autoNorm.checkpoint?.has_checkpoint && autoNorm.checkpoint.remaining_resume > 0
                      ? `Продължи откъдето спря (${autoNorm.checkpoint.remaining_resume})`
                      : t('boq.auto_norm_confirm', { defaultValue: 'Потвърди и стартирай' })}
                  </Button>
                </div>
              </div>
            )}

            {autoNorm.running && (
              <div className="mt-5 space-y-2.5">
                <div className="flex items-center justify-between text-sm text-content-secondary">
                  <span className="inline-flex items-center gap-2">
                    <Loader2 size={15} className="animate-spin text-oe-blue" />
                    {autoNorm.stopping
                      ? 'Спиране след текущия ред…'
                      : t('boq.auto_norm_running', { defaultValue: 'Нормиране…' })}
                  </span>
                  {autoNorm.candidates != null && autoNorm.candidates > 0 && (
                    <span className="text-xs font-semibold tabular-nums text-content-tertiary">
                      {Math.min(100, Math.round((autoNorm.processed / autoNorm.candidates) * 100))}%
                      {' · '}
                      {autoNorm.processed}/{autoNorm.candidates}
                    </span>
                  )}
                </div>
                {autoNorm.candidates != null && autoNorm.candidates > 0 && (
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-surface-secondary">
                    <div
                      className="h-full rounded-full bg-oe-blue transition-all duration-300"
                      style={{
                        width: `${Math.min(100, Math.round((autoNorm.processed / autoNorm.candidates) * 100))}%`,
                      }}
                    />
                  </div>
                )}
                <div className="text-sm tabular-nums text-content-secondary">
                  {t('boq.auto_norm_progress', {
                    defaultValue:
                      'Обработени: {{p}} · Приложени: {{a}} · Приведени към КСС: {{s}} · Пропуснати: {{k}}',
                    p: autoNorm.processed,
                    a: autoNorm.applied,
                    s: autoNorm.scaled,
                    k: autoNorm.skipped,
                  })}
                </div>
                <div className="flex items-center justify-between gap-3 pt-1">
                  <span className="text-xs text-content-tertiary">
                    {t('boq.auto_norm_server_job', {
                      defaultValue:
                        'Работи на сървъра - можете да спрете по всяко време и да изберете дали да запазите направеното.',
                    })}
                  </span>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={autoNorm.stopping}
                    onClick={() => void stopAutoNorm()}
                  >
                    {autoNorm.stopping ? (
                      <span className="inline-flex items-center gap-1.5">
                        <Loader2 size={13} className="animate-spin" />
                        Спиране…
                      </span>
                    ) : (
                      t('boq.auto_norm_stop', { defaultValue: 'Спри' })
                    )}
                  </Button>
                </div>
              </div>
            )}

            {autoNorm.awaitingDecision && (
              <div className="mt-5 space-y-4">
                <div className="rounded-md border border-amber-500/50 bg-amber-500/10 px-3.5 py-3 text-sm text-amber-900 dark:text-amber-200 space-y-1.5">
                  <div className="font-semibold">
                    Процесът е спрян{autoNorm.lastOrdinal ? ` на ред #${autoNorm.lastOrdinal}` : ''}
                  </div>
                  <div className="text-xs tabular-nums">
                    Обработени: <strong>{autoNorm.processed}</strong> · Приложени до момента:{' '}
                    <strong>{autoNorm.applied}</strong> · Пропуснати: <strong>{autoNorm.skipped}</strong>
                    {autoNorm.remaining != null ? ` · Остават: ${autoNorm.remaining}` : ''}
                  </div>
                  <div className="text-xs">
                    Искате ли да запазите вече приложените <strong>{autoNorm.applied}</strong> реда? При
                    запазване следващото стартиране ще продължи директно откъдето спря.
                  </div>
                </div>
                <div className="flex flex-wrap items-center justify-end gap-2">
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={autoNorm.resolving}
                    onClick={() => void resolveAutoNorm('discard')}
                    className="border-red-500/40 text-red-700 hover:bg-red-500/10 dark:text-red-300"
                  >
                    {autoNorm.resolving ? 'Обработка…' : `Отмени промените (върни ${autoNorm.applied})`}
                  </Button>
                  <Button
                    variant="primary"
                    size="sm"
                    disabled={autoNorm.resolving}
                    onClick={() => void resolveAutoNorm('keep')}
                  >
                    <CheckCircle size={14} className="mr-1" />
                    {autoNorm.resolving ? 'Запазване…' : `Запази направеното (${autoNorm.applied} реда)`}
                  </Button>
                </div>
              </div>
            )}

            {autoNorm.done && (
              <div className="mt-5 space-y-3">
                {autoNorm.resolution === 'discarded' ? (
                  <div className="rounded-md border border-border-light bg-surface-secondary px-3 py-2.5 text-sm font-medium text-content-primary">
                    Промените от спряното пускане бяха отменени — редовете са върнати към състоянието преди старта.
                  </div>
                ) : autoNorm.resolution === 'kept' ? (
                  <div className="rounded-md border border-oe-blue/40 bg-oe-blue/10 px-3 py-2.5 text-sm font-medium text-oe-blue">
                    Спряно и запазено: {autoNorm.applied} реда с приложена норма/анализ, {autoNorm.skipped} пропуснати.
                    {autoNorm.remaining != null && autoNorm.remaining > 0
                      ? ` Остават ${autoNorm.remaining} реда — следващото пускане ще продължи откъдето спря.`
                      : ''}
                  </div>
                ) : (
                  <div className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-2.5 text-sm font-medium text-emerald-700 dark:text-emerald-300">
                    {t('boq.auto_norm_done', {
                      defaultValue:
                        'Готово: {{a}} реда с приложена норма/анализ, {{s}} приведени към КСС цена, {{k}} пропуснати за ръчен преглед.',
                      a: autoNorm.applied,
                      s: autoNorm.scaled,
                      k: autoNorm.skipped,
                    })}
                  </div>
                )}
                {(autoNorm.items.length > 0 || existingNormedLines.length > 0) && autoNorm.resolution !== 'discarded' && (
                  <div className="max-h-56 overflow-y-auto rounded-md border border-border-light bg-surface-secondary/50 divide-y divide-border-light text-xs">
                    {(autoNorm.items.length > 0 ? autoNorm.items : existingNormedLines)
                      .slice(0, 150)
                      .map((it) => (
                        <div
                          key={it.position_id}
                          onClick={() => {
                            setAutoNorm((s) => ({ ...s, open: false }));
                            setPriceAnalysisPositionId(it.position_id);
                          }}
                          className="flex items-center justify-between gap-2 px-2.5 py-1.5 hover:bg-surface-elevated cursor-pointer"
                          title="Кликни, за да отвориш анализа на цената за този ред"
                        >
                          <div className="truncate text-content-primary">
                            <span className="font-semibold text-content-secondary mr-1.5">
                              #{it.ordinal || '—'}
                            </span>
                            {it.description}
                          </div>
                          <span className="shrink-0 inline-flex items-center gap-1 rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400 border border-emerald-500/30">
                            {it.jifwr}
                            {it.norm_name ? ` · ${it.norm_name.slice(0, 28)}` : ''}
                          </span>
                        </div>
                      ))}
                  </div>
                )}
                <div className="flex items-center justify-end gap-2">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => void runAutoNorm(undefined, true)}
                  >
                    <Wand2 size={14} className="mr-1" />
                    {autoNorm.resolution === 'kept' && (autoNorm.remaining ?? 0) > 0
                      ? `Продължи (${autoNorm.remaining} реда)`
                      : 'Стартирай отново'}
                  </Button>
                  <Button
                    variant="primary"
                    size="sm"
                    onClick={() => setAutoNorm((s) => ({ ...s, open: false }))}
                  >
                    {t('common.close', { defaultValue: 'Затвори' })}
                  </Button>
                </div>
              </div>
            )}

            {autoNorm.error && (
              <p className="mt-3 text-sm text-red-600 dark:text-red-400">{autoNorm.error}</p>
            )}
          </div>
        </div>
      )}

      {/* ── Доставка pick for drawer quick-apply ──────────────────────────
          A доставка line can never be applied silently: the operator picks
          the delivered-object card, or explicitly records the skip. The
          dialog is the same decision NormDeriveSection collects, surfaced
          where the quick-apply button needs it. */}
      {supplyPrompt && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center"
          onClick={() => setSupplyPrompt(null)}
        >
          <div className="absolute inset-0 bg-black/30 backdrop-blur-[2px]" />
          <div
            role="dialog"
            aria-modal="true"
            className="relative w-full max-w-2xl rounded-xl border border-border-light bg-surface-elevated p-6 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="text-base font-semibold text-content-primary">
              {t('boq.supply_pick_title', {
                defaultValue: 'Редът декларира доставка — избери доставен обект',
              })}
            </h3>
            <p className="mt-1 text-xs text-content-secondary">
              {supplyPrompt.supply.object_phrase}
              {supplyPrompt.supply.quantity_assumed &&
                ` · ${t('boq.supply_qty_assumed', { defaultValue: 'количеството е предположение' })}`}
            </p>
            <div className="mt-4 max-h-72 overflow-y-auto rounded-md border border-border-light divide-y divide-border-light">
              {supplyPrompt.supply.candidates.map((c) => (
                <button
                  key={c.cost_item_id}
                  type="button"
                  className="w-full flex items-center justify-between gap-3 px-3 py-2.5 text-left hover:bg-surface-secondary/60"
                  onClick={async () => {
                    const p = supplyPrompt;
                    setSupplyPrompt(null);
                    try {
                      await applyAnalysis(p.positionId, p.req, {
                        supply: {
                          rate: c.rate,
                          card_code: c.code,
                          unit: c.unit,
                          description: c.description,
                          quantity: p.supply.quantity || undefined,
                        },
                      });
                    } catch (err) {
                      addToast({
                        type: 'error',
                        title: t('boq.analysis_apply_failed', { defaultValue: 'Analysis apply failed' }),
                        message: getErrorMessage(err),
                      });
                    }
                  }}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm text-content-primary">{c.description}</span>
                    <span className="block text-[11px] text-content-secondary">
                      {c.code} · {c.unit}
                      {c.flags.length > 0 && ` · ${c.flags.join(', ')}`}
                    </span>
                  </span>
                  <span className="shrink-0 text-sm font-semibold tabular-nums text-content-primary">
                    {fmtWithCurrency(Number(c.rate), locale, currencyCode)}
                  </span>
                </button>
              ))}
              {supplyPrompt.supply.candidates.length === 0 && (
                <div className="px-3 py-3 text-sm text-content-secondary">
                  {t('boq.supply_no_cards', {
                    defaultValue: 'Няма карти за доставен обект — редът може да се приложи само с изричен пропуск на доставката.',
                  })}
                </div>
              )}
            </div>
            <div className="mt-4 flex items-center justify-end gap-2">
              <Button variant="ghost" size="sm" onClick={() => setSupplyPrompt(null)}>
                {t('common.cancel', { defaultValue: 'Отказ' })}
              </Button>
              <Button
                variant="secondary"
                size="sm"
                onClick={async () => {
                  const p = supplyPrompt;
                  setSupplyPrompt(null);
                  try {
                    await applyAnalysis(p.positionId, p.req, { supply_skipped: true });
                  } catch (err) {
                    addToast({
                      type: 'error',
                      title: t('boq.analysis_apply_failed', { defaultValue: 'Analysis apply failed' }),
                      message: getErrorMessage(err),
                    });
                  }
                }}
              >
                {t('boq.supply_skip', { defaultValue: 'Без доставка (изричен пропуск)' })}
              </Button>
            </div>
          </div>
        </div>
      )}

      {divergencePrompt && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center"
          onClick={() => setDivergencePrompt(null)}
        >
          <div className="absolute inset-0 bg-black/30 backdrop-blur-[2px]" />
          <div
            role="dialog"
            aria-modal="true"
            className="relative w-full max-w-2xl rounded-xl border border-border-light bg-surface-elevated p-6 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="text-base font-semibold text-content-primary">
              {t('boq.divergence_pick_title', {
                defaultValue: 'Анализът носи две цени — коя да влезе на реда?',
              })}
            </h3>
            <p className="mt-1 text-xs text-content-secondary">
              {divergencePrompt.detail.precedent_name}
              {divergencePrompt.detail.ratio &&
                ` · ${t('boq.divergence_ratio', { defaultValue: 'разлика' })} ×${divergencePrompt.detail.ratio}`}
            </p>
            {(divergencePrompt.detail.spec_conflicts?.length ?? 0) > 0 && (
              <p
                className="mt-2 rounded-md bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
                data-testid="divergence-spec-conflicts"
              >
                ⚠ {t('boq.divergence_spec_conflicts', { defaultValue: 'Конфликт на спецификация' })}:{' '}
                {divergencePrompt.detail.spec_conflicts?.join(', ')}
              </p>
            )}
            <div className="mt-4 rounded-md border border-border-light divide-y divide-border-light">
              {(
                [
                  {
                    choice: 'observed' as const,
                    total: divergencePrompt.detail.observed_total,
                    title: t('boq.divergence_observed', {
                      defaultValue: 'Оферираната цена',
                    }),
                    hint: t('boq.divergence_observed_hint', {
                      defaultValue: 'Каквото оферентът реално е начислил по сметката',
                    }),
                  },
                  {
                    choice: 'recipe' as const,
                    total: divergencePrompt.detail.recipe_total,
                    title:
                      divergencePrompt.detail.basis === 'sec'
                        ? t('boq.divergence_sec', {
                            defaultValue: 'Анализна цена с начисления',
                          })
                        : t('boq.divergence_recipe', {
                            defaultValue: 'Сумата на рецептата',
                          }),
                    hint:
                      divergencePrompt.detail.basis === 'sec'
                        ? t('boq.divergence_sec_hint', {
                            defaultValue:
                              'Редовете на рецептата плюс начисленията на фактурата',
                          })
                        : t('boq.divergence_recipe_hint', {
                            defaultValue:
                              'Колкото излизат съставните ресурси на анализа',
                          }),
                  },
                ] as const
              ).map((opt) => (
                <button
                  key={opt.choice}
                  type="button"
                  className="w-full flex items-center justify-between gap-3 px-3 py-2.5 text-left hover:bg-surface-secondary/60"
                  onClick={async () => {
                    const p = divergencePrompt;
                    setDivergencePrompt(null);
                    try {
                      await applyAnalysis(p.positionId, p.req, {
                        divergence_choice: opt.choice,
                      });
                    } catch (err) {
                      addToast({
                        type: 'error',
                        title: t('boq.analysis_apply_failed', { defaultValue: 'Analysis apply failed' }),
                        message: getErrorMessage(err),
                      });
                    }
                  }}
                  data-testid={`divergence-choice-${opt.choice}`}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block text-sm text-content-primary">{opt.title}</span>
                    <span className="block text-[11px] text-content-secondary">{opt.hint}</span>
                  </span>
                  <span className="shrink-0 text-sm font-semibold tabular-nums text-content-primary">
                    {opt.total != null ? fmtWithCurrency(Number(opt.total), locale, currencyCode) : '—'}
                  </span>
                </button>
              ))}
            </div>
            <div className="mt-4 flex items-center justify-end gap-2">
              <Button variant="ghost" size="sm" onClick={() => setDivergencePrompt(null)}>
                {t('common.cancel', { defaultValue: 'Отказ' })}
              </Button>
            </div>
          </div>
        </div>
      )}

      {eopModal.open && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
          onClick={() => !eopModal.generating && setEopModal((s) => ({ ...s, open: false }))}
        >
          <div
            className="w-full max-w-2xl max-h-[90vh] overflow-y-auto rounded-lg border border-border-light bg-surface-primary p-5 shadow-xl"
            onClick={(e) => e.stopPropagation()}
            data-testid="boq-eop-tender-modal"
          >
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 className="text-base font-semibold text-content-primary flex items-center gap-2">
                  <FileSpreadsheet size={16} className="text-oe-blue" />
                  Тръжен Пакет по ЗОП + ЕОП Интелигентност
                </h3>
                <p className="mt-1 text-xs text-content-secondary">
                  Въведете ЕОП Тръжен ID (напр. <code>T610421</code>), за да се извлекат автоматично всички условия от документацията (Образец 1, Образец 2, Образец 2.1, Методика за оценка, ПУСО) и да се генерират 5-те отделни файла за подаване.
                </p>
              </div>
              <button
                type="button"
                disabled={eopModal.generating}
                onClick={() => setEopModal((s) => ({ ...s, open: false }))}
                className="flex h-8 w-8 items-center justify-center rounded-lg text-content-tertiary hover:bg-surface-secondary"
              >
                <X size={16} />
              </button>
            </div>

            <div className="mt-4 space-y-4 text-xs">
              <div className="flex items-end gap-2">
                <div className="flex-1">
                  <label className="block font-medium text-content-secondary mb-1">
                    ЕОП Тръжен ID / Номер на поръчка
                  </label>
                  <input
                    type="text"
                    data-testid="boq-eop-tender-id-input"
                    value={eopModal.tenderId}
                    onChange={(e) => setEopModal((s) => ({ ...s, tenderId: e.target.value }))}
                    placeholder="напр. T610421 или 610421"
                    className="w-full rounded-md border border-border-light bg-surface-secondary px-3 py-1.5 text-sm text-content-primary"
                  />
                </div>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="boq-eop-fetch-rules-btn"
                  disabled={eopModal.loadingIntel || !eopModal.tenderId.trim()}
                  onClick={handleFetchEopIntel}
                >
                  {eopModal.loadingIntel ? (
                    <Loader2 size={14} className="mr-1 animate-spin" />
                  ) : (
                    <Wand2 size={14} className="mr-1" />
                  )}
                  Извлечи условия от ЕОП
                </Button>
              </div>

              {eopModal.intel && (
                <div className="rounded-md border border-oe-blue/30 bg-oe-blue/5 p-3 space-y-2.5">
                  <div className="font-semibold text-content-primary text-sm">
                    {eopModal.intel.tender_id}: {eopModal.intel.project_title}
                  </div>
                  <div className="text-content-secondary">
                    Възложител: <strong>{eopModal.intel.contracting_authority}</strong> · Прочетени документи: <strong>{eopModal.intel.documents_count}</strong>
                  </div>
                  <div className="text-content-secondary">
                    Таван без ДДС: <strong>{eopModal.intel.budget_cap_no_vat_eur ? `${eopModal.intel.budget_cap_no_vat_eur.toLocaleString()} €` : 'не е зададен'}</strong> (вкл. {eopModal.intel.contingency_pct}% непредвидени) · Срок:{' '}
                    {eopModal.intel.schedule_constraints.max_calendar_days ? (
                      <strong>до {eopModal.intel.schedule_constraints.max_calendar_days} кал. дни (по документацията)</strong>
                    ) : (
                      <strong>не е посочен в документацията - изчислява се от количествата и нормите</strong>
                    )}
                    {' · '}Лошо време:{' '}
                    {eopModal.intel.schedule_constraints.bad_weather_reserve_pct != null
                      ? `${eopModal.intel.schedule_constraints.bad_weather_reserve_pct}% (по документацията)`
                      : eopModal.intel.schedule_constraints.bad_weather_reserve_required
                        ? 'изисква се резерв, без посочен размер - задайте %'
                        : 'не се изисква'}
                  </div>

                  {eopModal.intel.documents_breakdown && eopModal.intel.documents_breakdown.length > 0 && (
                    <div className="border-t border-border-light pt-2 space-y-1">
                      <div className="font-semibold text-content-primary">
                        1. Прочетени документи от ЕОП досието ({eopModal.intel.documents_breakdown.length} PDF файла):
                      </div>
                      {eopModal.intel.documents_breakdown.map((doc, idx) => (
                        <div key={idx} className="rounded bg-surface-primary/70 p-2 border border-border-light/60 space-y-1">
                          <div className="font-medium text-content-primary">
                            • {doc.name} — <span className="text-oe-blue">{doc.pages} стр.</span> ({doc.chars.toLocaleString()} знака · {doc.headings_count} раздела/члена)
                          </div>
                          {doc.key_headings && doc.key_headings.length > 0 && (
                            <div className="text-[11px] text-content-tertiary pl-3">
                              Основни раздели: {doc.key_headings.slice(0, 6).join(' · ')}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  )}

                  {eopModal.intel.technical_scope_summary && eopModal.intel.technical_scope_summary.length > 0 && (
                    <div className="border-t border-border-light pt-2 space-y-1">
                      <div className="font-semibold text-content-primary">2. Прочетен технически обхват и специфики (ТС):</div>
                      <ul className="list-disc pl-4 space-y-0.5 text-content-secondary">
                        {eopModal.intel.technical_scope_summary.map((line, i) => (
                          <li key={i}>{line}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {eopModal.intel.pricing_rules_extracted && eopModal.intel.pricing_rules_extracted.length > 0 && (
                    <div className="border-t border-border-light pt-2 space-y-1">
                      <div className="font-semibold text-content-primary">3. Извлечени правила за ценообразуване и анализи:</div>
                      <ul className="list-disc pl-4 space-y-0.5 text-content-secondary">
                        {eopModal.intel.pricing_rules_extracted.slice(0, 5).map((line, i) => (
                          <li key={i}>{line}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {eopModal.intel.schedule_and_contract_rules && eopModal.intel.schedule_and_contract_rules.length > 0 && (
                    <div className="border-t border-border-light pt-2 space-y-1">
                      <div className="font-semibold text-content-primary">4. Извлечени правила за Линеен график и Договор:</div>
                      <ul className="list-disc pl-4 space-y-0.5 text-content-secondary">
                        {eopModal.intel.schedule_and_contract_rules.slice(0, 5).map((line, i) => (
                          <li key={i}>{line}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {eopModal.intel.disqualification_traps && eopModal.intel.disqualification_traps.length > 0 && (
                    <div className="border-t border-border-light pt-2 space-y-1">
                      <div className="font-semibold text-red-400">5. Условия за отстраняване от процедурата (Червени флагове):</div>
                      <ul className="list-disc pl-4 space-y-0.5 text-content-secondary">
                        {eopModal.intel.disqualification_traps.slice(0, 6).map((line, i) => (
                          <li key={i}>{line}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              )}

              <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
                <div>
                  <label className="block font-medium text-content-secondary mb-1">Часова ставка (€/чч)</label>
                  <input
                    type="number"
                    step="0.1"
                    value={eopModal.laborRate}
                    onChange={(e) => setEopModal((s) => ({ ...s, laborRate: Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">ДРТ Труд (%)</label>
                  <input
                    type="number"
                    value={eopModal.drtPct}
                    onChange={(e) => setEopModal((s) => ({ ...s, drtPct: Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">ДРМ Механизация (%)</label>
                  <input
                    type="number"
                    value={eopModal.drmPct}
                    onChange={(e) => setEopModal((s) => ({ ...s, drmPct: Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">ДСР Материали (%)</label>
                  <input
                    type="number"
                    value={eopModal.dsrPct}
                    onChange={(e) => setEopModal((s) => ({ ...s, dsrPct: Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">Печалба (%)</label>
                  <input
                    type="number"
                    value={eopModal.profitPct}
                    onChange={(e) => setEopModal((s) => ({ ...s, profitPct: Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">Непредвидени (%)</label>
                  <input
                    type="number"
                    value={eopModal.contingencyPct}
                    onChange={(e) => setEopModal((s) => ({ ...s, contingencyPct: Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">Срок (календарни дни)</label>
                  <input
                    type="number"
                    value={eopModal.durationDays ?? ''}
                    placeholder="автоматично"
                    title="Празно = срокът по документацията, а ако тя не посочва срок - изведен от количествата, нормите и екипите"
                    onChange={(e) => setEopModal((s) => ({ ...s, durationDays: e.target.value === '' ? null : Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">Лошо време (%)</label>
                  <input
                    type="number"
                    value={eopModal.badWeatherPct ?? ''}
                    placeholder="по документацията"
                    title="Празно = резерв само ако документацията посочва такъв"
                    onChange={(e) => setEopModal((s) => ({ ...s, badWeatherPct: e.target.value === '' ? null : Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
                <div>
                  <label className="block font-medium text-content-secondary mb-1">Top-Up добавка (€)</label>
                  <input
                    type="number"
                    value={eopModal.topUpAmount}
                    onChange={(e) => setEopModal((s) => ({ ...s, topUpAmount: Number(e.target.value) }))}
                    className="w-full rounded border border-border-light bg-surface-secondary px-2.5 py-1 text-sm"
                  />
                </div>
              </div>

              <div>
                <label className="block font-medium text-content-secondary mb-1">
                  Целева папка за 5-те файла (КСС, Анализи, Линеен график, Работна ръка, Механизация)
                </label>
                <input
                  type="text"
                  value={eopModal.outputDir}
                  onChange={(e) => setEopModal((s) => ({ ...s, outputDir: e.target.value }))}
                  className="w-full rounded border border-border-light bg-surface-secondary px-3 py-1.5 text-sm font-mono"
                />
              </div>

              {eopModal.audit && (
                <div
                  className={`rounded-md border p-3 space-y-2 ${
                    eopModal.audit.passed
                      ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-300'
                      : 'border-red-500/40 bg-red-500/10 text-red-800 dark:text-red-300'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="font-bold text-sm">
                      {eopModal.audit.passed
                        ? '✓ ЗОП Одит ПРЕМИНАТ (0 причини за отстраняване)'
                        : '✗ ЗОП Одит ОТКРИ ПРОБЛЕМИ'}
                    </div>
                    <div className="flex items-center gap-2">
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => {
                          if (eopModal.audit?.output_dir && boq?.id) {
                            void boqApi.downloadTenderPackageZip(boq.id, eopModal.audit.output_dir).catch(() => undefined);
                          }
                        }}
                      >
                        <Download size={13} className="mr-1" />
                        Свали ZIP
                      </Button>
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => {
                          if (eopModal.audit?.output_dir) {
                            boqApi.openExportFolder(eopModal.audit.output_dir);
                          }
                        }}
                      >
                        <ExternalLink size={13} className="mr-1" />
                        Отвори папката с файловете
                      </Button>
                    </div>
                  </div>
                  <div>
                    Позиции по КСС: <strong>{eopModal.audit.positions_count}</strong> · Анализи: <strong>{eopModal.audit.analyses_count}</strong> · Нулеви цени: <strong>{eopModal.audit.zero_rates}</strong> · Липсващи формули: <strong>{eopModal.audit.missing_formulas}</strong> · Разминавания: <strong>{eopModal.audit.cent_mismatches}</strong>
                  </div>
                  <div>
                    СМР без ДДС: <strong>{eopModal.audit.smr_total_eur.toLocaleString()} €</strong> + Непредвидени: <strong>{eopModal.audit.contingency_eur.toLocaleString()} €</strong> = Общо без ДДС: <strong>{eopModal.audit.total_no_vat_eur.toLocaleString()} €</strong> (Таван: {eopModal.audit.budget_cap_no_vat_eur ? `${eopModal.audit.budget_cap_no_vat_eur.toLocaleString()} €` : 'не е зададен'})
                  </div>
                  <div>
                    График: <strong>Ден 1 ÷ Ден {eopModal.audit.schedule_duration_days}</strong> · Постоянен ИТР състав: <strong>{eopModal.audit.itr_roles_count} лица</strong> (ТР, ЕКК, ДЛБЗ) · Папка: <code className="font-mono text-[11px]">{eopModal.audit.output_dir}</code>
                  </div>
                  {eopModal.audit.compliance_checks && eopModal.audit.compliance_checks.length > 0 && (
                    <div className="border-t border-emerald-500/25 pt-2 space-y-1 text-[11px]">
                      <div className="font-semibold">Резултат от пълната проверка по изискванията (Semantic-Debugging ZOP Gate):</div>
                      {eopModal.audit.compliance_checks.map((chk, idx) => (
                        <div key={idx} className="flex items-center justify-between gap-2">
                          <span>{chk.passed ? '✓' : '✗'} {chk.check}</span>
                          <span className="font-mono opacity-90">{chk.detail}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {eopModal.error && (
                <p className="text-sm text-red-600 dark:text-red-400">{eopModal.error}</p>
              )}

              <div className="flex items-center justify-end gap-2 pt-2">
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => setEopModal((s) => ({ ...s, open: false }))}
                >
                  Затвори
                </Button>
                <Button
                  variant="primary"
                  size="sm"
                  data-testid="boq-eop-generate-btn"
                  disabled={eopModal.generating}
                  onClick={handleGenerateTenderPackage}
                >
                  {eopModal.generating ? (
                    <Loader2 size={14} className="mr-1 animate-spin" />
                  ) : (
                    <CheckCircle size={14} className="mr-1" />
                  )}
                  Генерирай 5-те файла (ЗОП)
                </Button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* ── Position Actuals Drawer ─────────────────────────────────
          What the estimate said against what the project has since
          committed, contracted, installed and issued from the store for
          this one position. Rendered unconditionally with an `open` flag,
          the SideDrawer contract, rather than mounted on demand: the panel
          owns its own transition and its query is gated on `open` anyway.
          Only the ordinal and description come from the grid row; every
          figure comes back from the endpoint in one response so the numbers
          on screen are consistent with each other. */}
      {(() => {
        const pos = actualsPositionId
          ? boq?.positions.find((p) => p.id === actualsPositionId)
          : undefined;
        return (
          <PositionActualsDrawer
            open={actualsPositionId !== null}
            onClose={() => setActualsPositionId(null)}
            projectId={boq?.project_id}
            positionId={actualsPositionId}
            positionOrdinal={pos?.ordinal ?? ''}
            positionDescription={pos?.description ?? ''}
          />
        );
      })()}

      {/* ── Measurement sheet ───────────────────────────────────────────
          Hand measurement with no drawing and no model: units, length, width,
          height, add or deduct, subtotals and a total. Saving is a normal
          position update carrying the new quantity and the lines under
          `metadata.measurement`, which is what the backend documented and why
          there is no save endpoint for the panel to call. It goes through this
          page's own mutation rather than one of its own, so the grid's cache
          is written by a single writer, exactly as the comment drawer does. */}
      {measurementPositionId && (() => {
        const pos = boq?.positions.find((p) => p.id === measurementPositionId);
        if (!pos) return null;
        return (
          <MeasurementDrawer
            position={pos}
            readOnly={Boolean(boq?.is_locked)}
            saving={updateMutation.isPending}
            onClose={() => setMeasurementPositionId(null)}
            onSave={(quantity, lines) => {
              updateMutation.mutate({
                id: pos.id,
                data: {
                  quantity,
                  metadata: {
                    ...pos.metadata,
                    measurement: { unit: pos.unit, lines },
                  },
                },
              });
              setMeasurementPositionId(null);
            }}
          />
        );
      })()}

      {/* ── Issue #435: provenance of one line of a variation's bill ────
          Keyed by the position so reopening on another line starts from
          that line's stored trace rather than the last drawer's edits. */}
      {tracePositionId && variationRequestId && boq && (() => {
        const pos = boq.positions.find((p) => p.id === tracePositionId);
        if (!pos) return null;
        return (
          <VariationTraceDrawer
            key={tracePositionId}
            variationRequestId={variationRequestId}
            projectId={boq.project_id}
            position={pos}
            trace={variationTraceByPosition.get(pos.id)}
            readOnly={Boolean(boq.is_locked)}
            onClose={() => setTracePositionId(null)}
          />
        );
      })()}

      {/* ── Comment Drawer ──────────────────────────────────────────── */}
      {commentPositionId && (() => {
        const pos = boq?.positions.find((p) => p.id === commentPositionId);
        if (!pos) return null;
        return (
          <CommentDrawer
            positionId={commentPositionId}
            positionOrdinal={pos.ordinal ?? ''}
            positionDescription={pos.description ?? ''}
            metadata={(pos.metadata ?? {}) as Record<string, unknown>}
            currentUserEmail={userEmail}
            onSave={handleSaveComments}
            onClose={() => setCommentPositionId(null)}
          />
        );
      })()}

      {/* ── Keyboard Shortcuts Overlay ──────────────────────────────── */}
      {showShortcuts && (
        <div className="fixed inset-0 z-50 flex items-center justify-center" role="dialog" aria-label={t('boq.keyboard_shortcuts', { defaultValue: 'Keyboard Shortcuts' })}>
          <div className="absolute inset-0 bg-black/70 backdrop-blur-lg" onClick={() => setShowShortcuts(false)} />
          <div className="relative z-10 rounded-xl bg-surface-primary shadow-2xl border border-border-light p-6 max-w-md w-full animate-scale-in">
            <div className="flex items-center justify-between mb-4">
              <div className="flex items-center gap-2">
                <Keyboard size={18} className="text-content-tertiary" />
                <h3 className="text-base font-semibold text-content-primary">
                  {t('boq.keyboard_shortcuts', { defaultValue: 'Keyboard Shortcuts' })}
                </h3>
              </div>
              <button
                onClick={() => setShowShortcuts(false)}
                className="p-1.5 rounded-lg text-content-tertiary hover:text-content-primary hover:bg-surface-secondary transition-colors"
                aria-label={t('common.close', { defaultValue: 'Close' })}
              >
                <X size={16} />
              </button>
            </div>
            <div className="grid grid-cols-[auto_1fr] gap-y-2.5 gap-x-4 text-sm">
              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_enter', { defaultValue: 'Ctrl+Enter' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_new_position', { defaultValue: 'New Position' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_d', { defaultValue: 'Ctrl+D' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_duplicate', { defaultValue: 'Duplicate Position' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_e', { defaultValue: 'Ctrl+E' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_export', { defaultValue: 'Export' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_i', { defaultValue: 'Ctrl+I' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_import', { defaultValue: 'Import' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_l', { defaultValue: 'Ctrl+L' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_lock', { defaultValue: 'Lock / Unlock Estimate' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_z', { defaultValue: 'Ctrl+Z' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_undo', { defaultValue: 'Undo' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_y', { defaultValue: 'Ctrl+Y' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_redo', { defaultValue: 'Redo' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_slash', { defaultValue: 'Ctrl+/' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_ai_chat', { defaultValue: 'Toggle AI Chat' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_ctrl_shift_v', { defaultValue: 'Ctrl+Shift+V' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_paste_excel', { defaultValue: 'Paste from Excel' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_del', { defaultValue: 'Del' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_delete', { defaultValue: 'Delete Selected' })}</span>

              <kbd className="inline-flex items-center rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 text-xs font-mono">{t('boq.shortcut_f1', { defaultValue: 'F1' })}</kbd>
              <span className="text-content-secondary">{t('boq.shortcut_show_shortcuts', { defaultValue: 'Show Shortcuts' })}</span>
            </div>
          </div>
        </div>
      )}

      {/* ── Vector DB Setup Dialog ───────────────────────────────────── */}
      {showVectorSetup && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div className="absolute inset-0 bg-black/70 backdrop-blur-lg" onClick={() => setShowVectorSetup(false)} />
          <div className="relative w-full max-w-md rounded-2xl border border-border-light bg-surface-elevated shadow-2xl animate-form-scale-in">
            <button
              onClick={() => setShowVectorSetup(false)}
              className="absolute top-3 right-3 p-1.5 rounded-lg text-content-tertiary hover:text-content-primary hover:bg-surface-secondary transition-colors"
              aria-label={t('common.close', { defaultValue: 'Close' })}
            >
              <X size={16} />
            </button>

            <div className="px-6 pt-6 pb-2">
              <div className="flex items-center gap-3 mb-3">
                <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-violet-500/10">
                  <Sparkles size={20} className="text-violet-500" />
                </div>
                <div>
                  <h3 className="text-base font-semibold text-content-primary">
                    {t('boq.vector_setup_title', { defaultValue: 'AI Features Setup' })}
                  </h3>
                  <p className="text-xs text-content-tertiary">
                    {t('boq.vector_setup_subtitle', { defaultValue: 'One-time setup required' })}
                  </p>
                </div>
              </div>
            </div>

            <div className="px-6 pb-4">
              <p className="text-sm text-content-secondary leading-relaxed mb-4">
                {t('boq.vector_setup_desc', {
                  defaultValue: 'AI rate suggestions, classification, and anomaly detection require a vector-indexed cost database. This is a one-time setup that takes about 30 seconds.',
                })}
              </p>

              <div className="space-y-2.5">
                {/* Option 1: Index existing database */}
                <button
                  onClick={handleIndexNow}
                  disabled={vectorIndexing}
                  className="flex w-full items-center gap-3 rounded-xl border border-border-light px-4 py-3 text-left hover:bg-surface-secondary transition-colors group disabled:opacity-60"
                >
                  <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-emerald-500/10 group-hover:bg-emerald-500/20 transition-colors">
                    <Database size={16} className="text-emerald-500" />
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-medium text-content-primary">
                      {vectorIndexing
                        ? t('boq.vector_indexing', { defaultValue: 'Indexing...' })
                        : t('boq.vector_index_now', { defaultValue: 'Index existing cost database' })
                      }
                    </div>
                    <div className="text-xs text-content-tertiary">
                      {t('boq.vector_index_desc', { defaultValue: 'Build vector index from your imported cost items (~30s)' })}
                    </div>
                  </div>
                  {vectorIndexing && (
                    <div className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-emerald-500 border-t-transparent" />
                  )}
                </button>

                {/* Option 2: Go to import page */}
                <button data-nav-url={'/costs/import'}
                  onClick={() => { setShowVectorSetup(false); navigate('/costs/import'); }}
                  className="flex w-full items-center gap-3 rounded-xl border border-border-light px-4 py-3 text-left hover:bg-surface-secondary transition-colors group"
                >
                  <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-blue-500/10 group-hover:bg-blue-500/20 transition-colors">
                    <Download size={16} className="text-blue-500" />
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-medium text-content-primary">
                      {t('boq.vector_download', { defaultValue: 'Download cost database first' })}
                    </div>
                    <div className="text-xs text-content-tertiary">
                      {t('boq.vector_download_desc', { defaultValue: 'Import CWICR databases (55,000+ items, 9 regions)' })}
                    </div>
                  </div>
                  <ExternalLink size={14} className="shrink-0 text-content-quaternary group-hover:text-content-tertiary" />
                </button>
              </div>

              {/* Status info */}
              <div className="mt-4 flex items-start gap-2 rounded-lg bg-surface-secondary/80 px-3 py-2">
                <WarnTriangle size={13} className="text-amber-500 shrink-0 mt-0.5" />
                <p className="text-xs text-content-tertiary leading-relaxed">
                  {vectorStatus?.cost_collection
                    ? t('boq.vector_status_partial', {
                        defaultValue: 'Vector DB has {{count}} items indexed. Minimum ~100 items needed for AI features.',
                        count: vectorStatus.cost_collection.vectors_count,
                      })
                    : t('boq.vector_status_empty', {
                        defaultValue: 'No vector database found. Import a cost database or index your existing cost items.',
                      })
                  }
                </p>
              </div>
            </div>
          </div>
        </div>
      )}
      <ConfirmDialog {...confirmProps} />
      <ImportPreviewDialog
        open={showImportPreview && !!boqId}
        onClose={() => setShowImportPreview(false)}
        boqId={boqId!}
        onImported={invalidateAll}
      />
    </div>
  );
}
