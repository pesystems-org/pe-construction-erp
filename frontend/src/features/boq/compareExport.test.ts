// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * compareExport — the Excel workbook must carry the SAME facts the drawer
 * shows: identical change labels, identical provenance labels, numeric cells
 * (not strings) so Excel can sort/sum, and a "Различия" sheet that contains
 * every non-unchanged row and nothing else.
 */

import { describe, it, expect } from 'vitest';
import ExcelJS from 'exceljs';
import { buildCompareWorkbook, compareExportFilename } from './compareExport';
import { CHANGE_LABEL, sourceOriginText } from './compareHelpers';
import type { BOQCompareResponse, ComparePositionRow } from './api';

function row(partial: Partial<ComparePositionRow>): ComparePositionRow {
  return {
    change_type: 'unchanged',
    match_key: 'k1',
    reference_code: null,
    ordinal: '1',
    description: 'Линия',
    unit: 'm3',
    old_quantity: '10',
    new_quantity: '10',
    old_unit_rate: '100.00',
    new_unit_rate: '100.00',
    old_total: '1000.00',
    new_total: '1000.00',
    old_total_base: '1000.00',
    new_total_base: '1000.00',
    currency: 'EUR',
    total_delta_base: '0',
    ...partial,
  };
}

const FIXTURE: BOQCompareResponse = {
  base_boq_id: 'aaaaaaaa-1111-2222-3333-444444444444',
  other_boq_id: 'bbbbbbbb-1111-2222-3333-444444444444',
  base_boq_name: 'КСС А тест',
  other_boq_name: 'КСС B тест',
  summary: {
    base_currency: 'EUR',
    added: 1,
    removed: 0,
    qty_changed: 0,
    rate_changed: 1,
    changed: 0,
    unchanged: 1,
    old_direct_cost_base: '2000.00',
    new_direct_cost_base: '2120.00',
    direct_cost_delta_base: '120.00',
    direct_cost_delta_pct: 6.0,
    paired_lines: 2,
    exact_rate_matches: 1,
    within_5_pct: 0,
    within_10_pct: 1,
    within_30_pct: 0,
    over_30_pct: 0,
    a_lower_count: 1,
    b_lower_count: 1,
  },
  rows: [
    row({
      match_key: 'same',
      ordinal: '1',
      old_price_basis: 'corpus_high',
      old_match_code: 'MPG-0ef29618',
      old_match_desc: 'Трошено-каменна възглавница',
      old_n_canonized: 10,
      new_price_basis: 'corpus_high',
      new_n_canonized: 10,
    }),
    row({
      match_key: 'diff',
      ordinal: '2',
      change_type: 'rate_changed',
      old_unit_rate: '40.88',
      new_unit_rate: '38.90',
      old_total_base: '408.80',
      new_total_base: '389.00',
      old_price_basis: 'corpus_exact',
      old_match_code: 'HRV-202610852-06x6veni-1-0',
      new_match_code: 'HRV-202610852-06x6veni-2-1',
      old_candidates: [
        {
          code: 'MPG-0ef29618',
          description: 'Трошено-каменна възглавница',
          unit: 'm3',
          rate: '26.51',
          currency: 'EUR',
          score: '0.95',
          canonized: true,
          id_twin: true,
        },
      ],
    }),
    row({
      match_key: 'added',
      ordinal: '3',
      change_type: 'added',
      old_quantity: null,
      old_unit_rate: null,
      old_total: null,
      old_total_base: null,
      new_quantity: '5',
      new_unit_rate: '12.00',
      new_total: '60.00',
      new_total_base: '60.00',
      total_delta_base: '60.00',
    }),
  ],
};

describe('compareExport', () => {
  it('test_workbook_has_summary_diff_all_and_candidates_sheets', async () => {
    const wb = await buildCompareWorkbook(FIXTURE, { generatedAt: new Date(2026, 10, 3) });
    const names = wb.worksheets.map((w) => w.name);
    expect(names).toEqual(['Резюме', 'Различия', 'Всички редове', 'Кандидати']);
  });

  it('test_diff_sheet_contains_only_changed_rows_sorted_by_delta', async () => {
    const wb = await buildCompareWorkbook(FIXTURE);
    const ws = wb.getWorksheet('Различия')!;
    // 2 non-unchanged rows (rate_changed, added); biggest |Δ стойност| first.
    expect(ws.rowCount - 1).toBe(2);
    const statuses = [2, 3].map((i) => ws.getRow(i).getCell(17).value);
    expect(statuses).toEqual([CHANGE_LABEL.rate_changed, CHANGE_LABEL.added]);
  });

  it('test_all_rows_sheet_has_every_row_with_numeric_money_cells', async () => {
    const wb = await buildCompareWorkbook(FIXTURE);
    const ws = wb.getWorksheet('Всички редове')!;
    expect(ws.rowCount - 1).toBe(3);
    const r2 = ws.getRow(3); // the rate_changed row
    expect(r2.getCell(8).value).toBe(40.88); // Ед. цена A — number, not string
    expect(r2.getCell(11).value).toBe(38.9); // Ед. цена B
    expect(typeof r2.getCell(14).value).toBe('number'); // Δ цена A−B
    expect(r2.getCell(15).value).toBeCloseTo((40.88 - 38.9) / 38.9, 6); // Δ% fraction
    expect(r2.getCell(16).value).toBeCloseTo(408.8 - 389.0, 6); // Δ стойност A−B
  });

  it('test_provenance_column_uses_the_same_labels_as_the_drawer', async () => {
    const wb = await buildCompareWorkbook(FIXTURE);
    const ws = wb.getWorksheet('Всички редове')!;
    const provA = String(ws.getRow(2).getCell(10).value);
    expect(provA).toContain('МЕДИАНА (10 близнака)');
    expect(provA).toContain(sourceOriginText('MPG-0ef29618')!); // ЕОП медиана
    expect(provA).toContain('Трошено-каменна възглавница');
    const provDiff = String(ws.getRow(3).getCell(10).value);
    expect(provDiff).toContain('Спечелена оферта (HRV-202610852-06x6veni-1-0)');
  });

  it('test_candidates_sheet_marks_twins_vs_alternatives', async () => {
    const wb = await buildCompareWorkbook(FIXTURE);
    const ws = wb.getWorksheet('Кандидати')!;
    expect(ws.rowCount - 1).toBe(1);
    const r = ws.getRow(2);
    expect(r.getCell(4).value).toBe('MPG-0ef29618');
    expect(r.getCell(9).value).toBe('близнак (медиана)');
    expect(r.getCell(10).value).toContain('ЕОП медиана');
  });

  it('test_workbook_is_a_valid_xlsx_roundtrip', async () => {
    const wb = await buildCompareWorkbook(FIXTURE);
    const buf = (await wb.xlsx.writeBuffer()) as ArrayBuffer;
    const magic = new Uint8Array(buf);
    expect(magic[0]).toBe(0x50); // PK zip magic
    const back = new ExcelJS.Workbook();
    await back.xlsx.load(buf);
    expect(back.getWorksheet('Всички редове')!.rowCount - 1).toBe(3);
  });

  it('test_filename_contains_both_boqs_and_date', () => {
    const name = compareExportFilename('Хисаря КСС', 'База v2', new Date(2026, 10, 3));
    expect(name).toBe('sravnenie-хисаря_ксс-vs-база_v2-2026-11-03.xlsx');
  });
});
