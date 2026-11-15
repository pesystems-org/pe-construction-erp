// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * BOQCompareDrawer — Full-featured BOQ Comparison, Provenance & Correlation Studio.
 *
 * Shows side-by-side BOQ comparison (A = current BOQ vs B = selected BOQ) with:
 * - Full untruncated descriptions, section headers, quantities, unit rates, and line totals
 * - Complete provenance for each price: how it was selected (Median / 2-Vote Dice / 1-Twin Direct / Manual),
 *   matched corpus code (`HRV-*`, `T4M-*`, `EDP-*`), source tender, twin pool, and non-twin candidates
 * - Statistical & correlation dashboard (Pearson r, Median/Mean |Δ%|, ±5%/±10%/±30% accuracy buckets,
 *   A < B vs A > B price balance)
 * - Interactive filtering, sorting, searching, and 1-click / bulk price adoption from B, Median, or any candidate.
 */

import { useState, useMemo, useEffect, useCallback, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  X,
  GitCompare,
  Loader2,
  ArrowLeftRight,
  Search,
  Maximize2,
  Minimize2,
  Check,
  ChevronDown,
  ChevronUp,
  Sigma,
  Database,
  Sparkles,
  FileDown,
} from 'lucide-react';
import clsx from 'clsx';
import { Badge } from '@/shared/ui';
import {
  boqApi,
  type BOQWithPositions,
  type CompareCandidateItem,
  type ComparePositionRow,
  type Position,
} from './api';
import {
  CHANGE_VARIANT,
  basisLabel as _basisLabel,
  sourceOriginText as _sourceOriginBadge,
} from './compareHelpers';
import { exportCompareToExcel } from './compareExport';
import { getNumberLocale } from '@/stores/usePreferencesStore';
import { useToastStore } from '@/stores/useToastStore';

export interface BOQCompareDrawerProps {
  boqId: string;
  projectId: string;
  isOpen: boolean;
  onClose: () => void;
  parentEstimateId?: string | null;
}

// Provenance labels live in compareHelpers.ts so the drawer and the Excel
// export describe the same price with the same words.

type FilterMode =
  | 'all'
  | 'diff'
  | 'a_lower'
  | 'a_higher'
  | 'exact'
  | 'within_10'
  | 'over_30'
  | 'unpaired';

type SortMode =
  | 'order'
  | 'abs_total_delta'
  | 'abs_rate_pct'
  | 'a_total_desc'
  | 'b_total_desc';

