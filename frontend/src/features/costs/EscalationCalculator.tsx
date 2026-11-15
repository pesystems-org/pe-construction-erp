// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { useState, useMemo, useCallback } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { TrendingUp, Calculator, Info } from 'lucide-react';
import clsx from 'clsx';
import { fmtPercent, fmtFixed } from '@/shared/lib/formatters';
import { getNumberLocale } from '@/stores/usePreferencesStore';
import { apiGet } from '@/shared/lib/api';
import { useIsPrivileged } from '@/stores/useAuthStore';

/* ── Escalation sources (2026-10-29) ────────────────────────────────────
   The foreign CWICR tables (DE/AT/CH/UK/US/EU) were removed per operator
   ruling - this rig works the Bulgarian corpus, so the only honest index
   is the corpus's own measured drift (LOCAL, served by
   /v1/costs/escalation-index/) or an explicit manual rate. No invented
   numbers: LOCAL reports unavailable when the corpus lacks multi-year
   evidence. Both options are active for privileged accounts only. */

const YEARS = Array.from({ length: 11 }, (_, i) => 2020 + i); // 2020-2030

interface EscalationCalculatorProps {
  /** Base amount to escalate */
  baseAmount?: number;
  /** Callback when escalated amount is computed */
  onApply?: (escalatedAmount: number, factor: number) => void;
  className?: string;
}

