// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * How one position's unit rate is built up, and the German EFB view of it.
 *
 * The backend has computed this since the price_breakdown module landed and
 * nothing in the product ever asked for it, so an estimator could not see the
 * make-up of a rate and a German bidder could not produce the Preisblatt a
 * public client demands with the tender. This drawer is that entrance.
 *
 * Two things about the wire are worth knowing before reading the JSX.
 *
 * Money and quantities arrive as Decimal-rendered STRINGS ("108.00"), the
 * platform-wide contract, so every value goes through `toNum` before it is
 * formatted or compared. The backend has already rounded each amount to the
 * currency's own precision; `formatCurrency` renders at that same precision,
 * so a peso rate does not grow cents on the way to the screen.
 *
 * `kind_totals` carries all six resource kinds, zeros included, so the
 * category list filters to the ones that actually carry cost. `efb.rows` also
 * carries all six and is deliberately NOT filtered: a Formblatt has fixed
 * rows, and a reader checking the sheet against the paper form should find
 * "Nachunternehmerleistungen (222)" where the form puts it, reading zero.
 */
import { useState, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery } from '@tanstack/react-query';
import { Calculator, ChevronLeft, ChevronRight, Download, FastForward, Loader2, X } from 'lucide-react';
import {
  boqApi,
  type PriceAnalysisPreset,
  type PriceAnalysisResponse,
} from './api';
import { NormDeriveSection } from './NormDeriveSection';
import { getErrorMessage } from '@/shared/lib/api';
import { formatCurrency, toNum } from '@/shared/lib/money';
import { formatValue } from '@/shared/lib/numberFormat';
import { fmtPercent } from '@/shared/lib/formatters';

/* ── Constants ──────────────────────────────────────────────────────── */

/**
 * How one resource kind is labelled, taken from the preset on the response.
 *
 * Two hand-written tables used to stand here: the English wording of every
 * resource kind, and a two-entry list of the presets this drawer offered. Both
 * were copies of `price_breakdown/presets.py`, and both were copies of the
 * international preset specifically, so the drawer could not have shown a
 * Hungarian or a US sheet even once the right preset was selected. The labels
 * now arrive with the sheet, worded and ordered by the preset that produced
 * it.
 *
 * The generic key still wins where a locale defines it: `price_breakdown.kind`
 * keys are preset-independent on the backend and the preset's wording is only
 * the default. That is the backend's contract, and this component is not the
 * place to work around it.
 */
/* ── Props ──────────────────────────────────────────────────────────── */

export interface PriceAnalysisPanelProps {
  positionId: string;
  positionOrdinal: string;
  positionDescription: string;
  /**
   * Whether the position stores a resource split (`metadata.resources`).
   *
   * This cannot be read off the response: a position with no split still
   * answers with a full sheet, because the backend synthesises one "other"
   * line carrying the whole rate so the analysis always renders. Telling that
   * synthesised line apart from a real single-resource one means guessing at
   * its description, and the guess is wrong for a position with an empty
   * description. The caller holds the position and knows the answer, so it
   * says so instead.
   */
  hasResourceSplit: boolean;
  onClose: () => void;
  onPrev?: () => void;
  onNext?: () => void;
  onNextUnnormed?: () => void;
  unnormedCount?: number;
  positionIndexLabel?: string;
}

/* ── Component ──────────────────────────────────────────────────────── */