export function BOQCompareDrawer({
  boqId,
  projectId,
  isOpen,
  onClose,
  parentEstimateId,
}: BOQCompareDrawerProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [otherId, setOtherId] = useState<string>('');
  const [swapped, setSwapped] = useState(false);
  const [fullWidth, setFullWidth] = useState(true);
  const [filterMode, setFilterMode] = useState<FilterMode>('all');
  const [sortMode, setSortMode] = useState<SortMode>('order');
  const [searchQuery, setSearchQuery] = useState('');
  const [expandedKeys, setExpandedKeys] = useState<Set<string>>(new Set());
  const [expandAllDetails, setExpandAllDetails] = useState(true);
  const [selectedRowKeys, setSelectedRowKeys] = useState<Set<string>>(new Set());
  const [applyingKey, setApplyingKey] = useState<string | null>(null);
  const [bulkApplying, setBulkApplying] = useState(false);
  const addToast = useToastStore((s) => s.addToast);
  const [exporting, setExporting] = useState(false);

  useEffect(() => {
    if (!isOpen) return;
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
      }
    }
    document.addEventListener('keydown', handleKeyDown, { capture: true });
    return () =>
      document.removeEventListener('keydown', handleKeyDown, { capture: true });
  }, [isOpen, onClose]);

  const { data: boqs } = useQuery({
    queryKey: ['boqs', projectId],
    queryFn: () => boqApi.list(projectId),
    enabled: isOpen && !!projectId,
  });

  const { data: allActiveBoqs } = useQuery({
    queryKey: ['boqs', 'all-active-across-projects'],
    queryFn: () => boqApi.listAllActiveAcrossProjects(),
    enabled: isOpen,
  });

  const groups = useMemo(() => {
    const all = (boqs ?? []).filter((b) => b.id !== boqId);
    const baseline = parentEstimateId
      ? all.find((b) => b.id === parentEstimateId) ?? null
      : null;
    const revisions = all.filter((b) => b.parent_estimate_id === boqId);
    const siblings = parentEstimateId
      ? all.filter(
          (b) => b.parent_estimate_id === parentEstimateId && b.id !== baseline?.id,
        )
      : [];
    const used = new Set<string>(
      [
        boqId,
        baseline?.id,
        ...revisions.map((b) => b.id),
        ...siblings.map((b) => b.id),
      ].filter(Boolean) as string[],
    );
    const others = all.filter((b) => !used.has(b.id));
    for (const o of others) used.add(o.id);
    const crossProject = (allActiveBoqs ?? []).filter((b) => !used.has(b.id));
    return { baseline, revisions, siblings, others, crossProject };
  }, [boqs, allActiveBoqs, boqId, parentEstimateId]);

  useEffect(() => {
    if (isOpen && parentEstimateId && !otherId) {
      setOtherId(parentEstimateId);
    }
  }, [isOpen, parentEstimateId, otherId]);

  const leftBoqId = swapped && otherId ? otherId : boqId;
  const rightBoqId = swapped && otherId ? boqId : otherId;

  const {
    data: cmp,
    isLoading,
    isError,
    error,
    refetch: refetchCompare,
  } = useQuery({
    queryKey: ['boq-compare', leftBoqId, rightBoqId],
    queryFn: () => boqApi.compareBoqs(leftBoqId, rightBoqId),
    enabled: isOpen && !!leftBoqId && !!rightBoqId,
    retry: false,
  });

  const fmt = useCallback((v: string | number | null | undefined, digits = 2) => {
    if (v == null || v === '') return '—';
    const n = typeof v === 'number' ? v : Number(v);
    return Number.isFinite(n)
      ? n.toLocaleString(getNumberLocale(), {
          minimumFractionDigits: digits,
          maximumFractionDigits: digits,
        })
      : String(v);
  }, []);

  /**
   * Per-adopt refresh contract: every PATCH already returns the updated
   * Position, so the row is merged into the caches in place - the editor's
   * ['boq'] entry and this drawer's compare rows both show the new rate
   * instantly.  The heavy work (a full compare recompute + a multi-MB bill
   * refetch per click) collapses into ONE debounced refresh wave: rapid
   * accept clicks share a single recompute instead of stacking hundreds of
   * requests, which is what used to make a compare session crawl.
   */
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const scheduleCompareRefresh = useCallback(() => {
    if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current);
    refreshTimerRef.current = setTimeout(() => {
      refreshTimerRef.current = null;
      void refetchCompare();
      queryClient.invalidateQueries({ queryKey: ['positions', boqId] });
      queryClient.invalidateQueries({ queryKey: ['boq-structured', boqId] });
    }, 800);
  }, [boqId, queryClient, refetchCompare]);

  useEffect(
    () => () => {
      if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current);
    },
    [],
  );

  const mergeAppliedPosition = useCallback(
    (posId: string, updated: Position | null) => {
      if (!updated) return;
      // The editor's cached bill: swap the row in place - no ['boq']
      // invalidation, so no multi-MB refetch per accepted line.
      queryClient.setQueryData<BOQWithPositions | undefined>(
        ['boq', boqId],
        (prev) =>
          prev
            ? {
                ...prev,
                positions: prev.positions.map((p) => (p.id === posId ? { ...p, ...updated } : p)),
              }
            : prev,
      );
      // This drawer's compare rows: stamp the adopted rate on the side the
      // write landed on.  Derived cells (deltas, summary) re-true on the
      // debounced refetch - the row never shows a wrong rate meanwhile.
      queryClient.setQueryData<{ rows?: ComparePositionRow[] } | undefined>(
        ['boq-compare', leftBoqId, rightBoqId],
        (prev) =>
          prev?.rows
            ? {
                ...prev,
                rows: prev.rows.map((r) =>
                  r.old_position_id === posId
                    ? { ...r, old_unit_rate: String(updated.unit_rate) }
                    : r.new_position_id === posId
                      ? { ...r, new_unit_rate: String(updated.unit_rate) }
                      : r,
                ),
              }
            : prev,
      );
    },
    [boqId, leftBoqId, queryClient, rightBoqId],
  );

  const applyRateToCurrentBoq = useCallback(
    async (row: ComparePositionRow, newRate: number) => {
      const targetPosId = swapped ? row.new_position_id : row.old_position_id;
      if (!targetPosId || !Number.isFinite(newRate) || newRate <= 0) return;
      setApplyingKey(`${row.match_key}:${newRate}`);
      try {
        // unit_rate only: the service stamps price_basis='manual' itself
        // and learns the operator-applied rate into corpus evidence.
        const updated = await boqApi.updatePosition(targetPosId, {
          unit_rate: Math.round(newRate * 10000) / 10000,
        });
        mergeAppliedPosition(targetPosId, updated);
        scheduleCompareRefresh();
      } finally {
        setApplyingKey(null);
      }
    },
    [mergeAppliedPosition, scheduleCompareRefresh, swapped],
  );

  const filteredAndSortedRows = useMemo(() => {
    const raw = cmp?.rows ?? [];
    const q = searchQuery.trim().toLowerCase();
    const filtered = raw.filter((r) => {
      const aRate = Number(r.old_unit_rate ?? 0);
      const bRate = Number(r.new_unit_rate ?? 0);
      const pct = r.rate_delta_pct ?? (bRate > 0 ? ((aRate - bRate) / bRate) * 100 : null);
      const absPct = pct != null ? Math.abs(pct) : null;

      if (filterMode === 'diff' && r.change_type === 'unchanged') return false;
      if (filterMode === 'a_lower' && !(aRate > 0 && bRate > 0 && aRate < bRate - 1e-4))
        return false;
      if (filterMode === 'a_higher' && !(aRate > 0 && bRate > 0 && aRate > bRate + 1e-4))
        return false;
      if (filterMode === 'exact' && !(aRate > 0 && bRate > 0 && Math.abs(aRate - bRate) <= 1e-4))
        return false;
      if (filterMode === 'within_10' && !(absPct != null && absPct <= 10)) return false;
      if (filterMode === 'over_30' && !(absPct != null && absPct > 30)) return false;
      if (
        filterMode === 'unpaired' &&
        r.change_type !== 'added' &&
        r.change_type !== 'removed'
      )
        return false;

      if (q) {
        const hay = [
          r.ordinal,
          r.old_ordinal,
          r.new_ordinal,
          r.description,
          r.old_description,
          r.new_description,
          r.section_title,
          r.old_match_code,
          r.new_match_code,
          r.old_match_desc,
          r.new_match_desc,
        ]
          .filter(Boolean)
          .join(' ')
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const sorted = [...filtered];
    if (sortMode === 'abs_total_delta') {
      sorted.sort(
        (x, y) =>
          Math.abs(Number(y.total_delta_base ?? 0)) -
          Math.abs(Number(x.total_delta_base ?? 0)),
      );
    } else if (sortMode === 'abs_rate_pct') {
      sorted.sort(
        (x, y) =>
          Math.abs(Number(y.rate_delta_pct ?? 0)) -
          Math.abs(Number(x.rate_delta_pct ?? 0)),
      );
    } else if (sortMode === 'a_total_desc') {
      sorted.sort(
        (x, y) =>
          Number(y.old_total_base ?? y.old_total ?? 0) -
          Number(x.old_total_base ?? x.old_total ?? 0),
      );
    } else if (sortMode === 'b_total_desc') {
      sorted.sort(
        (x, y) =>
          Number(y.new_total_base ?? y.new_total ?? 0) -
          Number(x.new_total_base ?? x.new_total ?? 0),
      );
    }
    return sorted;
  }, [cmp, filterMode, searchQuery, sortMode]);

  const handleBulkAdoptFromOther = useCallback(async () => {
    const targets = filteredAndSortedRows.filter((r) =>
      selectedRowKeys.has(r.match_key),
    );
    if (targets.length === 0) return;
    setBulkApplying(true);
    let applied = 0;
    const failedOrdinals: string[] = [];
    try {
      // Per-row writes in bounded batches: sequential PATCHes stall a whole
      // bill, unbounded fan-out stamps the server. One failed row must not
      // abort the rest - it is counted and reported, never silent.
      const CHUNK = 8;
      for (let i = 0; i < targets.length; i += CHUNK) {
        await Promise.all(
          targets.slice(i, i + CHUNK).map(async (r) => {
            const targetPosId = swapped ? r.new_position_id : r.old_position_id;
            const sourceRate = Number(swapped ? r.old_unit_rate : r.new_unit_rate);
            if (!targetPosId || !Number.isFinite(sourceRate) || sourceRate <= 0) {
              return;
            }
            try {
              const updated = await boqApi.updatePosition(targetPosId, {
                unit_rate: Math.round(sourceRate * 10000) / 10000,
              });
              // Merge each landed write straight into the caches so the
              // batch never pays a per-row refetch; one debounced compare
              // recompute fires after the loop, not per line.
              mergeAppliedPosition(targetPosId, updated);
              applied += 1;
            } catch {
              failedOrdinals.push(String(r.ordinal ?? targetPosId));
            }
          }),
        );
      }
      setSelectedRowKeys(new Set());
      scheduleCompareRefresh();
      if (failedOrdinals.length === 0) {
        addToast({
          type: 'success',
          title: 'Цените от B са приложени',
          message: `${applied} реда получиха цената от B`,
        });
      } else {
        addToast({
          type: 'warning',
          title: 'Частично прилагане',
          message: `${applied} приложени, ${failedOrdinals.length} неуспешни (редове: ${failedOrdinals.slice(0, 10).join(', ')}${failedOrdinals.length > 10 ? '…' : ''})`,
        });
      }
    } finally {
      setBulkApplying(false);
    }
  }, [addToast, filteredAndSortedRows, mergeAppliedPosition, scheduleCompareRefresh, selectedRowKeys, swapped]);

  if (!isOpen) return null;

  const s = cmp?.summary;
  const oldTotal = Number(s?.old_direct_cost_base ?? 0);
  const newTotal = Number(s?.new_direct_cost_base ?? 0);
  const deltaTotal = Number(s?.direct_cost_delta_base ?? 0);
  const deltaPct =
    s?.direct_cost_delta_pct ??
    (oldTotal > 0 ? ((newTotal - oldTotal) / oldTotal) * 100 : null);
  const pairedCount = s?.paired_lines ?? 0;
  const aLower = s?.a_lower_count ?? 0;
  const bLower = s?.b_lower_count ?? 0;
  const exactCnt = s?.exact_rate_matches ?? 0;

  return (
    <div className="fixed inset-y-0 right-0 z-50 flex">
      <div
        className="fixed inset-0 bg-black/30 backdrop-blur-[1px]"
        onClick={onClose}
        aria-hidden="true"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={t('boq.compare_title', { defaultValue: 'Сравнение и анализ на КСС' })}
        className={clsx(
          'relative ml-auto flex h-full flex-col bg-surface-elevated border-l border-border shadow-2xl animate-slide-in-right transition-all duration-150',
          fullWidth ? 'w-[min(96vw,1720px)]' : 'w-[min(80vw,1280px)]',
        )}
      >
        {/* ── Top Header + BOQ Selector + Width Toggle ─────────────────── */}
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border bg-surface-primary px-5 py-3 shrink-0">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-oe-blue/15 text-oe-blue">
              <GitCompare size={18} />
            </div>
            <div>
              <h3 className="text-base font-bold text-content-primary">
                Сравнение, корелация и произход на цените между КСС
              </h3>
              <p className="text-xs text-content-secondary">
                Пълен разрез ред по ред: избрана цена, медиана/зар, близнаци от корпуса, кандидати и директно прилагане
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2.5 flex-wrap">
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold text-content-secondary whitespace-nowrap">
                Сравни с КСС:
              </span>
              <select
                value={otherId}
                onChange={(e) => setOtherId(e.target.value)}
                className="min-w-[300px] max-w-[440px] rounded-lg border border-border bg-surface-elevated px-3 py-1.5 text-sm font-medium text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue/40"
              >
                <option value="">— Изберете втора КСС за сравнение —</option>
                {groups.baseline && (
                  <optgroup label="Базова КСС (Baseline)">
                    <option value={groups.baseline.id}>{groups.baseline.name}</option>
                  </optgroup>
                )}
                {groups.revisions.length > 0 && (
                  <optgroup label="Ревизии на тази КСС">
                    {groups.revisions.map((b) => (
                      <option key={b.id} value={b.id}>
                        {b.name}
                      </option>
                    ))}
                  </optgroup>
                )}
                {groups.siblings.length > 0 && (
                  <optgroup label="Свързани ревизии">
                    {groups.siblings.map((b) => (
                      <option key={b.id} value={b.id}>
                        {b.name}
                      </option>
                    ))}
                  </optgroup>
                )}
                {groups.others.length > 0 && (
                  <optgroup label="Други КСС в този проект">
                    {groups.others.map((b) => (
                      <option key={b.id} value={b.id}>
                        {b.name} ({b.id.slice(0, 8)})
                      </option>
                    ))}
                  </optgroup>
                )}
                {groups.crossProject.length > 0 && (
                  <optgroup label="Активни КСС от всички проекти">
                    {groups.crossProject.map((b) => (
                      <option key={b.id} value={b.id}>
                        [{b.project_name}] {b.name} ({b.positions_count} поз. ·{' '}
                        {b.id.slice(0, 8)})
                      </option>
                    ))}
                  </optgroup>
                )}
              </select>
            </div>

            {otherId && (
              <button
                type="button"
                onClick={() => setSwapped((v) => !v)}
                className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-surface-secondary px-3 py-1.5 text-xs font-semibold text-content-primary hover:bg-surface-tertiary transition-colors"
                title="Размени местата на КСС А и КСС B"
              >
                <ArrowLeftRight size={14} />
                Размени A ⇄ B
              </button>
            )}

            {cmp && (
              <button
                type="button"
                disabled={exporting}
                onClick={async () => {
                  setExporting(true);
                  try {
                    await exportCompareToExcel(cmp);
                  } finally {
                    setExporting(false);
                  }
                }}
                className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-600/40 bg-emerald-500/10 px-3 py-1.5 text-xs font-semibold text-emerald-700 dark:text-emerald-300 hover:bg-emerald-500/20 transition-colors disabled:opacity-50"
                title="Изтегли пълното сравнение като Excel (резюме, различия, всички редове, кандидати)"
              >
                {exporting ? <Loader2 size={14} className="animate-spin" /> : <FileDown size={14} />}
                Експорт в Excel
              </button>
            )}

            <button
              type="button"
              onClick={() => setFullWidth((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border border-border bg-surface-secondary px-2.5 py-1.5 text-xs font-semibold text-content-secondary hover:text-content-primary"
              title={fullWidth ? 'Свий прозореца' : 'Разпъни на цял екран'}
            >
              {fullWidth ? <Minimize2 size={14} /> : <Maximize2 size={14} />}
              {fullWidth ? '80%' : '96%'}
            </button>

            <button
              onClick={onClose}
              aria-label="Close"
              className="flex h-8 w-8 items-center justify-center rounded-lg text-content-tertiary hover:text-content-primary hover:bg-surface-secondary transition-colors"
            >
              <X size={18} />
            </button>
          </div>
        </div>

        {/* ── Executive Summary & Correlation Dashboard ─────────────────── */}
        {cmp && s && (
          <div className="border-b border-border bg-surface-secondary/40 px-5 py-3 shrink-0 space-y-2.5">
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-3">
              {/* Card A */}
              <div className="lg:col-span-3 rounded-xl border-2 border-oe-blue/40 bg-oe-blue/5 px-3.5 py-2.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-2xs font-bold uppercase tracking-wider text-oe-blue">
                    КСС А — {swapped ? 'Сравнявана КСС' : 'База (тази КСС)'}
                  </span>
                  <span className="rounded bg-oe-blue/15 px-1.5 py-0.5 font-mono text-2xs font-bold text-oe-blue">
                    {cmp.base_boq_id.slice(0, 8)}
                  </span>
                </div>
                <div
                  className="text-sm font-bold text-content-primary truncate mt-0.5"
                  title={cmp.base_boq_name}
                >
                  {cmp.base_boq_name}
                </div>
                <div className="mt-1 flex items-baseline gap-2">
                  <span className="text-lg font-extrabold font-mono text-content-primary tabular-nums">
                    {fmt(s.old_direct_cost_base)} {s.base_currency}
                  </span>
                </div>
              </div>

              {/* Card B */}
              <div className="lg:col-span-3 rounded-xl border-2 border-emerald-500/40 bg-emerald-500/5 px-3.5 py-2.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-2xs font-bold uppercase tracking-wider text-emerald-600 dark:text-emerald-400">
                    КСС B — {swapped ? 'База (тази КСС)' : 'Избрана за сравнение'}
                  </span>
                  <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 font-mono text-2xs font-bold text-emerald-700 dark:text-emerald-300">
                    {cmp.other_boq_id.slice(0, 8)}
                  </span>
                </div>
                <div
                  className="text-sm font-bold text-content-primary truncate mt-0.5"
                  title={cmp.other_boq_name}
                >
                  {cmp.other_boq_name}
                </div>
                <div className="mt-1 flex items-baseline gap-2">
                  <span className="text-lg font-extrabold font-mono text-content-primary tabular-nums">
                    {fmt(s.new_direct_cost_base)} {s.base_currency}
                  </span>
                </div>
              </div>

              {/* Net Delta & Correlation Metrics */}
              <div className="lg:col-span-6 rounded-xl border border-border bg-surface-primary px-4 py-2.5 flex flex-col justify-between">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <span className="text-2xs font-bold uppercase tracking-wider text-content-tertiary">
                      Обща разлика (B − A) и отклонение на А спрямо B
                    </span>
                    <div className="flex items-baseline gap-2.5 mt-0.5 font-mono">
                      <span
                        className={clsx(
                          'text-base font-extrabold tabular-nums',
                          Math.abs(deltaPct ?? 0) <= 5
                            ? 'text-emerald-600 dark:text-emerald-400'
                            : Math.abs(deltaPct ?? 0) <= 15
                              ? 'text-amber-600 dark:text-amber-400'
                              : 'text-red-600 dark:text-red-400',
                        )}
                      >
                        A спрямо B:{' '}
                        {newTotal > 0
                          ? `${oldTotal >= newTotal ? '+' : ''}${(((oldTotal - newTotal) / newTotal) * 100).toFixed(2)}%`
                          : '—'}{' '}
                        ({oldTotal - newTotal >= 0 ? '+' : ''}
                        {fmt(oldTotal - newTotal)} {s.base_currency})
                      </span>
                      <span className="text-xs text-content-tertiary">
                        | B − A: {deltaTotal >= 0 ? '+' : ''}
                        {fmt(deltaTotal)} {s.base_currency}
                      </span>
                    </div>
                  </div>

                  {/* Correlation & Deviation Badges */}
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <div className="rounded-lg border border-border-light bg-surface-secondary px-2.5 py-1">
                      <span className="text-content-tertiary">Корелация r: </span>
                      <span className="font-mono font-bold text-content-primary">
                        {s.pearson_r != null ? s.pearson_r.toFixed(4) : '—'}
                      </span>
                    </div>
                    <div className="rounded-lg border border-border-light bg-surface-secondary px-2.5 py-1">
                      <span className="text-content-tertiary">Медиана |Δ%|: </span>
                      <span className="font-mono font-bold text-content-primary">
                        {s.median_abs_pct_diff != null
                          ? `${s.median_abs_pct_diff.toFixed(1)}%`
                          : '—'}
                      </span>
                    </div>
                    <div className="rounded-lg border border-border-light bg-surface-secondary px-2.5 py-1">
                      <span className="text-content-tertiary">Средно |Δ%|: </span>
                      <span className="font-mono font-bold text-content-primary">
                        {s.mean_abs_pct_diff != null
                          ? `${s.mean_abs_pct_diff.toFixed(1)}%`
                          : '—'}
                      </span>
                    </div>
                  </div>
                </div>

                {/* Price Balance Bar (A < B vs A = B vs A > B) & Accuracy Buckets */}
                <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-2xs">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="rounded bg-emerald-500/15 px-2 py-0.5 font-semibold text-emerald-700 dark:text-emerald-300">
                      Точни (0%): {exactCnt}
                    </span>
                    <span className="rounded bg-emerald-500/10 px-2 py-0.5 font-semibold text-emerald-700 dark:text-emerald-300">
                      В ±5%: {s.within_5_pct ?? 0}
                    </span>
                    <span className="rounded bg-blue-500/15 px-2 py-0.5 font-semibold text-blue-700 dark:text-blue-300">
                      В ±10%: {s.within_10_pct ?? 0}
                    </span>
                    <span className="rounded bg-amber-500/15 px-2 py-0.5 font-semibold text-amber-700 dark:text-amber-300">
                      В ±30%: {s.within_30_pct ?? 0}
                    </span>
                    <span className="rounded bg-red-500/15 px-2 py-0.5 font-semibold text-red-700 dark:text-red-300">
                      Над ±30%: {s.over_30_pct ?? 0}
                    </span>
                  </div>

                  <div className="flex items-center gap-2 font-mono font-semibold">
                    <span className="text-blue-600 dark:text-blue-400">
                      А &lt; B (по-ниска в А): {aLower}
                    </span>
                    <span className="text-content-tertiary">·</span>
                    <span className="text-emerald-600 dark:text-emerald-400">
                      А = B: {exactCnt}
                    </span>
                    <span className="text-content-tertiary">·</span>
                    <span className="text-amber-600 dark:text-amber-400">
                      А &gt; B (по-висока в А): {bLower}
                    </span>
                    {pairedCount > 0 && (
                      <span className="text-content-tertiary">
                        (от {pairedCount} общи позиции)
                      </span>
                    )}
                  </div>
                </div>
              </div>
            </div>

            {/* ── Filter Chips + Search + Sort + Bulk Actions ─────────────── */}
            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              <div className="flex flex-wrap items-center gap-1.5">
                {(
                  [
                    { id: 'all', label: `Всички (${cmp.rows.length})` },
                    {
                      id: 'diff',
                      label: `Различни (${cmp.rows.length - s.unchanged})`,
                    },
                    { id: 'a_lower', label: `А < B по-ниска (${aLower})` },
                    { id: 'a_higher', label: `А > B по-висока (${bLower})` },
                    { id: 'exact', label: `Равни А = B (${exactCnt})` },
                    { id: 'within_10', label: `В ±10% (${s.within_10_pct ?? 0})` },
                    { id: 'over_30', label: `Над ±30% (${s.over_30_pct ?? 0})` },
                    {
                      id: 'unpaired',
                      label: `Добавени/Липсващи (${s.added + s.removed})`,
                    },
                  ] as { id: FilterMode; label: string }[]
                ).map((f) => (
                  <button
                    key={f.id}
                    type="button"
                    onClick={() => setFilterMode(f.id)}
                    className={clsx(
                      'rounded-lg px-2.5 py-1 text-xs font-semibold transition-all',
                      filterMode === f.id
                        ? 'bg-oe-blue text-white shadow-sm'
                        : 'bg-surface-primary text-content-secondary border border-border-light hover:text-content-primary',
                    )}
                  >
                    {f.label}
                  </button>
                ))}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <div className="relative">
                  <Search
                    size={13}
                    className="absolute left-2.5 top-1/2 -translate-y-1/2 text-content-tertiary"
                  />
                  <input
                    type="text"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="Търси №, описание, код (HRV/T4M)..."
                    className="w-60 rounded-lg border border-border-light bg-surface-primary pl-7 pr-2.5 py-1 text-xs text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue/30"
                  />
                </div>

                <select
                  value={sortMode}
                  onChange={(e) => setSortMode(e.target.value as SortMode)}
                  className="rounded-lg border border-border-light bg-surface-primary px-2.5 py-1 text-xs font-medium text-content-primary"
                >
                  <option value="order">Сортиране: По ред в КСС</option>
                  <option value="abs_total_delta">
                    Сортиране: Най-голяма разлика в сума (|Δ EUR| ↓)
                  </option>
                  <option value="abs_rate_pct">
                    Сортиране: Най-голяма разлика в % (|Δ%| ↓)
                  </option>
                  <option value="a_total_desc">
                    Сортиране: Най-скъпи позиции в А (↓)
                  </option>
                  <option value="b_total_desc">
                    Сортиране: Най-скъпи позиции в B (↓)
                  </option>
                </select>

                <button
                  type="button"
                  onClick={() => setExpandAllDetails((v) => !v)}
                  className={clsx(
                    'inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-colors',
                    expandAllDetails
                      ? 'border-oe-blue/40 bg-oe-blue/10 text-oe-blue'
                      : 'border-border-light bg-surface-primary text-content-secondary',
                  )}
                >
                  <Sparkles size={12} />
                  {expandAllDetails
                    ? 'Скрий детайли за близнаци/кандидати'
                    : 'Покажи всички близнаци и кандидати'}
                </button>

                {selectedRowKeys.size > 0 && (
                  <button
                    type="button"
                    disabled={bulkApplying}
                    onClick={handleBulkAdoptFromOther}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1 text-xs font-bold text-white shadow-sm hover:bg-emerald-500 disabled:opacity-50"
                  >
                    <Check size={13} />
                    {bulkApplying
                      ? 'Прилагане...'
                      : `Приеми цените от B за избраните (${selectedRowKeys.size})`}
                  </button>
                )}
              </div>
            </div>
          </div>
        )}

        {/* ── Main Comparison Table ────────────────────────────────────── */}
        <div className="flex-1 overflow-y-auto">
          {!otherId ? (
            <div className="flex flex-col items-center justify-center py-16 px-4 text-center">
              <GitCompare size={36} className="text-content-quaternary mb-3" />
              <p className="text-sm font-semibold text-content-primary">
                Изберете втора КСС от падащото меню горе, за да сравните позициите
              </p>
              <p className="text-xs text-content-secondary mt-1 max-w-md">
                Ще видите пълните описания, коя цена на кого е, как е избрана (Медиана / Зар / Близнак / Ръчна), всички близнаци от корпуса и опция за 1-клик приемане на цена.
              </p>
            </div>
          ) : isLoading ? (
            <div className="flex items-center justify-center py-16 gap-2 text-sm text-content-secondary">
              <Loader2 size={20} className="animate-spin text-oe-blue" />
              Зареждане на пълното сравнение и произхода на цените...
            </div>
          ) : isError ? (
            <div className="flex flex-col items-center justify-center py-16 px-4 text-center">
              <p className="text-sm font-semibold text-semantic-error">
                Грешка при сравняване на избраните КСС.
              </p>
              <p className="text-xs text-content-tertiary mt-1">
                {error instanceof Error ? error.message : ''}
              </p>
            </div>
          ) : filteredAndSortedRows.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-16 px-4 text-center">
              <p className="text-sm text-content-secondary">
                Няма позиции, отговарящи на избрания филтър.
              </p>
            </div>
          ) : (
            <table className="w-full text-xs border-collapse">
              <thead className="sticky top-0 z-10 bg-surface-elevated border-b-2 border-border shadow-sm">
                <tr className="text-2xs font-bold uppercase tracking-wider text-content-secondary text-left">
                  <th className="w-8 px-2.5 py-2.5 text-center">
                    <input
                      type="checkbox"
                      checked={
                        filteredAndSortedRows.length > 0 &&
                        filteredAndSortedRows.every((r) =>
                          selectedRowKeys.has(r.match_key),
                        )
                      }
                      onChange={(e) => {
                        if (e.target.checked) {
                          setSelectedRowKeys(
                            new Set(filteredAndSortedRows.map((r) => r.match_key)),
                          );
                        } else {
                          setSelectedRowKeys(new Set());
                        }
                      }}
                      className="accent-oe-blue"
                      title="Избери всички видими редове"
                    />
                  </th>
                  <th className="w-24 px-2.5 py-2.5">Поз. / Статус</th>
                  <th className="min-w-[320px] px-3 py-2.5">
                    Пълно описание на СМР и раздел
                  </th>
                  <th className="w-24 px-2.5 py-2.5 text-right">
                    Кол-во / М-ка
                  </th>
                  <th className="w-60 px-3 py-2.5 bg-oe-blue/5 border-l border-border-light">
                    КСС А — Избрана ед. цена &amp; Произход
                  </th>
                  <th className="w-60 px-3 py-2.5 bg-emerald-500/5 border-l border-border-light">
                    КСС B — Сравнявана ед. цена &amp; Произход
                  </th>
                  <th className="w-36 px-2.5 py-2.5 text-right border-l border-border-light">
                    Стойност А → B
                  </th>
                  <th className="w-32 px-2.5 py-2.5 text-right">
                    Разлика (A vs B)
                  </th>
                  <th className="w-40 px-3 py-2.5 text-right">
                    Избор / Действие
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {filteredAndSortedRows.map((r) => {
                  const aRate = Number(r.old_unit_rate ?? 0);
                  const bRate = Number(r.new_unit_rate ?? 0);
                  const aTotal = Number(r.old_total_base ?? r.old_total ?? 0);
                  const bTotal = Number(r.new_total_base ?? r.new_total ?? 0);
                  const aMinusBTotal = aTotal - bTotal;
                  const pctDiff =
                    bRate > 0 && aRate > 0
                      ? ((aRate - bRate) / bRate) * 100
                      : r.rate_delta_pct ?? null;

                  const aBasis = _basisLabel(
                    r.old_price_basis,
                    r.old_n_canonized,
                    r.old_match_code,
                  );
                  const bBasis = _basisLabel(
                    r.new_price_basis,
                    r.new_n_canonized,
                    r.new_match_code,
                  );

                  const cands: CompareCandidateItem[] =
                    (r.old_candidates && r.old_candidates.length > 0
                      ? r.old_candidates
                      : r.new_candidates) ?? [];
                  const twins = cands.filter((c) => c.canonized || c.id_twin);
                  const nonTwins = cands.filter((c) => !c.canonized && !c.id_twin);

                  const isExpanded =
                    expandAllDetails || expandedKeys.has(r.match_key);

                  // Determine where A's price sits among twin rates (Lowest / Middle / Highest)
                  const twinRateNums = twins
                    .map((tItem) => Number(tItem.rate))
                    .filter((n) => Number.isFinite(n) && n > 0)
                    .sort((x, y) => x - y);
                  let twinRankLabel: string | null = null;
                  if (twinRateNums.length >= 2 && aRate > 0) {
                    const minT = twinRateNums[0]!;
                    const maxT = twinRateNums[twinRateNums.length - 1]!;
                    if (Math.abs(minT - maxT) > 1e-3) {
                      if (Math.abs(aRate - minT) <= 0.02) {
                        twinRankLabel = 'най-ниска от близнаците';
                      } else if (Math.abs(aRate - maxT) <= 0.02) {
                        twinRankLabel = 'най-висока от близнаците';
                      } else {
                        twinRankLabel = 'средна/медианна от близнаците';
                      }
                    }
                  }

                  const descDiffers =
                    r.old_description &&
                    r.new_description &&
                    r.old_description.trim().toLowerCase() !==
                      r.new_description.trim().toLowerCase();

                  return (
                    <tr
                      key={r.match_key}
                      className={clsx(
                        'transition-colors hover:bg-surface-secondary/50',
                        selectedRowKeys.has(r.match_key) && 'bg-oe-blue/5',
                      )}
                    >
                      {/* Checkbox */}
                      <td className="px-2.5 py-3 align-top text-center">
                        <input
                          type="checkbox"
                          checked={selectedRowKeys.has(r.match_key)}
                          onChange={(e) => {
                            const next = new Set(selectedRowKeys);
                            if (e.target.checked) next.add(r.match_key);
                            else next.delete(r.match_key);
                            setSelectedRowKeys(next);
                          }}
                          className="accent-oe-blue mt-1"
                        />
                      </td>

                      {/* Ordinal + Change Badge */}
                      <td className="px-2.5 py-3 align-top">
                        <div className="font-mono text-xs font-bold text-content-primary">
                          № {r.ordinal}
                        </div>
                        <div className="mt-1">
                          <Badge variant={CHANGE_VARIANT[r.change_type]} size="sm">
                            {t(`boq.compare_ct_${r.change_type}`, {
                              defaultValue: r.change_type,
                            })}
                          </Badge>
                        </div>
                        {(cands.length > 0 || descDiffers) && (
                          <button
                            type="button"
                            onClick={() => {
                              const next = new Set(expandedKeys);
                              if (next.has(r.match_key)) next.delete(r.match_key);
                              else next.add(r.match_key);
                              setExpandedKeys(next);
                            }}
                            className="mt-1.5 inline-flex items-center gap-0.5 text-2xs font-semibold text-oe-blue hover:underline"
                          >
                            {isExpanded ? (
                              <>
                                <ChevronUp size={11} /> Скрий
                              </>
                            ) : (
                              <>
                                <ChevronDown size={11} /> Детайли ({cands.length})
                              </>
                            )}
                          </button>
                        )}
                      </td>

                      {/* Full Description + Section + Inline Twin/Candidate Inspector */}
                      <td className="px-3 py-3 align-top">
                        {r.section_title && (
                          <div className="mb-1 inline-block rounded bg-surface-tertiary px-2 py-0.5 text-2xs font-semibold text-content-secondary">
                            Раздел: {r.section_title}
                          </div>
                        )}
                        <div className="text-xs font-semibold text-content-primary leading-relaxed whitespace-normal break-words">
                          {r.old_description || r.description}
                        </div>
                        {descDiffers && (
                          <div className="mt-1 rounded border border-emerald-500/30 bg-emerald-500/5 px-2 py-1 text-2xs text-content-secondary whitespace-normal break-words">
                            <span className="font-bold text-emerald-700 dark:text-emerald-300">
                              Описание в B:{' '}
                            </span>
                            {r.new_description}
                          </div>
                        )}

                        {/* Expanded Twin & Candidate Inspector */}
                        {isExpanded && cands.length > 0 && (
                          <div className="mt-2.5 rounded-lg border border-border bg-surface-secondary/70 p-2.5 space-y-2">
                            {twins.length > 0 && (
                              <div>
                                <div className="flex items-center gap-1.5 text-2xs font-bold text-emerald-700 dark:text-emerald-300 mb-1">
                                  <Sigma size={12} />
                                  Участници в медианата / Близнаци ({twins.length}):
                                  {r.old_median != null && twins.length >= 2 && (
                                    <span className="ml-1 rounded bg-emerald-500/20 px-1.5 py-0.5 font-mono">
                                      Медиана/Зар: {fmt(r.old_median)} €
                                    </span>
                                  )}
                                </div>
                                <div className="flex flex-wrap gap-1.5">
                                  {twins.map((tw) => {
                                    const twRate = Number(tw.rate);
                                    const isPickedInA =
                                      aRate > 0 && Math.abs(twRate - aRate) <= 0.01;
                                    const isPickedInB =
                                      bRate > 0 && Math.abs(twRate - bRate) <= 0.01;
                                    return (
                                      <button
                                        key={`${tw.code}-${tw.rate}`}
                                        type="button"
                                        onClick={() =>
                                          applyRateToCurrentBoq(r, twRate)
                                        }
                                        title={`${tw.code}\n${tw.description}\nКликни, за да приложиш ${fmt(twRate)} €/${r.unit}`}
                                        className={clsx(
                                          'inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-2xs font-mono transition-all hover:scale-[1.02]',
                                          isPickedInA && isPickedInB
                                            ? 'border-emerald-600 bg-emerald-500/25 font-bold text-emerald-950 dark:text-emerald-100 ring-1 ring-emerald-500'
                                            : isPickedInA
                                              ? 'border-oe-blue bg-oe-blue/20 font-bold text-oe-blue ring-1 ring-oe-blue/50'
                                              : isPickedInB
                                                ? 'border-emerald-500 bg-emerald-500/15 font-bold text-emerald-800 dark:text-emerald-200'
                                                : 'border-border bg-surface-primary text-content-primary hover:border-oe-blue',
                                        )}
                                      >
                                        <span className="font-bold">
                                          {fmt(twRate)} €
                                        </span>
                                        <span className="text-content-tertiary truncate max-w-[150px]">
                                          {tw.code}
                                        </span>
                                        {isPickedInA && (
                                          <span className="rounded bg-oe-blue px-1 py-0.2 text-[9px] font-bold text-white">
                                            в А
                                          </span>
                                        )}
                                        {isPickedInB && (
                                          <span className="rounded bg-emerald-600 px-1 py-0.2 text-[9px] font-bold text-white">
                                            в B
                                          </span>
                                        )}
                                      </button>
                                    );
                                  })}
                                </div>
                              </div>
                            )}

                            {nonTwins.length > 0 && (
                              <div>
                                <div className="flex items-center gap-1.5 text-2xs font-semibold text-content-secondary mb-1">
                                  <Database size={11} />
                                  Други близки кандидати в корпуса — не-близнаци ({nonTwins.length}):
                                </div>
                                <div className="flex flex-wrap gap-1.5">
                                  {nonTwins.slice(0, 5).map((nt) => {
                                    const ntRate = Number(nt.rate);
                                    return (
                                      <button
                                        key={`${nt.code}-${nt.rate}`}
                                        type="button"
                                        onClick={() =>
                                          applyRateToCurrentBoq(r, ntRate)
                                        }
                                        title={`${nt.code} (${Math.round(Number(nt.score || 0) * 100)}%)\n${nt.description}\nКликни за прилагане на ${fmt(ntRate)} €`}
                                        className="inline-flex items-center gap-1.5 rounded-md border border-border-light bg-surface-primary px-2 py-0.5 text-2xs font-mono text-content-secondary hover:border-oe-blue hover:text-content-primary transition-colors"
                                      >
                                        <span className="font-bold text-content-primary">
                                          {fmt(ntRate)} €
                                        </span>
                                        <span className="truncate max-w-[160px]">
                                          {nt.description || nt.code}
                                        </span>
                                      </button>
                                    );
                                  })}
                                </div>
                              </div>
                            )}
                          </div>
                        )}
                      </td>

                      {/* Quantity + Unit */}
                      <td className="px-2.5 py-3 align-top text-right font-mono">
                        {r.old_quantity !== r.new_quantity &&
                        r.old_quantity != null &&
                        r.new_quantity != null ? (
                          <div>
                            <div className="text-oe-blue font-semibold">
                              А: {fmt(r.old_quantity)}
                            </div>
                            <div className="text-emerald-600 dark:text-emerald-400 font-semibold">
                              B: {fmt(r.new_quantity)}
                            </div>
                          </div>
                        ) : (
                          <div className="font-semibold text-content-primary">
                            {fmt(r.old_quantity ?? r.new_quantity)}
                          </div>
                        )}
                        <div className="mt-0.5 inline-block rounded bg-surface-tertiary px-1.5 py-0.5 text-2xs font-bold text-content-secondary">
                          {r.unit || '—'}
                        </div>
                      </td>

                      {/* Column A: Unit Rate + Full Provenance */}
                      <td className="px-3 py-3 align-top bg-oe-blue/[0.03] border-l border-border-light">
                        <div className="flex items-baseline justify-between gap-2">
                          <span className="font-mono text-sm font-extrabold text-content-primary tabular-nums">
                            {fmt(r.old_unit_rate)} €
                          </span>
                          {r.old_confidence && Number(r.old_confidence) > 0 && (
                            <span className="font-mono text-2xs font-bold text-oe-blue">
                              {Math.round(Number(r.old_confidence) * 100)}%
                            </span>
                          )}
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-1">
                          <span
                            className={clsx(
                              'rounded px-1.5 py-0.5 text-[10px] font-bold',
                              aBasis.tone === 'emerald' &&
                                'bg-emerald-500/20 text-emerald-800 dark:text-emerald-300',
                              aBasis.tone === 'blue' &&
                                'bg-blue-500/20 text-blue-800 dark:text-blue-300',
                              aBasis.tone === 'purple' &&
                                'bg-purple-500/20 text-purple-800 dark:text-purple-300',
                              aBasis.tone === 'amber' &&
                                'bg-amber-500/20 text-amber-800 dark:text-amber-300',
                              aBasis.tone === 'slate' &&
                                'bg-surface-tertiary text-content-secondary',
                            )}
                          >
                            {aBasis.text}
                          </span>
                          {twinRankLabel && (
                            <span className="rounded bg-surface-tertiary px-1.5 py-0.5 text-[10px] font-medium text-content-secondary">
                              {twinRankLabel}
                            </span>
                          )}
                        </div>
                        {r.old_match_code && (
                          <div
                            className="mt-1 font-mono text-2xs text-content-secondary truncate"
                            title={`${_sourceOriginBadge(r.old_match_code)}\n${r.old_match_desc ?? ''}`}
                          >
                            Източник: {_sourceOriginBadge(r.old_match_code)}
                          </div>
                        )}
                        {r.old_match_desc && (
                          <div
                            className="mt-0.5 text-2xs text-content-tertiary line-clamp-2"
                            title={r.old_match_desc}
                          >
                            „{r.old_match_desc}“
                          </div>
                        )}
                      </td>

                      {/* Column B: Unit Rate + Full Provenance */}
                      <td className="px-3 py-3 align-top bg-emerald-500/[0.03] border-l border-border-light">
                        <div className="flex items-baseline justify-between gap-2">
                          <span className="font-mono text-sm font-extrabold text-content-primary tabular-nums">
                            {fmt(r.new_unit_rate)} €
                          </span>
                          {r.new_confidence && Number(r.new_confidence) > 0 && (
                            <span className="font-mono text-2xs font-bold text-emerald-600 dark:text-emerald-400">
                              {Math.round(Number(r.new_confidence) * 100)}%
                            </span>
                          )}
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-1">
                          <span
                            className={clsx(
                              'rounded px-1.5 py-0.5 text-[10px] font-bold',
                              bBasis.tone === 'emerald' &&
                                'bg-emerald-500/20 text-emerald-800 dark:text-emerald-300',
                              bBasis.tone === 'blue' &&
                                'bg-blue-500/20 text-blue-800 dark:text-blue-300',
                              bBasis.tone === 'purple' &&
                                'bg-purple-500/20 text-purple-800 dark:text-purple-300',
                              bBasis.tone === 'amber' &&
                                'bg-amber-500/20 text-amber-800 dark:text-amber-300',
                              bBasis.tone === 'slate' &&
                                'bg-surface-tertiary text-content-secondary',
                            )}
                          >
                            {bBasis.text}
                          </span>
                        </div>
                        {r.new_match_code && (
                          <div
                            className="mt-1 font-mono text-2xs text-content-secondary truncate"
                            title={`${_sourceOriginBadge(r.new_match_code)}\n${r.new_match_desc ?? ''}`}
                          >
                            Източник: {_sourceOriginBadge(r.new_match_code)}
                          </div>
                        )}
                        {r.new_match_desc && (
                          <div
                            className="mt-0.5 text-2xs text-content-tertiary line-clamp-2"
                            title={r.new_match_desc}
                          >
                            „{r.new_match_desc}“
                          </div>
                        )}
                      </td>

                      {/* Line Totals A -> B */}
                      <td className="px-2.5 py-3 align-top text-right font-mono border-l border-border-light">
                        <div className="text-xs font-bold text-oe-blue tabular-nums">
                          А: {fmt(r.old_total_base ?? r.old_total)} €
                        </div>
                        <div className="text-xs font-bold text-emerald-600 dark:text-emerald-400 tabular-nums mt-0.5">
                          B: {fmt(r.new_total_base ?? r.new_total)} €
                        </div>
                      </td>

                      {/* Delta (A vs B) */}
                      <td className="px-2.5 py-3 align-top text-right font-mono">
                        {pctDiff != null && Math.abs(pctDiff) > 0.01 ? (
                          <>
                            <span
                              className={clsx(
                                'inline-block rounded px-1.5 py-0.5 text-xs font-extrabold tabular-nums',
                                pctDiff < 0
                                  ? 'bg-blue-500/15 text-blue-700 dark:text-blue-300'
                                  : 'bg-amber-500/15 text-amber-800 dark:text-amber-300',
                              )}
                            >
                              {pctDiff > 0 ? '+' : ''}
                              {pctDiff.toFixed(1)}%
                            </span>
                            <div
                              className={clsx(
                                'mt-1 text-2xs font-bold tabular-nums',
                                aMinusBTotal < 0
                                  ? 'text-blue-600 dark:text-blue-400'
                                  : 'text-amber-600 dark:text-amber-400',
                              )}
                            >
                              {aMinusBTotal > 0 ? '+' : ''}
                              {fmt(aMinusBTotal)} €
                            </div>
                          </>
                        ) : (
                          <span className="inline-block rounded bg-emerald-500/15 px-2 py-0.5 text-2xs font-bold text-emerald-700 dark:text-emerald-300">
                            0.0% (Равни)
                          </span>
                        )}
                      </td>

                      {/* Quick Action Buttons */}
                      <td className="px-3 py-3 align-top text-right space-y-1.5">
                        {bRate > 0 && Math.abs(aRate - bRate) > 0.005 && (
                          <button
                            type="button"
                            disabled={applyingKey != null}
                            onClick={() => applyRateToCurrentBoq(r, bRate)}
                            className="w-full rounded-md bg-emerald-600 px-2.5 py-1 text-2xs font-bold text-white shadow-sm hover:bg-emerald-500 disabled:opacity-50 transition-colors"
                          >
                            Приеми B ({fmt(bRate)} €)
                          </button>
                        )}
                        {r.old_median != null &&
                          r.old_median > 0 &&
                          Math.abs(aRate - r.old_median) > 0.005 && (
                            <button
                              type="button"
                              disabled={applyingKey != null}
                              onClick={() =>
                                applyRateToCurrentBoq(r, r.old_median!)
                              }
                              className="w-full rounded-md border border-oe-blue bg-oe-blue/10 px-2.5 py-1 text-2xs font-bold text-oe-blue hover:bg-oe-blue hover:text-white disabled:opacity-50 transition-colors"
                            >
                              Медиана ({fmt(r.old_median)} €)
                            </button>
                          )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  );
}
