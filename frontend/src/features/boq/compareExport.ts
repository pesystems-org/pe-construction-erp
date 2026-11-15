// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Excel export for the BOQ compare studio (Feature 2).
 *
 * The on-screen drawer is dense by necessity — the workbook reorganizes the
 * SAME data (the `compareBoqs` response, nothing recomputed differently) so a
 * reviewer who never opens the drawer still gets a readable answer:
 *
 *   Sheet "Резюме"         — who is compared, totals, category counts,
 *                            accuracy buckets, and a legend of every label.
 *   Sheet "Различия"       — only lines that differ, biggest € delta first.
 *                            This is the sheet most people actually need.
 *   Sheet "Всички редове"  — every line in BOQ order with full provenance.
 *   Sheet "Кандидати"      — the corpus pools behind each price (twins that
 *                            fed the median + non-twin alternatives).
 *
 * Conventions kept identical to the drawer: the same change labels
 * (`CHANGE_LABEL`), the same mechanism/origin provenance (`basisLabel`,
 * `sourceOriginText`), and the same delta convention the grid shows —
 * Δ = A спрямо B (positive = A is more expensive).
 *
 * exceljs is imported lazily so the drawer chunk does not carry it.
 */

import type ExcelJS from 'exceljs';
import type {
  BOQCompareResponse,
  ComparePositionRow,
  CompareCandidateItem,
} from './api';
import {
  CHANGE_LABEL,
  basisLabel,
  sourceOriginText,
  toFiniteOrNull,
} from './compareHelpers';

/* ── Formatting constants ─────────────────────────────────────────── */

const HEADER_FILL = { type: 'pattern', pattern: 'solid', fgColor: { argb: 'FF1F2937' } } as const;
const HEADER_FONT = { bold: true, color: { argb: 'FFFFFFFF' } } as const;
const MONEY_FMT = '#,##0.00';
const QTY_FMT = '#,##0.####';
const PCT_FMT = '+0.0%;-0.0%;0.0%';

const FILL_GREEN = { type: 'pattern', pattern: 'solid', fgColor: { argb: 'FFD1FAE5' } } as const;
const FILL_RED = { type: 'pattern', pattern: 'solid', fgColor: { argb: 'FFFEE2E2' } } as const;
const FILL_AMBER = { type: 'pattern', pattern: 'solid', fgColor: { argb: 'FFFEF3C7' } } as const;

/** Status → soft fill, mirroring CHANGE_VARIANT badge tones. */
const STATUS_FILL: Record<string, ExcelJS.Fill | undefined> = {
  added: FILL_GREEN,
  removed: FILL_RED,
  qty_changed: FILL_AMBER,
  rate_changed: FILL_AMBER,
  changed: FILL_AMBER,
  unchanged: undefined,
};

/* ── Small value helpers ──────────────────────────────────────────── */

/** Percent delta in the drawer convention: A vs B, + means A more expensive. */
function rateDeltaPctAB(r: ComparePositionRow): number | null {
  const a = toFiniteOrNull(r.old_unit_rate);
  const b = toFiniteOrNull(r.new_unit_rate);
  if (a == null || b == null || b <= 0) return null;
  return (a - b) / b; // fraction — cell uses % number format
}

/** Line-total delta A − B in base currency, or null when a side is missing. */
function totalDeltaAB(r: ComparePositionRow): number | null {
  const a = toFiniteOrNull(r.old_total_base ?? r.old_total);
  const b = toFiniteOrNull(r.new_total_base ?? r.new_total);
  if (a == null || b == null) return null;
  return a - b;
}

/** Readable provenance sentence: mechanism + origin + matched corpus row. */
function provenanceText(
  basis: string | null | undefined,
  nCanon: number | null | undefined,
  code: string | null | undefined,
  matchDesc: string | null | undefined,
): string {
  const label = basisLabel(basis, nCanon, code).text;
  const origin = sourceOriginText(code);
  const bits = [label];
  if (origin && origin !== code) bits.push(origin);
  else if (code) bits.push(code);
  if (matchDesc) bits.push(`«${matchDesc}»`);
  return bits.join(' · ');
}

function putNum(row: ExcelJS.Row, col: number, v: number | null, fmt: string) {
  if (v == null) return;
  const cell = row.getCell(col);
  cell.value = v;
  cell.numFmt = fmt;
}

/* ── Workbook builder ─────────────────────────────────────────────── */