export function EscalationCalculator({
  baseAmount: propBaseAmount,
  onApply,
  className,
}: EscalationCalculatorProps) {
  const { t } = useTranslation();
  const isPrivileged = useIsPrivileged();
  const [region, setRegion] = useState('LOCAL');
  const [baseYear, setBaseYear] = useState(2023);
  const [targetYear, setTargetYear] = useState(2026);
  const [manualRate, setManualRate] = useState<string>('');
  const [useManual, setUseManual] = useState(false);
  const [amount, setAmount] = useState(propBaseAmount?.toString() || '100000');

  const baseAmountNum = useMemo(() => parseFloat(amount) || 0, [amount]);

  // Local corpus index - measured YoY drift served by the backend. When
  // the corpus has no multi-year evidence it answers available:false and
  // the UI steers the user to the manual rate rather than fabricating one.
  const { data: localIndex } = useQuery({
    queryKey: ['costs', 'escalation-index'],
    queryFn: () =>
      apiGet<{ available: boolean; rates: Record<string, number>; pairs_measured: number; note: string }>(
        '/v1/costs/escalation-index/',
      ),
    retry: false,
    staleTime: 10 * 60_000,
  });
  const manualSelected = region === 'MANUAL';

  /** Calculate compound escalation factor between base and target year. */
  const escalation = useMemo(() => {
    if (baseYear >= targetYear) {
      return { factor: 1, yearlyRates: [] as { year: number; rate: number }[] };
    }

    const localRates = localIndex?.available ? localIndex.rates : undefined;
    const yearlyRates: { year: number; rate: number }[] = [];
    let factor = 1;

    for (let y = baseYear; y < targetYear; y++) {
      const yearKey = String(y);
      let rate: number;

      if ((manualSelected || useManual) && manualRate) {
        rate = parseFloat(manualRate) || 0;
      } else if (localRates) {
        // Measured corpus drift for that year; fall back to the latest
        // measured year when the target range runs past the evidence.
        const knownYears = Object.keys(localRates).sort();
        const lastKnown = knownYears[knownYears.length - 1];
        rate = localRates[yearKey] ?? (lastKnown ? localRates[lastKnown]! : 0);
      } else {
        rate = parseFloat(manualRate) || 0;
      }

      factor *= 1 + rate / 100;
      yearlyRates.push({ year: y, rate });
    }

    return { factor, yearlyRates };
  }, [baseYear, targetYear, region, useManual, manualRate, manualSelected, localIndex]);

  const escalatedAmount = useMemo(
    () => Math.round(baseAmountNum * escalation.factor * 100) / 100,
    [baseAmountNum, escalation.factor],
  );

  const totalPctChange = useMemo(
    () => fmtFixed((escalation.factor - 1) * 100, 1),
    [escalation.factor],
  );

  // Whole amounts in the reader's language. The locale is read per call rather
  // than captured in a memoised formatter: switching language re-renders this
  // panel but does not remount it, so a formatter made on mount would keep the
  // separators of the language the panel opened in.
  const fmt = useCallback(
    (n: number) => n.toLocaleString(getNumberLocale(), { minimumFractionDigits: 0, maximumFractionDigits: 0 }),
    [],
  );

  const handleApply = useCallback(() => {
    onApply?.(escalatedAmount, escalation.factor);
  }, [onApply, escalatedAmount, escalation.factor]);

  return (
    <div className={clsx('rounded-xl border border-border bg-surface-primary p-5', className)}>
      {/* Header */}
      <div className="flex items-center gap-2 mb-4">
        <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-amber-100 dark:bg-amber-900/30">
          <TrendingUp size={16} className="text-amber-600" />
        </div>
        <div>
          <h3 className="text-sm font-semibold text-content-primary">
            {t('costs.escalation_calculator', { defaultValue: 'Cost Escalation Calculator' })}
          </h3>
          <p className="text-2xs text-content-tertiary">
            {t('costs.escalation_desc', {
              defaultValue: 'Adjust costs for inflation using published construction indices',
            })}
          </p>
        </div>
      </div>

      {/* Controls */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 mb-4">
        {/* Region */}
        <div>
          <label className="block text-2xs font-medium text-content-secondary mb-1">
            {t('common.region', { defaultValue: 'Region' })}
          </label>
          <select
            value={region}
            onChange={(e) => setRegion(e.target.value)}
            disabled={!isPrivileged}
            className="w-full h-8 rounded-md border border-border bg-surface-primary px-2 text-xs text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue/30 disabled:opacity-50"
          >
            <option value="LOCAL">
              {t('costs.local_corpus', { defaultValue: 'Локален корпус' })}
            </option>
            <option value="MANUAL">
              {t('costs.manual_rate_option', { defaultValue: 'Ръчна ставка' })}
            </option>
          </select>
          {!isPrivileged && (
            <p className="mt-1 text-2xs text-content-tertiary">
              {t('costs.admin_only', { defaultValue: 'само за администратори' })}
            </p>
          )}
          {isPrivileged && !manualSelected && localIndex && !localIndex.available && (
            <p className="mt-1 text-2xs text-amber-600">
              {localIndex.note}
            </p>
          )}
        </div>

        {/* Base year */}
        <div>
          <label className="block text-2xs font-medium text-content-secondary mb-1">
            {t('costs.base_year', { defaultValue: 'Base year' })}
          </label>
          <select
            value={baseYear}
            onChange={(e) => setBaseYear(Number(e.target.value))}
            className="w-full h-8 rounded-md border border-border bg-surface-primary px-2 text-xs text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue/30"
          >
            {YEARS.map((y) => (
              <option key={y} value={y}>
                {y}
              </option>
            ))}
          </select>
        </div>

        {/* Target year */}
        <div>
          <label className="block text-2xs font-medium text-content-secondary mb-1">
            {t('costs.target_year', { defaultValue: 'Target year' })}
          </label>
          <select
            value={targetYear}
            onChange={(e) => setTargetYear(Number(e.target.value))}
            className="w-full h-8 rounded-md border border-border bg-surface-primary px-2 text-xs text-content-primary focus:outline-none focus:ring-2 focus:ring-oe-blue/30"
          >
            {YEARS.map((y) => (
              <option key={y} value={y}>
                {y}
              </option>
            ))}
          </select>
        </div>

        {/* Amount */}
        <div>
          <label className="block text-2xs font-medium text-content-secondary mb-1">
            {t('costs.base_amount', { defaultValue: 'Base amount' })}
          </label>
          <input
            type="number"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
            className="w-full h-8 rounded-md border border-border bg-surface-primary px-2 text-xs text-content-primary tabular-nums focus:outline-none focus:ring-2 focus:ring-oe-blue/30"
          />
        </div>
      </div>

      {/* Manual rate override */}
      <div className="flex items-center gap-3 mb-4 p-2 rounded-lg bg-surface-secondary/50">
        <label className="flex items-center gap-2 text-xs text-content-secondary cursor-pointer">
          <input
            type="checkbox"
            checked={manualSelected || useManual}
            disabled={!isPrivileged || manualSelected}
            onChange={(e) => setUseManual(e.target.checked)}
            className="rounded border-border text-oe-blue focus:ring-oe-blue/30 disabled:opacity-50"
          />
          {t('costs.manual_rate', { defaultValue: 'Ръчна ставка (% год.)' })}
        </label>
        {(manualSelected || useManual) && (
          <input
            type="number"
            step="0.1"
            value={manualRate}
            disabled={!isPrivileged}
            onChange={(e) => setManualRate(e.target.value)}
            placeholder="5.0"
            className="w-20 h-7 rounded-md border border-border bg-surface-primary px-2 text-xs text-content-primary tabular-nums focus:outline-none focus:ring-2 focus:ring-oe-blue/30"
          />
        )}
      </div>

      {/* Year-by-year breakdown */}
      {escalation.yearlyRates.length > 0 && (
        <div className="mb-4">
          <div className="flex items-center gap-1.5 mb-2">
            <span className="text-2xs font-medium text-content-secondary uppercase tracking-wide">
              {t('costs.yearly_breakdown', { defaultValue: 'Year-by-year breakdown' })}
            </span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {escalation.yearlyRates.map(({ year, rate }) => (
              <div
                key={year}
                className="flex items-center gap-1 rounded-md bg-surface-secondary px-2 py-1"
              >
                <span className="text-2xs text-content-tertiary">{year}</span>
                <span className="text-2xs font-medium text-amber-600">+{fmtPercent(rate)}</span>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Result */}
      <div className="rounded-lg border border-amber-200 dark:border-amber-800/50 bg-amber-50/50 dark:bg-amber-900/10 p-4">
        <div className="grid grid-cols-3 gap-4">
          <div>
            <p className="text-2xs text-content-tertiary mb-0.5">
              {t('costs.base_cost', { defaultValue: 'Base cost' })} ({baseYear})
            </p>
            <p className="text-sm font-semibold text-content-primary tabular-nums">
              {fmt(baseAmountNum)}
            </p>
          </div>
          <div className="text-center">
            <p className="text-2xs text-content-tertiary mb-0.5">
              {t('costs.escalation_factor', { defaultValue: 'Factor' })}
            </p>
            <p className="text-sm font-semibold text-amber-600 tabular-nums">
              {fmtFixed(escalation.factor, 4)}x
              <span className="text-2xs ml-1">(+{totalPctChange}%)</span>
            </p>
          </div>
          <div className="text-right">
            <p className="text-2xs text-content-tertiary mb-0.5">
              {t('costs.escalated_cost', { defaultValue: 'Escalated cost' })} ({targetYear})
            </p>
            <p className="text-sm font-bold text-content-primary tabular-nums">
              {fmt(escalatedAmount)}
            </p>
          </div>
        </div>
      </div>

      {/* Info + Apply */}
      <div className="flex items-center justify-between mt-3">
        <div className="flex items-center gap-1 text-2xs text-content-tertiary">
          <Info size={11} />
          <span>
            {t('costs.escalation_disclaimer', {
              defaultValue: 'Based on published indices. Verify with project-specific data.',
            })}
          </span>
        </div>
        {onApply && (
          <button
            onClick={handleApply}
            disabled={baseYear >= targetYear}
            className="flex items-center gap-1.5 rounded-md bg-oe-blue px-3 py-1.5 text-xs font-medium text-white hover:bg-oe-blue-hover disabled:opacity-50 transition-colors"
          >
            <Calculator size={13} />
            {t('costs.apply_escalation', { defaultValue: 'Apply' })}
          </button>
        )}
      </div>
    </div>
  );
}
