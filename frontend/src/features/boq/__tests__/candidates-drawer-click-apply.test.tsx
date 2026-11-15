// CandidatesDrawer click-to-apply contract:
//   - clicking an evidence voter emits onApply with THAT ROW's own rate
//   - clicking a stored median member emits the member's own rate — never
//     the pool median
//   - rate-less rows render disabled and never emit
// The drawer itself never writes; onApply is the host's guarded path
// (BOQEditorPage.handleCandidateApply -> updatePositionMutate).

import { describe, it, expect, vi, beforeEach } from 'vitest';
import React from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (opts && typeof opts.defaultValue === 'string') {
        let str = opts.defaultValue;
        for (const k of Object.keys(opts)) {
          if (k === 'defaultValue') continue;
          str = str.replace(new RegExp(`{{${k}}}`, 'g'), String(opts[k]));
        }
        return str;
      }
      return key;
    },
    i18n: { language: 'en', changeLanguage: vi.fn() },
  }),
  Trans: ({ children }: { children: React.ReactNode }) =>
    children as React.ReactNode,
  initReactI18next: { type: '3rdParty', init: () => undefined },
  I18nextProvider: ({ children }: { children: React.ReactNode }) =>
    children as React.ReactNode,
}));

// The evidence endpoint is the single fetch the drawer makes on mount.
let evidencePayload: unknown = null;
vi.mock('@/shared/lib/api', () => ({
  apiGet: vi.fn(async () => evidencePayload),
  apiPost: vi.fn(async () => ({})),
}));

// The live-match panel is an unrelated lane — stub it so the test only
// exercises the apply wiring.
vi.mock('../../costs/CwicrMatchPanel', () => ({
  CwicrMatchPanel: () => null,
}));

import { CandidatesDrawer } from '../CandidatesDrawer';
import type { PriceEvidence, PriceSuggestion } from '../CandidatesDrawer';

const BASE_PROPS = {
  positionId: 'pos-1',
  positionOrdinal: '5',
  positionDescription: 'Тухлена зидария с тухли Poroterm с d = 12см',
  positionUnit: 'м2',
  onClose: vi.fn(),
  onOpenPriceAnalysis: vi.fn(),
  onOpenCostDb: vi.fn(),
};

const EVIDENCE: PriceEvidence = {
  position_id: 'pos-1',
  unit: 'м2',
  median: {
    value: '45.00',
    currency: 'EUR',
    n_voters: 2,
    rung: 'cell_median',
    basis_bg: 'тест',
  },
  voters: [
    {
      cost_item_id: 'ci-voter-1',
      code: 'HRV-001',
      description: 'Доставка и направа на тухлена зидария 120мм с плътни тухли',
      unit: 'м2',
      rate: '50.27',
      currency: 'EUR',
      score: 0.9,
      voted: true,
    },
    {
      cost_item_id: 'ci-voter-2',
      code: 'HRV-002',
      description: 'Направа тухлена зидария - нова, 12см',
      unit: 'м2',
      rate: '45.00',
      currency: 'EUR',
      score: 0.85,
      voted: true,
    },
    {
      cost_item_id: 'ci-voter-0',
      code: 'HRV-000',
      description: 'Ред без цена',
      unit: 'м2',
      rate: null,
      currency: 'EUR',
      score: 0.8,
      voted: false,
    },
  ],
  candidates: [],
};

const SUGGESTION: PriceSuggestion = {
  corpus: [
    {
      code: 'ST-1',
      description: 'member at own rate 38.12',
      unit: 'м2',
      rate: '38.12',
      rate_line_unit: 38.12,
      score: 0.9,
      currency: 'EUR',
      canonized: true,
      cost_item_id: 'ci-member-1',
    },
    {
      code: 'ST-2',
      description: 'member at own rate 41.51',
      unit: 'м2',
      rate: '41.51',
      rate_line_unit: 41.51,
      score: 0.9,
      currency: 'EUR',
      canonized: true,
      cost_item_id: 'ci-member-2',
    },
  ],
  median: { median: 40.0, currency: 'EUR', n_canonized: 2 },
};