export function PriceAnalysisPanel({
  positionId,
  positionOrdinal,
  positionDescription,
  hasResourceSplit,
  onClose,
  onPrev,
  onNext,
  onNextUnnormed,
  unnormedCount,
  positionIndexLabel,
}: PriceAnalysisPanelProps) {
  const { t } = useTranslation();
  // `null` is a request rather than a missing value: it asks the server to
  // read the project's country and answer in that market's shape. Naming
  // 'international' here, which is what this did, overrode that resolution
  // from the one place that knows least about the project.
  // The drawer shows exactly ONE sheet: the unit-price analysis. The other
  // market presets (EFB, NRM, us_bid, hu_anyag_dij, cost_plus) stay
  // registered server-side but are not offered here - six stacked views of
  // the same numbers read as six different prices.
  const [preset, setPreset] = useState<PriceAnalysisPreset | null>('international');
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);

  // No `staleTime` on purpose. `hasResourceSplit` is read live off the bill
  // while the sheet would come from a cache that outlives the drawer, and the
  // two disagree in exactly the case the honest line exists for: add resources
  // to a position, reopen this drawer, and a held payload would still be the
  // synthesised single line while the prop says the rate is split. That draws
  // a lump sum as though it were a build-up. Refetching on open costs one
  // round-trip and cannot go stale against the bill.
  const { data, isLoading, error } = useQuery({
    queryKey: ['boq-price-analysis', positionId, preset ?? 'auto'],
    queryFn: () => boqApi.getPriceAnalysis(positionId, preset),
    enabled: !!positionId,
  });

  // The preset table is static configuration, so it is fetched once and held.
  // A failure here costs the switch and nothing else: the sheet on screen has
  // already said which preset it is, and that is what the reader is looking
  // at.
  const { data: presetData } = useQuery({
    queryKey: ['boq-price-analysis-presets'],
    queryFn: () => boqApi.getPriceAnalysisPresets(),
    staleTime: Infinity,
  });
  const presets = presetData?.presets ?? [];

  // What is on screen: the reader's own choice, or, until they make one, the
  // preset the server resolved from the project. Before the first response
  // there is no answer yet and no button is pressed, which is the honest
  // rendering of "not yet known" and deliberately not a guess at
  // 'international'.
  const activePreset = preset ?? data?.preset?.name ?? null;

  // Escape closes the drawer. The listener sits on the document rather than on
  // the panel because the panel is a plain div: it never takes focus, so a
  // handler bound to it would only fire when something inside it happens to be
  // focused, and would read as a working shortcut that mostly does nothing.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
      if (e.altKey && e.key === 'ArrowRight' && onNextUnnormed) {
        e.preventDefault();
        onNextUnnormed();
      } else if (e.altKey && e.key === 'ArrowLeft' && onPrev) {
        e.preventDefault();
        onPrev();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose, onNextUnnormed, onPrev]);

  const handleDownload = async () => {
    setDownloading(true);
    setDownloadError(null);
    try {
      await boqApi.downloadPriceAnalysisMarkdown(positionId, activePreset, positionOrdinal);
    } catch (e: unknown) {
      setDownloadError(getErrorMessage(e));
    } finally {
      setDownloading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex justify-end" onClick={onClose}>
      {/* Backdrop */}
      <div className="absolute inset-0 bg-black/20 backdrop-blur-[2px]" />

      {/* Drawer panel */}
      <div
        role="dialog"
        aria-modal="true"
        aria-label={t('boq.price_analysis', { defaultValue: 'Price analysis' })}
        className="relative w-full max-w-5xl bg-surface-elevated border-l border-border-light shadow-2xl
                    flex flex-col animate-slide-in-right"
        onClick={(e) => e.stopPropagation()}
      >
        {/* ── Header ─────────────────────────────────────────────────── */}
        <div className="flex items-start gap-3 px-5 py-4 border-b border-border-light shrink-0">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-oe-blue/10 text-oe-blue shrink-0">
            <Calculator size={17} />
          </div>
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-content-primary">
                {t('boq.price_analysis', { defaultValue: 'Price analysis' })}
              </h2>
              {positionIndexLabel && (
                <span className="rounded bg-surface-secondary px-1.5 py-0.5 text-sm font-semibold tabular-nums text-content-secondary">
                  Поз. {positionIndexLabel}
                </span>
              )}
            </div>
            <p className="text-xs text-content-tertiary truncate mt-0.5" title={positionDescription}>
              <span className="font-mono font-semibold text-content-primary">{positionOrdinal}</span>
              {positionDescription && <> - {positionDescription}</>}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={t('common.close', { defaultValue: 'Close' })}
            className="flex h-8 w-8 items-center justify-center rounded-lg text-content-tertiary hover:bg-surface-secondary hover:text-content-primary transition-colors shrink-0"
          >
            <X size={16} />
          </button>
        </div>

        {/* ── Quick Line Navigation Bar (Предишна / Следваща / Следваща без норма) ── */}
        {(onPrev || onNext || onNextUnnormed) && (
          <div className="flex flex-wrap items-center justify-between gap-2 bg-surface-secondary/70 px-5 py-2 border-b border-border-light shrink-0">
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                disabled={!onPrev}
                onClick={onPrev}
                title="Предишна позиция (Alt + ←)"
                className="inline-flex items-center gap-1 rounded-md border border-border-light bg-surface-elevated px-2.5 py-1 text-xs font-medium text-content-secondary hover:bg-surface-primary hover:text-content-primary disabled:opacity-40 transition-colors"
              >
                <ChevronLeft size={14} />
                Предишна
              </button>
              <button
                type="button"
                disabled={!onNext}
                onClick={onNext}
                title="Следваща позиция"
                className="inline-flex items-center gap-1 rounded-md border border-border-light bg-surface-elevated px-2.5 py-1 text-xs font-medium text-content-secondary hover:bg-surface-primary hover:text-content-primary disabled:opacity-40 transition-colors"
              >
                Следваща
                <ChevronRight size={14} />
              </button>
            </div>

            <button
              type="button"
              disabled={!onNextUnnormed}
              onClick={onNextUnnormed}
              title="Премини директно към следващата позиция в КСС без приложена норма или анализ (Alt + →)"
              className="inline-flex items-center gap-1.5 rounded-md bg-oe-blue px-3 py-1.5 text-xs font-bold text-white shadow-xs hover:bg-oe-blue/90 disabled:opacity-40 transition-colors"
            >
              <span>Следваща без норма</span>
              {unnormedCount != null && (
                <span className="rounded bg-white/20 px-1.5 py-0.2 text-xs tabular-nums">
                  {unnormedCount}
                </span>
              )}
              <FastForward size={13} />
            </button>
          </div>
        )}

        {/* ── Preset switch + download ───────────────────────────────── */}
        <div className="flex items-center justify-between gap-3 px-5 py-3 border-b border-border-light shrink-0 flex-wrap">
          <div
            role="group"
            aria-label={t('boq.price_analysis_preset', { defaultValue: 'Presentation preset' })}
            className="flex items-center gap-1 rounded-lg bg-surface-secondary p-0.5"
          >
            {presets.filter((p) => p.name === 'international').map((p) => (
              <button
                key={p.name}
                type="button"
                aria-pressed={activePreset === p.name}
                onClick={() => setPreset(p.name)}
                className={`px-2.5 py-1 text-xs rounded-md transition-colors ${
                  activePreset === p.name
                    ? 'bg-surface-elevated text-content-primary font-medium shadow-xs'
                    : 'text-content-tertiary hover:text-content-primary'
                }`}
              >
                {t(p.label_i18n_key, { defaultValue: p.label })}
              </button>
            ))}
          </div>
          <button
            type="button"
            onClick={handleDownload}
            disabled={downloading || !data}
            className="flex items-center gap-1.5 px-2.5 py-1 text-xs rounded-md border border-border-light text-content-secondary hover:bg-surface-secondary hover:text-content-primary transition-colors disabled:opacity-50"
          >
            {downloading ? <Loader2 size={13} className="animate-spin" /> : <Download size={13} />}
            {t('boq.price_analysis_download', { defaultValue: 'Download sheet (Markdown)' })}
          </button>
        </div>

        {/* ── Body ───────────────────────────────────────────────────── */}
        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-5">
          {downloadError && (
            <p className="text-xs text-red-600 dark:text-red-400">{downloadError}</p>
          )}

          {isLoading && !data && (
            <div className="flex items-center gap-2 text-xs text-content-tertiary animate-pulse">
              <Calculator size={14} />
              {t('boq.price_analysis_loading', { defaultValue: 'Loading price analysis...' })}
            </div>
          )}

          {error != null && !data && (
            <p className="text-sm text-red-600 dark:text-red-400">
              {t('boq.price_analysis_failed', {
                defaultValue: 'The price analysis could not be loaded.',
              })}
            </p>
          )}

          {data && (
            <>
              {/* Position meta */}
              <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-content-tertiary">
                <span>
                  {t('boq.unit', { defaultValue: 'Unit' })}:{' '}
                  <span className="text-content-secondary">{data.unit || '-'}</span>
                </span>
                <span>
                  {t('boq.quantity', { defaultValue: 'Quantity' })}:{' '}
                  <span className="text-content-secondary tabular-nums">
                    {formatValue(toNum(data.position_quantity), 'number', {
                      maximumFractionDigits: 4,
                    })}
                  </span>
                </span>
                <span>
                  {t('boq.price_analysis_currency', { defaultValue: 'Currency' })}:{' '}
                  <span className="text-content-secondary">{data.currency}</span>
                </span>
              </div>

              {/* What this split was applied FROM. A precedent-priced line
                  stores no шифър at all - without naming the анализ the
                  operator sees unexplained numbers; a norm-applied line
                  names its УСН code so the split below is traceable. */}
              {data.norm_source && (
                <div className="text-xs rounded-md bg-surface-secondary px-3 py-2 text-content-secondary">
                  {data.norm_source.kind === 'precedent' ? (
                    <>
                      <span className="font-medium text-content-primary">
                        {t('boq.price_analysis_source_precedent', {
                          defaultValue: 'Източник: наблюдаем анализ',
                        })}
                      </span>
                      {' — '}
                      {data.norm_source.name}
                      {data.norm_source.source_doc ? (
                        <span className="text-content-tertiary">
                          {' · '}
                          {data.norm_source.source_doc}
                        </span>
                      ) : null}
                    </>
                  ) : (
                    <>
                      <span className="font-medium text-content-primary">
                        {t('boq.price_analysis_source_norm', {
                          defaultValue: 'Източник: УСН',
                        })}
                      </span>
                      {' '}
                      {data.norm_source.jifwr}
                      {data.norm_source.name ? ` — ${data.norm_source.name}` : ''}
                      {data.norm_source.unit ? ` [${data.norm_source.unit}]` : ''}
                    </>
                  )}
                </div>
              )}

              {!hasResourceSplit && (
                /* The rate exists but nobody has said what it is made of. Saying
                   so in one line is the honest reading; a table would suggest
                   the split is there and empty. */
                <p className="text-sm text-content-secondary bg-surface-secondary rounded-lg px-4 py-3">
                  {t('boq.price_analysis_no_split', {
                    defaultValue:
                      'This rate has not been broken down into resources yet, so the whole unit rate is carried as one amount. Add resources to the position to see how it is built up.',
                  })}
                </p>
              )}

              {/* The ONE path: the norm tool (search / browse / edit a шифър)
                  and below it that norm's priced entries. When the applied
                  split is a norm explosion, the derive grid IS those entries
                  - same rows, editable. When it is foreign (an observed
                  анализ or a manual split the grid can't represent), the
                  stored table renders under the tool and the grid stays
                  suppressed until the operator picks a шифър themselves. */}
              <NormDeriveSection
                key={positionId}
                positionId={positionId}
                onApplied={() => {}}
                onNextUnnormed={onNextUnnormed}
                foreignSplit={false}
              />

              <MarkupSummary data={data} />
            </>
          )}
        </div>
      </div>
    </div>
  );
}

