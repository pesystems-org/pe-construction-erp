// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// Price-entry regression: PATCHing only `unit_rate` must never disturb the
// row's description, quantity, unit, ordinal, numbering or resources —
// on the optimistic merge AND on the authoritative server splice.
// The earlier "entering a price wiped the line" report traced to this seam:
// onMutate merges { ...pos, ...data } and onSuccess splices
// normalizePosition(response); both must keep every untouched field.

import type { ICellRendererParams } from 'ag-grid-community';
import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { Position } from '../api';
import { normalizePosition } from '../api';
import { OrdinalCellRenderer } from './cellRenderers';

const t = (k: string, o?: Record<string, string | number>) => (o?.defaultValue as string) ?? k;

function renderOrdinal(data: Record<string, unknown>, value: string, ctx: Record<string, unknown>) {
  const params = {
    data: { id: 'p1', validation_status: 'pending', ...data },
    value,
    context: { t, ...ctx },
  } as unknown as ICellRendererParams;
  return render(<OrdinalCellRenderer {...params} />);
}

/** Mirrors the onMutate optimistic update in BOQEditorPage. */
function optimisticMerge(pos: Position, data: Partial<Position>): Position {
  const next = { ...pos, ...data } as Position;
  if ('quantity' in data || 'unit_rate' in data) {
    next.total = (Number(next.quantity) || 0) * (Number(next.unit_rate) || 0);
  }
  return next;
}

const base: Position = {
  id: 'p1',
  boq_id: 'b1',
  parent_id: null,
  ordinal: '15.18',
  description: 'Грунд преди хидроизолация по дъно и стени басейн и преливен улей',
  unit: 'м2',
  quantity: 941.143,
  unit_rate: 16.7704,
  total: 941.143 * 16.7704,
  classification: {},
  source: 'manual',
  validation_status: 'pending',
  sort_order: 190,
  metadata: {
    resources: [
      { name: 'Грунд', unit: 'кг', quantity: 0.4, unit_rate: 2.5 },
      { name: 'Работник', unit: 'чч', quantity: 0.11, unit_rate: 6.14 },
    ],
  },
} as unknown as Position;

describe('rate-only edit preserves the row', () => {
  it('optimistic merge changes only unit_rate and derived total', () => {
    const next = optimisticMerge(base, { unit_rate: 42.5 });
    expect(next.unit_rate).toBe(42.5);
    expect(next.total).toBeCloseTo(941.143 * 42.5, 4);
    expect(next.description).toBe(base.description);
    expect(next.quantity).toBe(base.quantity);
    expect(next.unit).toBe('м2');
    expect(next.ordinal).toBe('15.18');
    expect((next.metadata as { resources: unknown[] }).resources).toHaveLength(2);
  });

  it('normalizePosition on the PATCH response keeps every display field', () => {
    // The API answers with Decimal strings and the `metadata_` alias.
    const serverRow = {
      ...base,
      unit_rate: '42.5000',
      total: '39971.2072',
      quantity: '941.1430',
      version: 1,
      metadata: undefined,
      metadata_: base.metadata,
    } as unknown as Position;
    const norm = normalizePosition(serverRow);
    expect(norm.unit_rate).toBe(42.5);
    expect(norm.quantity).toBeCloseTo(941.143, 4);
    expect(norm.total).toBeCloseTo(39971.2072, 4);
    expect(norm.description).toBe(base.description);
    expect(norm.ordinal).toBe('15.18');
    expect(norm.unit).toBe('м2');
    const meta = norm.metadata as { resources: { unit_rate: number; quantity: number; total: number }[] };
    expect(meta.resources).toHaveLength(2);
    expect(meta.resources[0]!.unit_rate).toBe(2.5);
    expect(meta.resources[0]!.total).toBeCloseTo(0.4 * 2.5, 6);
  });

  it('edited row keeps its sequential number and quick-action chips', () => {
    // Bare numeric imported ordinal → the qty-line sequence paints instead.
    const bare = { ...base, ordinal: '18' };
    const edited = optimisticMerge(bare, { unit_rate: 42.5 });
    const qtySeqById = new Map([[edited.id, 7]]);
    const { getByTestId } = renderOrdinal(
      { ...edited, id: edited.id },
      '18',
      { qtySeqById, onAiPriceLookup: () => {}, onPriceAnalysis: () => {} },
    );
    expect(getByTestId('boq-ordinal-number').textContent).toBe('7');
    expect(getByTestId('boq-line-ai-price')).toBeTruthy();
    expect(getByTestId('boq-line-price-analysis')).toBeTruthy();
  });

  it('structured ordinal survives a rate edit verbatim', () => {
    const structured = { ...base, ordinal: '268.18', description: base.description };
    const edited = optimisticMerge(structured, { unit_rate: 42.5 });
    const { getByTestId } = renderOrdinal(
      { ...edited, id: edited.id },
      '268.18',
      { qtySeqById: new Map([[edited.id, 3]]) },
    );
    expect(getByTestId('boq-ordinal-number').textContent).toBe('268.18');
  });
});
