// The precedent divergence gate: an анализ carries two honest prices —
// the bill's declared total (what the bidder charged) and the recipe's
// own recomputed sum. When they disagree >2x:
//   - the card shows BOTH numbers instead of advertising one while the
//     apply silently writes the other (the 5.34-shown / 50.17-applied bug);
//   - the apply 422s `precedent_divergence` and the operator names which
//     lands - detected off the ApiError body, never the axios envelope.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ApiError } from '@/shared/lib/api';
import {
  isPrecedentDivergenceError,
  precedentDivergenceDetail,
} from '../api';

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

let evidencePayload: unknown = null;
vi.mock('@/shared/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/shared/lib/api')>();
  return {
    ...actual,
    apiGet: vi.fn(async () => evidencePayload),
    apiPost: vi.fn(async () => ({})),
  };
});

vi.mock('../../costs/CwicrMatchPanel', () => ({
  CwicrMatchPanel: () => null,
}));

import { CandidatesDrawer } from '../CandidatesDrawer';
import type { PriceEvidence } from '../CandidatesDrawer';

const BASE_PROPS = {
  positionId: 'pos-1',
  positionOrdinal: '2.2',
  positionDescription: 'Топлоизолация от XPS с d = 5см',
  positionUnit: 'м2',
  onClose: vi.fn(),
  onOpenPriceAnalysis: vi.fn(),
  onOpenCostDb: vi.fn(),
  onApply: vi.fn(),
};

const FUZZY_PRECEDENT = {
  id: '13fd5839-5dfb-47e1-ad76-90581397f1de',
  anchor: 'G00001757',
  jifwr: null,
  name: 'ТОПЛОИЗОЛАЦИЯ XPS 10 СМ',
  unit: 'м2',
  unit_compatible: true,
  recipe_complete: true,
  total: '5.34',
  recipe_total: '50.17',
  divergent: true,
  spec_conflicts: ['debеляна/дебелина'],
  instance_count: 1,
  score: 0.96,
  applyable: true,
};

const EVIDENCE: PriceEvidence = {
  position_id: 'pos-1',
  unit: 'м2',
  // The drawer drops payloads lacking voters/median entirely.
  voters: [],
  fuzzy: {
    precedent: FUZZY_PRECEDENT,
    same_work: false,
  },
} as unknown as PriceEvidence;

describe('the precedent-divergence apply gate refusal', () => {
  const BODY = {
    detail: {
      detail: 'precedent_divergence',
      precedent_id: '13fd5839',
      precedent_name: 'ТОПЛОИЗОЛАЦИЯ XPS 10 СМ',
      observed_total: '5.34',
      recipe_total: '50.17',
      ratio: '9.39',
      spec_conflicts: ['debеляна/дебелина'],
    },
  };

  it('reaches the choice dialog through the ApiError body', () => {
    const err = new ApiError(422, 'Unprocessable Content', BODY);
    expect(isPrecedentDivergenceError(err)).toBe(true);
    const d = precedentDivergenceDetail(err);
    expect(d?.observed_total).toBe('5.34');
    expect(d?.recipe_total).toBe('50.17');
    expect(d?.spec_conflicts).toEqual(['debеляна/дебелина']);
  });

  it('does not fire on the other gates or plain errors', () => {
    expect(
      isPrecedentDivergenceError(
        new ApiError(422, 'Unprocessable Content', {
          detail: { detail: 'x', supply_missing: true },
        }),
      ),
    ).toBe(false);
    expect(
      isPrecedentDivergenceError(
        new ApiError(422, 'Unprocessable Content', { detail: 'plain' }),
      ),
    ).toBe(false);
    expect(precedentDivergenceDetail(new Error('nope'))).toBeNull();
  });
});

describe('the fuzzy precedent card divergence display', () => {
  beforeEach(() => {
    evidencePayload = EVIDENCE;
    vi.clearAllMocks();
  });

  it('shows both honest prices when the анализ diverges', async () => {
    render(<CandidatesDrawer {...BASE_PROPS} />);
    await waitFor(() =>
      expect(screen.getByTestId('candidates-fuzzy-divergent')).toBeTruthy(),
    );
    const el = screen.getByTestId('candidates-fuzzy-divergent');
    expect(el.textContent).toContain('5.34');
    expect(el.textContent).toContain('50.17');
    // The spec conflict flag rides beside the prices.
    expect(screen.getByTestId('candidates-fuzzy-spec-conflict')).toBeTruthy();
  });

  it('keeps the single price when the two agree', async () => {
    evidencePayload = {
      ...EVIDENCE,
      position_id: 'pos-2',
      fuzzy: {
        precedent: { ...FUZZY_PRECEDENT, divergent: false, spec_conflicts: [] },
        same_work: false,
      },
    } as unknown as PriceEvidence;
    // Fresh positionId — the drawer's evidence cache keys on it.
    render(<CandidatesDrawer {...BASE_PROPS} positionId="pos-2" />);
    await waitFor(() =>
      expect(screen.getByTestId('candidates-fuzzy-best')).toBeTruthy(),
    );
    expect(screen.queryByTestId('candidates-fuzzy-divergent')).toBeNull();
    expect(screen.queryByTestId('candidates-fuzzy-spec-conflict')).toBeNull();
  });

  it('emits the precedent_id on apply — the page owns the 422 dialog', async () => {
    const onApplyAnalysis = vi.fn();
    render(<CandidatesDrawer {...BASE_PROPS} onApplyAnalysis={onApplyAnalysis} />);
    await waitFor(() =>
      expect(screen.getByTestId('candidates-apply-fuzzy-precedent')).toBeTruthy(),
    );
    await userEvent.click(screen.getByTestId('candidates-apply-fuzzy-precedent'));
    expect(onApplyAnalysis).toHaveBeenCalledWith({
      precedent_id: FUZZY_PRECEDENT.id,
    });
  });
});
