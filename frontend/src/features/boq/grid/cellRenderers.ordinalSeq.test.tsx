// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// Working line numbers + per-line quick actions on the ordinal cell.
// The visible tag counts ONLY quantity-bearing leaf lines (1, 2, 3 …) —
// an imported KCC numbers its header/qty-less rows too, which is why the
// first real item used to display "3". The AI-confidence chip moved off
// this cell onto the description text; the freed space carries the dimmed
// "Цена ИИ" / "А.Ц." chips that wake only on the directly clicked line
// (checkbox selection must NOT light them).

import type { ICellRendererParams } from 'ag-grid-community';
import { fireEvent, render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { DescriptionCellRenderer, OrdinalCellRenderer } from './cellRenderers';

const t = (k: string, o?: Record<string, string | number>) => (o?.defaultValue as string) ?? k;

function renderOrdinal(
  data: Record<string, unknown>,
  value: string,
  context: Record<string, unknown> = {},
) {
  const params = {
    data: { id: 'p1', validation_status: 'pending', ...data },
    value,
    context: { t, ...context },
  } as unknown as ICellRendererParams;
  return render(<OrdinalCellRenderer {...params} />);
}

function renderDescription(
  data: Record<string, unknown>,
  value: string,
  context: Record<string, unknown> = {},
) {
  const params = {
    data: { id: 'p1', validation_status: 'pending', ...data },
    value,
    context: { t, ...context },
  } as unknown as ICellRendererParams;
  return render(<DescriptionCellRenderer {...params} />);
}

describe('working line number on the ordinal cell', () => {
  it('paints the qty-sequence number, not the imported ordinal', () => {
    const qtySeqById = new Map([['p1', 1]]);
    const { getByTestId } = renderOrdinal(
      { quantity: 1370.31 },
      '3',
      { qtySeqById },
    );
    expect(getByTestId('boq-ordinal-number').textContent).toBe('1');
  });

  it('numbers consecutive qty lines 1..N regardless of source ordinals', () => {
    const qtySeqById = new Map([['p1', 2]]);
    const { getByTestId } = renderOrdinal({ quantity: 5 }, '7', { qtySeqById });
    expect(getByTestId('boq-ordinal-number').textContent).toBe('2');
  });

  it('paints no number on a line without quantity', () => {
    const { getByTestId } = renderOrdinal({ quantity: 0 }, '2', {
      qtySeqById: new Map(),
    });
    expect(getByTestId('boq-ordinal-number').textContent).toBe('');
  });

  it('keeps a structured Ordnungszahl verbatim (client-issued identity)', () => {
    const { getByTestId } = renderOrdinal({ quantity: 4 }, '01.01.0010', {
      qtySeqById: new Map([['p1', 5]]),
    });
    expect(getByTestId('boq-ordinal-number').textContent).toBe('01.01.0010');
  });
});

describe('AI-confidence badge placement', () => {
  const aiLine = { confidence: 0.99, source: 'ai_takeoff', quantity: 10 };

  it('does NOT render on the ordinal cell anymore', () => {
    const { queryByTestId } = renderOrdinal(aiLine, '3', {
      qtySeqById: new Map([['p1', 1]]),
    });
    expect(queryByTestId('boq-ai-confidence-badge')).toBeNull();
  });

  it('renders leftmost before the KCC text in the description cell', () => {
    const { getByTestId, container } = renderDescription(
      aiLine,
      'ДЕМОНТАЖ НА СЪЩЕСТВУВАЩИ СТАРИ ФАСАДНИ ПРОЗОРЦИ, ВИТРИНИ, ВРАТИ',
    );
    const badge = getByTestId('boq-ai-confidence-badge');
    expect(badge.textContent).toBe('99%');
    // Leftmost: the badge precedes the description text in the flex row.
    const row = badge.parentElement!;
    expect(row.firstElementChild).toBe(badge);
    expect(container.textContent).toContain('ДЕМОНТАЖ');
  });
});

describe('per-line quick actions (Цена ИИ / А.Ц.)', () => {
  const ctxWith = (extra: Record<string, unknown>) => ({
    qtySeqById: new Map([['p1', 1]]),
    onAiPriceLookup: vi.fn(),
    onPriceAnalysis: vi.fn(),
    ...extra,
  });

  it('renders dimmed chips on a numbered line', () => {
    const { getByTestId } = renderOrdinal({ quantity: 2 }, '1', ctxWith({}));
    const aiBtn = getByTestId('boq-line-ai-price');
    const paBtn = getByTestId('boq-line-price-analysis');
    expect(aiBtn.textContent).toBe('Цена ИИ');
    expect(paBtn.textContent).toBe('А.Ц.');
    expect(aiBtn.className).toContain('opacity-25');
    expect(paBtn.className).toContain('opacity-25');
  });

  it('lights up when the line is the clicked/active one', () => {
    const { getByTestId } = renderOrdinal(
      { quantity: 2 },
      '1',
      ctxWith({ activePositionId: 'p1' }),
    );
    expect(getByTestId('boq-line-ai-price').className).toContain('opacity-100');
    expect(getByTestId('boq-line-price-analysis').className).toContain('opacity-100');
  });

  it('stays dim when a DIFFERENT line is active', () => {
    const { getByTestId } = renderOrdinal(
      { quantity: 2 },
      '1',
      ctxWith({ activePositionId: 'other' }),
    );
    expect(getByTestId('boq-line-ai-price').className).toContain('opacity-25');
  });

  it('renders no chips on a line without quantity (unnumbered)', () => {
    const { queryByTestId } = renderOrdinal({ quantity: 0 }, '2', ctxWith({}));
    expect(queryByTestId('boq-line-ai-price')).toBeNull();
    expect(queryByTestId('boq-line-price-analysis')).toBeNull();
  });

  it('fires the AI price lookup on chip click', () => {
    const ctx = ctxWith({});
    const { getByTestId } = renderOrdinal({ quantity: 2 }, '1', ctx);
    fireEvent.click(getByTestId('boq-line-ai-price'));
    expect(ctx.onAiPriceLookup).toHaveBeenCalledWith('p1');
    expect(ctx.onPriceAnalysis).not.toHaveBeenCalled();
  });

  it('opens the price-analysis hub on the А.Ц. chip', () => {
    const ctx = ctxWith({});
    const { getByTestId } = renderOrdinal({ quantity: 2 }, '1', ctx);
    fireEvent.click(getByTestId('boq-line-price-analysis'));
    expect(ctx.onPriceAnalysis).toHaveBeenCalledWith('p1');
  });

  it('hides the AI chip on a read-only bill but keeps А.Ц.', () => {
    const { queryByTestId, getByTestId } = renderOrdinal(
      { quantity: 2 },
      '1',
      ctxWith({ readOnly: true }),
    );
    expect(queryByTestId('boq-line-ai-price')).toBeNull();
    expect(getByTestId('boq-line-price-analysis')).toBeTruthy();
  });
});