/**
 * Build the compare workbook. Pure function of the API response — the export
 * always contains ALL rows (the "Различия" sheet is the filtered view), never
 * whatever the drawer happens to be filtering at click time.
 */
export async function buildCompareWorkbook(
  cmp: BOQCompareResponse,
  opts: { generatedAt?: Date } = {},
): Promise<ExcelJS.Workbook> {
  const ExcelJsMod = await import('exceljs');
  const ExcelJsCtor = (ExcelJsMod.Workbook ?? ExcelJsMod.default.Workbook) as typeof ExcelJS.Workbook;
  const wb = new ExcelJsCtor();
  wb.creator = 'TenderOps ERP';
  wb.created = opts.generatedAt ?? new Date();

  const s = cmp.summary;
  const cur = s?.base_currency ?? 'EUR';
  const aName = cmp.base_boq_name || cmp.base_boq_id;
  const bName = cmp.other_boq_name || cmp.other_boq_id;

  /* ── Sheet 1: Резюме ─────────────────────────────────────────── */

  const wsSum = wb.addWorksheet('Резюме', { views: [{ state: 'frozen', ySplit: 1 }] });
  wsSum.columns = [{ width: 46 }, { width: 58 }];
  const titleRow = wsSum.addRow([`Сравнение на КСС — генерирано ${(opts.generatedAt ?? new Date()).toLocaleString('bg-BG')}`]);
  titleRow.font = { bold: true, size: 13 };
  wsSum.addRow([]);

  const aTot = toFiniteOrNull(s?.old_direct_cost_base);
  const bTot = toFiniteOrNull(s?.new_direct_cost_base);
  const totDelta = aTot != null && bTot != null ? aTot - bTot : null;
  const totPct = totDelta != null && bTot && bTot > 0 ? totDelta / bTot : null;

  const kv = (label: string, value: string) => {
    const r = wsSum.addRow([label, value]);
    r.getCell(1).font = { bold: true };
  };
  const money = (v: number | null) => (v == null ? '—' : `${v.toLocaleString('bg-BG', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${cur}`);
  const pct = (v: number | null) => (v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(2)}%`);

  kv('КСС A (база)', `${aName}  [${cmp.base_boq_id.slice(0, 8)}]`);
  kv('КСС B (сравнявана)', `${bName}  [${cmp.other_boq_id.slice(0, 8)}]`);
  kv(`Обща стойност A`, money(aTot));
  kv(`Обща стойност B`, money(bTot));
  kv('Разлика A − B', `${money(totDelta)}  (${pct(totPct)} — положително = A е по-скъпа)`);
  wsSum.addRow([]);

  const paired = s?.paired_lines ?? 0;
  kv('Редове общо', String(cmp.rows.length));
  kv('Сдвоени редове (има и в двете КСС)', String(paired));
  kv('Еднакви', String(s?.unchanged ?? 0));
  kv('Различна цена / количество / променени', `${s?.rate_changed ?? 0} / ${s?.qty_changed ?? 0} / ${s?.changed ?? 0}`);
  kv('Само в КСС A (липсват в B)', String(s?.removed ?? 0));
  kv('Само в КСС B (добавени в B)', String(s?.added ?? 0));
  wsSum.addRow([]);

  kv('Еднаква ед. цена', String(s?.exact_rate_matches ?? 0));
  kv('В рамките на ±5%', String(s?.within_5_pct ?? 0));
  kv('В рамките на ±10%', String(s?.within_10_pct ?? 0));
  kv('В рамките на ±30%', String(s?.within_30_pct ?? 0));
  kv('Отклонение над ±30%', String(s?.over_30_pct ?? 0));
  kv('A по-ниска / B по-ниска (брой редове)', `${s?.a_lower_count ?? 0} / ${s?.b_lower_count ?? 0}`);
  if (s?.pearson_r != null) kv('Корелация (Pearson r)', Number(s.pearson_r).toFixed(3));
  if (s?.median_abs_pct_diff != null) kv('Медиана |Δ%| по редове', `${Number(s.median_abs_pct_diff).toFixed(1)}%`);
  if (s?.mean_abs_pct_diff != null) kv('Средно |Δ%| по редове', `${Number(s.mean_abs_pct_diff).toFixed(1)}%`);
  wsSum.addRow([]);

  const leg = wsSum.addRow(['Легенда — статуси', '']);
  leg.font = { bold: true };
  (Object.keys(CHANGE_LABEL) as (keyof typeof CHANGE_LABEL)[]).forEach((k) => {
    wsSum.addRow([CHANGE_LABEL[k], '']);
  });
  wsSum.addRow(['Легенда — произход', '']);
  wsSum.addRow(['МЕДИАНА (n близнака)', 'цената е медиана на n сдвоени пазарни оферти/тръжни цени за същата дейност']);
  wsSum.addRow(['ЗАР 50/50 (2 близнака)', 'две различни оферти — избрана е наблюдавана (не средна)']);
  wsSum.addRow(['1 БЛИЗНАК (директна)', 'единствена сдвоена цена, приложена директно']);
  wsSum.addRow(['КОРПУС (точно / кандидат)', 'цена от корпуса без медианен пул']);
  wsSum.addRow(['ОРИГИНАЛ / ИМПОРТ', 'цена от файла/зададена ръчно, не от сравнение']);

  /* ── Sheets 2+3: Различия / Всички редове ────────────────────── */

  const lineColumns: { header: string; key: string; width: number }[] = [
    { header: 'Поз A', key: 'ordA', width: 8 },
    { header: 'Поз B', key: 'ordB', width: 8 },
    { header: 'Раздел', key: 'section', width: 22 },
    { header: 'Описание', key: 'desc', width: 55 },
    { header: 'Кол-во A', key: 'qtyA', width: 12 },
    { header: 'Кол-во B', key: 'qtyB', width: 12 },
    { header: 'М.ед.', key: 'unit', width: 8 },
    { header: `Ед. цена A (${cur})`, key: 'rateA', width: 13 },
    { header: `Стойност A (${cur})`, key: 'totA', width: 14 },
    { header: 'Произход A', key: 'provA', width: 46 },
    { header: `Ед. цена B (${cur})`, key: 'rateB', width: 13 },
    { header: `Стойност B (${cur})`, key: 'totB', width: 14 },
    { header: 'Произход B', key: 'provB', width: 46 },
    { header: 'Δ цена A−B', key: 'dRate', width: 11 },
    { header: 'Δ % (A спр. B)', key: 'dPct', width: 12 },
    { header: `Δ стойност A−B (${cur})`, key: 'dTot', width: 15 },
    { header: 'Статус', key: 'status', width: 17 },
  ];

  const fillLines = (wsName: string, rows: ComparePositionRow[]) => {
    const ws = wb.addWorksheet(wsName, {
      views: [{ state: 'frozen', ySplit: 1 }],
    });
    ws.columns = lineColumns.map((c) => ({ header: c.header, key: c.key, width: c.width }));
    const head = ws.getRow(1);
    head.font = HEADER_FONT;
    head.fill = HEADER_FILL;
    head.alignment = { vertical: 'middle', wrapText: true };
    head.height = 28;
    ws.autoFilter = { from: 'A1', to: 'Q1' };

    for (const r of rows) {
      const row = ws.addRow({
        ordA: r.old_ordinal ?? r.ordinal ?? '',
        ordB: r.new_ordinal ?? '',
        section: r.section_title ?? '',
        desc: r.old_description || r.description || '',
        unit: r.unit ?? '',
        provA: provenanceText(r.old_price_basis, r.old_n_canonized, r.old_match_code, r.old_match_desc),
        provB: provenanceText(r.new_price_basis, r.new_n_canonized, r.new_match_code, r.new_match_desc),
        status: CHANGE_LABEL[r.change_type] ?? r.change_type,
      });
      putNum(row, 5, toFiniteOrNull(r.old_quantity), QTY_FMT);
      putNum(row, 6, toFiniteOrNull(r.new_quantity), QTY_FMT);
      putNum(row, 8, toFiniteOrNull(r.old_unit_rate), MONEY_FMT);
      putNum(row, 9, toFiniteOrNull(r.old_total_base ?? r.old_total), MONEY_FMT);
      putNum(row, 11, toFiniteOrNull(r.new_unit_rate), MONEY_FMT);
      putNum(row, 12, toFiniteOrNull(r.new_total_base ?? r.new_total), MONEY_FMT);

      const dPct = rateDeltaPctAB(r);
      const dTot = totalDeltaAB(r);
      const a = toFiniteOrNull(r.old_unit_rate);
      const b = toFiniteOrNull(r.new_unit_rate);
      putNum(row, 14, a != null && b != null ? a - b : null, MONEY_FMT);
      putNum(row, 15, dPct, PCT_FMT);
      putNum(row, 16, dTot, MONEY_FMT);

      // Description cell carries the B-side wording when it genuinely differs
      // (same convention as the drawer's green sub-row).
      if (
        r.new_description &&
        r.old_description &&
        r.new_description.trim().toLowerCase() !== r.old_description.trim().toLowerCase()
      ) {
        row.getCell(4).value = `${r.old_description}\n— в B: ${r.new_description}`;
      }
      row.getCell(4).alignment = { wrapText: true, vertical: 'top' };
      row.getCell(10).alignment = { wrapText: true, vertical: 'top' };
      row.getCell(13).alignment = { wrapText: true, vertical: 'top' };

      // Δ% cell tint: red >30% deviation, amber >10% — the drawer's attention scale.
      if (dPct != null) {
        const c = row.getCell(15);
        if (Math.abs(dPct) > 0.3) c.fill = FILL_RED;
        else if (Math.abs(dPct) > 0.1) c.fill = FILL_AMBER;
      }
      const stFill = STATUS_FILL[r.change_type];
      if (stFill) row.getCell(17).fill = stFill;
    }
    return ws;
  };

  const diffRows = cmp.rows
    .filter((r) => r.change_type !== 'unchanged')
    .sort(
      (x, y) =>
        Math.abs(totalDeltaAB(y) ?? 0) - Math.abs(totalDeltaAB(x) ?? 0),
    );
  fillLines('Различия', diffRows);
  fillLines('Всички редове', cmp.rows);

  /* ── Sheet 4: Кандидати (corpus pools behind the prices) ──────── */

  const wsC = wb.addWorksheet('Кандидати', { views: [{ state: 'frozen', ySplit: 1 }] });
  wsC.columns = [
    { header: 'Поз A', width: 8 },
    { header: 'Описание на позицията', width: 44 },
    { header: 'Страна', width: 7 },
    { header: 'Код', width: 24 },
    { header: 'Описание на кандидата', width: 55 },
    { header: 'М.ед.', width: 8 },
    { header: `Цена (${cur})`, width: 12 },
    { header: 'Скор', width: 8 },
    { header: 'Роля', width: 16 },
    { header: 'Произход', width: 26 },
  ];
  const cHead = wsC.getRow(1);
  cHead.font = HEADER_FONT;
  cHead.fill = HEADER_FILL;
  wsC.autoFilter = { from: 'A1', to: 'J1' };

  const pushCands = (r: ComparePositionRow, side: 'A' | 'B', cands: CompareCandidateItem[]) => {
    for (const cd of cands) {
      const row = wsC.addRow([
        r.old_ordinal ?? r.ordinal ?? '',
        (r.old_description || r.description || '').slice(0, 160),
        side,
        cd.code,
        cd.description,
        cd.unit,
      ]);
      putNum(row, 7, toFiniteOrNull(cd.rate), MONEY_FMT);
      putNum(row, 8, toFiniteOrNull(cd.score), '0.00');
      row.getCell(9).value = cd.canonized || cd.id_twin ? 'близнак (медиана)' : 'алтернатива';
      row.getCell(10).value = sourceOriginText(cd.code) ?? '';
      row.getCell(5).alignment = { wrapText: true, vertical: 'top' };
    }
  };
  for (const r of cmp.rows) {
    if (r.old_candidates?.length) pushCands(r, 'A', r.old_candidates);
    if (r.new_candidates?.length) pushCands(r, 'B', r.new_candidates);
  }

  return wb;
}

/* ── Filename + download ──────────────────────────────────────────── */

export function compareExportFilename(
  aName: string,
  bName: string,
  date: Date = new Date(),
): string {
  const slug = (s: string) =>
    (s || 'kss')
      .replace(/[^\p{L}\p{N}]+/gu, '_')
      .replace(/_+/g, '_')
      .replace(/^_|_$/g, '')
      .toLowerCase() || 'kss';
  const yyyy = date.getFullYear();
  const mm = String(date.getMonth() + 1).padStart(2, '0');
  const dd = String(date.getDate()).padStart(2, '0');
  return `sravnenie-${slug(aName)}-vs-${slug(bName)}-${yyyy}-${mm}-${dd}.xlsx`;
}

function triggerDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

/** Build + download the workbook in one call (the toolbar button path). */
export async function exportCompareToExcel(cmp: BOQCompareResponse): Promise<void> {
  const wb = await buildCompareWorkbook(cmp);
  const buf = (await wb.xlsx.writeBuffer()) as ArrayBuffer;
  triggerDownload(
    new Blob([buf], {
      type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    }),
    compareExportFilename(cmp.base_boq_name, cmp.other_boq_name),
  );
}
