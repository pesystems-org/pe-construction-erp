// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Pure presentation helpers for the Feature 2 line-level BOQ compare.
 *
 * The classification itself (added / removed / qty / rate / delta) is
 * computed authoritatively on the backend with exact Decimal + FX
 * rebase. These helpers only shape the already-classified rows for the
 * drawer (filtering + change-type → Badge variant + signed-number
 * formatting) so the UI stays a thin, well-tested view.
 */

import type { ComparePositionRow, CompareChangeType } from './api';

export type BadgeVariant = 'neutral' | 'blue' | 'success' | 'warning' | 'error';

/** Stable change-type → Badge variant map (single source of truth). */
export const CHANGE_VARIANT: Record<CompareChangeType, BadgeVariant> = {
  added: 'success',
  removed: 'error',
  qty_changed: 'warning',
  rate_changed: 'warning',
  changed: 'warning',
  unchanged: 'neutral',
};

/**
 * Human-readable change labels (Bulgarian, self-explanatory). Shared by the
 * drawer badge fallback and the Excel export so both surfaces call the same
 * state by the same name — a row that is "Само в КСС B" on screen is never
 * "added" in the spreadsheet.
 */
export const CHANGE_LABEL: Record<CompareChangeType, string> = {
  added: 'Само в КСС B',
  removed: 'Само в КСС A',
  qty_changed: 'Различно количество',
  rate_changed: 'Различна цена',
  changed: 'Променена',
  unchanged: 'Еднаква',
};

/**
 * How the applied rate was picked — the mechanism label shown next to every
 * price. `nCanon` is the twin-pool size (median voters); the basis/code
 * fallback covers lines priced without a canonized pool.
 */
export function basisLabel(
  basis: string | null | undefined,
  nCanon: number | null | undefined,
  code: string | null | undefined,
): { text: string; tone: 'emerald' | 'blue' | 'amber' | 'purple' | 'slate' } {
  const b = (basis ?? '').toLowerCase();
  const n = nCanon ?? 0;
  if (n >= 3) {
    return { text: `МЕДИАНА (${n} близнака)`, tone: 'emerald' };
  }
  if (n === 2) {
    return { text: `ЗАР 50/50 (2 близнака)`, tone: 'blue' };
  }
  if (n === 1) {
    return { text: `1 БЛИЗНАК (директна)`, tone: 'purple' };
  }
  if (b.includes('corpus') || code) {
    return { text: b === 'corpus_exact' ? 'КОРПУС (точно)' : 'КОРПУС (кандидат)', tone: 'blue' };
  }
  if (b.includes('manual') || b.includes('import') || b.includes('excel')) {
    return { text: 'ОРИГИНАЛ / ИМПОРТ', tone: 'amber' };
  }
  return { text: basis || 'ЗАДАДЕНА ЦЕНА', tone: 'slate' };
}

/**
 * Where a matched corpus code came from — the provenance origin. Covers every
 * prefix family actually present in `oe_costs_item` (measured 2026-11-03):
 * MPG eop_median_v1 ~150k, HRV/TND/EDP/HLD/SEK won_or_filed_tender ~103k,
 * MAN manual_entry, T12/OE cwicr, DEL/OPR operator_pricelist.
 */
export function sourceOriginText(code: string | null | undefined): string | null {
  if (!code) return null;
  if (code.startsWith('MPG-')) return `ЕОП медиана (${code})`;
  if (code.startsWith('HRV-')) return `Спечелена оферта (${code})`;
  if (code.startsWith('T4M-') || code.startsWith('T624-') || code.startsWith('TND-'))
    return `Тръжна оферта ЕОП (${code})`;
  if (code.startsWith('EDP-')) return `ЕОП Архив (${code})`;
  if (code.startsWith('HLD-')) return `Тръжна оферта (${code})`;
  if (code.startsWith('SEK-')) return `СЕК норма (${code})`;
  if (code.startsWith('MAN-')) return `Ръчно въведена цена (${code})`;
  if (code.startsWith('HS')) return `Хидрострой оферта (${code})`;
  if (code.startsWith('IMPORT-')) return `Еталонна КСС (${code})`;
  if (code.startsWith('BLD-')) return `Пазарен каталог (${code})`;
  if (code.startsWith('T12-') || code.startsWith('OE-')) return `CWICR (${code})`;
  if (code.startsWith('DEL-') || code.startsWith('OPR-')) return `Прайслист (${code})`;
  return code;
}

/**
 * Filter compare rows for display. When `hideUnchanged` is true the
 * `unchanged` lines are dropped — every other class is always kept so a
 * removed/added line never disappears.
 */
export function filterCompareRows(
  rows: ComparePositionRow[],
  hideUnchanged: boolean,
): ComparePositionRow[] {
  if (!hideUnchanged) return rows;
  return rows.filter((r) => r.change_type !== 'unchanged');
}

/**
 * Parse a backend decimal *string* into a finite number, or `null` when
 * it is absent / non-finite. Money/qty fields arrive as exact strings
 * (e.g. `"1234.5600"`) so the grid never float-drifts; the drawer only
 * needs a number for locale formatting + sign.
 */
export function toFiniteOrNull(v: string | null | undefined): number | null {
  if (v == null || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** Sign of a base-currency delta string: 1 / -1 / 0 (0 also for nullish). */
export function deltaSign(v: string | null | undefined): -1 | 0 | 1 {
  const n = toFiniteOrNull(v);
  if (n == null || n === 0) return 0;
  return n > 0 ? 1 : -1;
}

/**
 * Whether a given column should render an old→new pair (vs a single
 * value). Quantity is paired on `qty_changed`/`changed`; rate on
 * `rate_changed`/`changed`.
 */
export function showsPair(
  changeType: CompareChangeType,
  column: 'qty' | 'rate',
): boolean {
  if (column === 'qty') {
    return changeType === 'qty_changed' || changeType === 'changed';
  }
  return changeType === 'rate_changed' || changeType === 'changed';
}
