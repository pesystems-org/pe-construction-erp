// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// The AI-Hub menu as a deterministic command emitter: which hub_command a
// pick produces, which items the live bill state greys out, and the inline
// parameter collection (tender id, EOP-bid question, investigate target).
// The menu must never improvise routing — every assertion here is on the
// emitted {mode, params} pair the backend lane will resolve.
//
// Run:  npx vitest run src/features/erp-chat/__tests__/hubMenu.test.tsx

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react';

const boqApi = vi.hoisted(() => ({
  getClassification: vi.fn(),
}));
vi.mock('@/features/boq/api', () => ({ boqApi }));

import HubMenu from '../HubMenu';
import type { HubCommand } from '../types';

function metrics(total: number, withRates: number) {
  return Promise.resolve({
    metrics: {
      total_positions: total,
      positions_with_rates: withRates,
      positions_with_resources: withRates,
      positions_with_classification: 0,
      rate_completeness_pct: total ? (withRates / total) * 100 : 0,
      resource_completeness_pct: 0,
      classification_completeness_pct: 0,
    },
  });
}

function mount(boqId: string | null = 'boq-1') {
  const onCommand = vi.fn<(msg: string, cmd: HubCommand) => void>();
  const view = render(<HubMenu onCommand={onCommand} boqId={boqId} />);
  const open = async () => {
    fireEvent.click(view.getByTestId('hubmenu-button'));
    // The classification fetch resolves on a microtask — flush it inside act
    // so the unpriced-count update is part of the interaction.
    await act(async () => {
      await Promise.resolve();
    });
    return view;
  };
  return { view, onCommand, open };
}

async function openGroup(view: ReturnType<typeof render>, id: string) {
  fireEvent.click(view.getByTestId(`hubmenu-group-${id}`));
}

beforeEach(() => {
  window.localStorage.clear();
  boqApi.getClassification.mockReset().mockImplementation(() => metrics(10, 3));
});

afterEach(cleanup);