beforeEach(() => {
  evidencePayload = null;
});

describe('CandidatesDrawer click-to-apply', () => {
  it('clicking an evidence voter applies that voter’s own rate', async () => {
    evidencePayload = EVIDENCE;
    const onApply = vi.fn();
    render(<CandidatesDrawer {...BASE_PROPS} onApply={onApply} />);

    const voterBtn = await screen.findByTestId('candidates-apply-voter-0');
    await userEvent.click(voterBtn);

    expect(onApply).toHaveBeenCalledTimes(1);
    const match = onApply.mock.calls[0]![0];
    expect(match.code).toBe('HRV-001');
    expect(match.cost_item_id).toBe('ci-voter-1');
    expect(match.unit_rate).toBe(50.27);
    expect(match.currency).toBe('EUR');
    expect(match.description).toContain('тухлена зидария');
  });

  it('clicking the second voter emits its own 45.00 — not the median math', async () => {
    evidencePayload = EVIDENCE;
    const onApply = vi.fn();
    render(<CandidatesDrawer {...BASE_PROPS} onApply={onApply} />);

    await userEvent.click(await screen.findByTestId('candidates-apply-voter-1'));
    const match = onApply.mock.calls[0]![0];
    expect(match.code).toBe('HRV-002');
    expect(match.unit_rate).toBe(45.0);
  });

  it('a rate-less voter row is disabled and never emits', async () => {
    evidencePayload = EVIDENCE;
    const onApply = vi.fn();
    render(<CandidatesDrawer {...BASE_PROPS} onApply={onApply} />);

    const dead = await screen.findByTestId('candidates-apply-voter-2');
    expect(dead).toBeDisabled();
    await userEvent.click(dead);
    expect(onApply).not.toHaveBeenCalled();
  });

  it('clicking a stored median member applies the member’s own rate, not the median', async () => {
    evidencePayload = null; // stored-suggestion rendering path
    const onApply = vi.fn();
    render(
      <CandidatesDrawer
        {...BASE_PROPS}
        positionId="pos-med-1"
        suggestion={SUGGESTION}
        onApply={onApply}
      />,
    );

    const memberBtn = await screen.findByTestId('candidates-apply-member-ST-1');
    await userEvent.click(memberBtn);

    expect(onApply).toHaveBeenCalledTimes(1);
    const match = onApply.mock.calls[0]![0];
    expect(match.code).toBe('ST-1');
    expect(match.unit_rate).toBe(38.12); // own rate — median is 40.00
    expect(match.cost_item_id).toBe('ci-member-1');
    expect(match.source).toBe('corpus');
  });

  it('the median button still emits the pool median itself', async () => {
    evidencePayload = null;
    const onApply = vi.fn();
    render(
      <CandidatesDrawer
        {...BASE_PROPS}
        positionId="pos-med-2"
        suggestion={SUGGESTION}
        onApply={onApply}
      />,
    );

    await userEvent.click(await screen.findByTestId('candidates-apply-median'));
    const match = onApply.mock.calls[0]![0];
    expect(match.unit_rate).toBe(40.0);
    expect(match.source).toBe('market_median');
  });
});

it('header shows applied price for priced lines', () => {
  render(
    <CandidatesDrawer
      positionId="pos-priced"
      positionOrdinal="4.15"
      positionDescription="Настилка от гранитогрес"
      positionUnit="м2"
      positionRate={53.14}
      positionCurrency="EUR"
      onClose={() => {}}
      onApply={() => {}}
      onOpenPriceAnalysis={() => {}}
      onOpenCostDb={() => {}}
    />,
  );
  expect(screen.getByText(/53\.14 EUR\/м2/)).toBeTruthy();
});