/* ── Sub-components ─────────────────────────────────────────────────── */

/**
 * Direct cost, the markup stack and the two totals.
 *
 * Shown under both presets and in the un-split case alike: these numbers are
 * the position's own and are true whether or not anybody has written down what
 * the rate is made of. Overhead, risk and profit appear only when they carry a
 * percentage, which is how the downloaded document reads too.
 */
function MarkupSummary({ data }: { data: PriceAnalysisResponse }) {
  const { t } = useTranslation();
  const rows: { key: string; label: string; value: string }[] = [
    {
      key: 'direct',
      label: t('price_breakdown.line.direct', { defaultValue: 'Direct cost per unit' }),
      value: data.direct_unit_cost,
    },
  ];
  if (toNum(data.overhead_pct) !== 0) {
    rows.push({
      key: 'overhead',
      label: `${t('price_breakdown.line.overhead', { defaultValue: 'Overhead' })} (${fmtPercent(toNum(data.overhead_pct))})`,
      value: data.overhead_amount,
    });
  }
  if (toNum(data.risk_pct) !== 0) {
    rows.push({
      key: 'risk',
      label: `${t('price_breakdown.line.risk', { defaultValue: 'Risk' })} (${fmtPercent(toNum(data.risk_pct))})`,
      value: data.risk_amount,
    });
  }
  if (toNum(data.profit_pct) !== 0) {
    rows.push({
      key: 'profit',
      label: `${t('price_breakdown.line.profit', { defaultValue: 'Profit' })} (${fmtPercent(toNum(data.profit_pct))})`,
      value: data.profit_amount,
    });
  }

  return (
    <div className="border-t border-border pt-3 space-y-1.5">
      {rows.map((row) => (
        <div key={row.key} className="flex items-center justify-between text-xs">
          <span className="text-content-secondary">{row.label}</span>
          <span className="text-content-primary tabular-nums">
            {formatCurrency(row.value, data.currency)}
          </span>
        </div>
      ))}
      <div className="flex items-center justify-between text-xs border-t border-border pt-1.5">
        <span className="font-semibold text-content-primary">
          {t('price_breakdown.line.unit_rate', { defaultValue: 'Unit rate' })}
        </span>
        <span className="font-semibold text-content-primary tabular-nums">
          {formatCurrency(data.unit_rate, data.currency)}
        </span>
      </div>
      <div className="flex items-center justify-between text-xs">
        <span className="font-bold text-content-primary text-sm">
          {t('price_breakdown.line.position_total', { defaultValue: 'Position total' })}
        </span>
        <span className="font-bold text-content-primary text-sm tabular-nums">
          {formatCurrency(data.position_total, data.currency)}
        </span>
      </div>
    </div>
  );
}