describe('the menu as a command emitter', () => {
  it('fires pricing.auto_apply with the bill riding in client_context', async () => {
    const { view, onCommand, open } = mount('boq-1');
    await open();
    await openGroup(view, 'pricing');
    await waitFor(() => expect(view.getByTestId('hubmenu-item-pricing.auto_apply')).toBeTruthy());
    fireEvent.click(view.getByTestId('hubmenu-item-pricing.auto_apply'));
    expect(onCommand).toHaveBeenCalledWith('Автоматично прилагане', {
      mode: 'pricing.auto_apply',
      params: {},
    });
  });

  it('collects the tender id inline and fires eop.load', async () => {
    const { view, onCommand, open } = mount(null);
    await open();
    await openGroup(view, 'eop');
    fireEvent.click(view.getByTestId('hubmenu-item-eop.load'));
    const input = view.getByTestId('hubmenu-input');
    fireEvent.change(input, { target: { value: '615649' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onCommand).toHaveBeenCalledWith('Въведи номер на търг: 615649', {
      mode: 'eop.load',
      params: { tender_id: '615649' },
    });
  });

  it('collects the tender id and fires eop.eval_offers', async () => {
    const { view, onCommand, open } = mount(null);
    await open();
    await openGroup(view, 'eop');
    fireEvent.click(view.getByTestId('hubmenu-item-eop.eval_offers'));
    const input = view.getByTestId('hubmenu-input');
    fireEvent.change(input, { target: { value: '610421' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onCommand).toHaveBeenCalledWith('Оцени офертите: 610421', {
      mode: 'eop.eval_offers',
      params: { tender_id: '610421' },
    });
  });

  it('remembers the last tender id between opens', async () => {
    const { view, open } = mount(null);
    await open();
    await openGroup(view, 'eop');
    fireEvent.click(view.getByTestId('hubmenu-item-eop.load'));
    expect((view.getByTestId('hubmenu-input') as HTMLInputElement).value).toBe('');
    fireEvent.change(view.getByTestId('hubmenu-input'), { target: { value: '777' } });
    fireEvent.click(view.getByTestId('hubmenu-submit'));
    expect(window.localStorage.getItem('aihub.lastTenderId')).toBe('777');

    await open();
    await openGroup(view, 'eop');
    fireEvent.click(view.getByTestId('hubmenu-item-eop.load'));
    expect((view.getByTestId('hubmenu-input') as HTMLInputElement).value).toBe('777');
  });
});

describe('the audit branch — "ЕОП търг ли е?"', () => {
  it('asks the question before firing anything', async () => {
    const { view, onCommand, open } = mount('boq-1');
    await open();
    await openGroup(view, 'audit');
    fireEvent.click(view.getByTestId('hubmenu-item-audit.boq'));
    expect(view.getByTestId('hubmenu-eopbid-no')).toBeTruthy();
    expect(onCommand).not.toHaveBeenCalled();
  });

  it('Не fires the local audit.boq lane', async () => {
    const { view, onCommand, open } = mount('boq-1');
    await open();
    await openGroup(view, 'audit');
    fireEvent.click(view.getByTestId('hubmenu-item-audit.boq'));
    fireEvent.click(view.getByTestId('hubmenu-eopbid-no'));
    expect(onCommand).toHaveBeenCalledWith('Одит на КСС', { mode: 'audit.boq', params: {} });
  });

  it('Да collects the tender id and fires the full audit.eop lane', async () => {
    const { view, onCommand, open } = mount('boq-1');
    await open();
    await openGroup(view, 'audit');
    fireEvent.click(view.getByTestId('hubmenu-item-audit.boq'));
    fireEvent.click(view.getByTestId('hubmenu-eopbid-yes'));
    const input = view.getByTestId('hubmenu-input');
    fireEvent.change(input, { target: { value: '615649' } });
    fireEvent.click(view.getByTestId('hubmenu-submit'));
    expect(onCommand).toHaveBeenCalledWith('Пълен одит по търг: 615649', {
      mode: 'audit.eop',
      params: { tender_id: '615649' },
    });
  });
});

describe('state-aware items', () => {
  it('disables every bill-scoped mode when no bill is pinned', async () => {
    const { view, onCommand, open } = mount(null);
    await open();
    await openGroup(view, 'pricing');
    for (const mode of ['pricing.auto_apply', 'pricing.suggest']) {
      const item = view.getByTestId(`hubmenu-item-${mode}`);
      expect(item.getAttribute('aria-disabled')).toBe('true');
      fireEvent.click(item);
    }
    expect(onCommand).not.toHaveBeenCalled();
    // The EOP lane needs no bill — it stays live.
    await openGroup(view, 'eop');
    expect(view.getByTestId('hubmenu-item-eop.load').getAttribute('aria-disabled')).toBeNull();
    await openGroup(view, 'audit');
    expect(view.getByTestId('hubmenu-item-audit.boq').getAttribute('aria-disabled')).toBe('true');
  });

  it('disables the pricing modes once every leaf line carries a rate', async () => {
    boqApi.getClassification.mockImplementation(() => metrics(10, 10));
    const { view, onCommand, open } = mount('boq-1');
    await open();
    await openGroup(view, 'pricing');
    await waitFor(() =>
      expect(view.getByTestId('hubmenu-item-pricing.auto_apply').getAttribute('aria-disabled')).toBe('true'),
    );
    expect(view.getByTestId('hubmenu-item-pricing.suggest').getAttribute('aria-disabled')).toBe('true');
    expect(view.getByTestId('hubmenu-unpriced-badge')!.textContent).toBe('всички оценени');
    // Investigate still makes sense on a fully priced bill (the trace
    // explains the committed medians) — it stays live.
    expect(view.getByTestId('hubmenu-item-pricing.investigate').getAttribute('aria-disabled')).toBeNull();
    fireEvent.click(view.getByTestId('hubmenu-item-pricing.auto_apply'));
    expect(onCommand).not.toHaveBeenCalled();
  });

  it('shows the live unpriced count in the pricing group', async () => {
    boqApi.getClassification.mockImplementation(() => metrics(3000, 2971));
    const { view, open } = mount('boq-1');
    await open();
    await waitFor(() => expect(view.getByTestId('hubmenu-unpriced-badge')!.textContent).toBe('29 без цена'));
  });
});

describe('the investigate target prompt', () => {
  it('empty input means the first unpriced line', async () => {
    const { view, onCommand, open } = mount('boq-1');
    await open();
    await openGroup(view, 'pricing');
    fireEvent.click(view.getByTestId('hubmenu-item-pricing.investigate'));
    fireEvent.click(view.getByTestId('hubmenu-submit'));
    expect(onCommand).toHaveBeenCalledWith('Проучи кандидатите', {
      mode: 'pricing.investigate',
      params: {},
    });
  });

  it('digits target a line ordinal', async () => {
    const { view, onCommand, open } = mount('boq-1');
    await open();
    await openGroup(view, 'pricing');
    fireEvent.click(view.getByTestId('hubmenu-item-pricing.investigate'));
    fireEvent.change(view.getByTestId('hubmenu-input'), { target: { value: '12' } });
    fireEvent.click(view.getByTestId('hubmenu-submit'));
    expect(onCommand).toHaveBeenCalledWith('Проучи кандидатите: 12', {
      mode: 'pricing.investigate',
      params: { ordinal: '12' },
    });
  });

  it('free text becomes a corpus query — and works with no bill pinned', async () => {
    const { view, onCommand, open } = mount(null);
    await open();
    await openGroup(view, 'pricing');
    fireEvent.click(view.getByTestId('hubmenu-item-pricing.investigate'));
    const input = view.getByTestId('hubmenu-input');
    // With no bill there is no "first unpriced" to default to: the submit
    // stays locked until a query is typed.
    expect((view.getByTestId('hubmenu-submit') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(input, { target: { value: 'вентил ф25' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onCommand).toHaveBeenCalledWith('Проучи кандидатите: вентил ф25', {
      mode: 'pricing.investigate',
      params: { query: 'вентил ф25' },
    });
  });
});
