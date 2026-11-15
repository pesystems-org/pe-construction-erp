// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Regression for err_005 (React #31 on /chat): the backend emits `provenance`
// as a DICT (price_evidence._provenance / pricing-cards offer provenance) but
// MatchTraceRenderer and PricingCardRenderer declared it `string` and rendered
// the raw value as a React child -> whole chat panel crashed.
// `veto_summary` is likewise emitted as an object {conflicted_out, leaks,
// verdict} while the card called .map on it -> TypeError during render.

import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom');
  return { ...actual, useNavigate: () => vi.fn() };
});

import MatchTraceRenderer from '../full-page/right/renderers/MatchTraceRenderer';
import PricingCardRenderer from '../full-page/right/renderers/PricingCardRenderer';

const PROV_DICT = {
  origin_ref: 'eop:547624:12',
  source_kind: 'eop_offer',
  context: 'ВиК',
  tender_id: '547624',
  source_label: '547624',
  bidder: 'Хидрострой АД',
  buyer: 'Община Пловдив',
  tender_title: 'ВиК реконструкция',
  tender_number: 'T-12',
  tender_url: 'https://app.eop.bg/today/547624',
  offer_id: '42',
  bid_total: '1200000',
  date: '2025-03-12',
};

const TRACE = {
  position: { id: 'p1', ordinal: '3', description_raw: 'Бетон C25/30', unit: 'm3' },
  pool: { screened: 500, recalled: 25, voters: 15, vetoed: 10 },
  candidates: [
    { item_id: 'i1', code: 'MPG-202463a4', rate: '19.60', unit: 'EUR/m3', provenance: PROV_DICT, voter: false },
  ],
  voters: [
    { item_id: 'i2', code: 'MPG-29f345ef', rate: '21.00', unit: 'EUR/m3', provenance: PROV_DICT, voter: true },
  ],
  median: { rule: 'odd_middle', value: 21.0 },
  verdict: 'clean',
  pool_health: 'ok',
};

describe('chat renderers survive dict-typed provenance (err_005)', () => {
  it('MatchTraceRenderer renders a provenance dict without crashing', () => {
    render(<MatchTraceRenderer data={TRACE} />);
    expect(screen.getByText(/MPG-202463a4/)).toBeTruthy();
    expect(screen.getByText(/547624/)).toBeTruthy();
  });

  it('MatchTraceRenderer still renders plain-string provenance', () => {
    render(
      <MatchTraceRenderer
        data={{ ...TRACE, candidates: [{ ...TRACE.candidates[0], provenance: 'tender 547624' }] }}
      />,
    );
    expect(screen.getByText('tender 547624')).toBeTruthy();
  });

  it('PricingCardRenderer renders dict provenance + dict veto_summary without crashing', () => {
    render(
      <PricingCardRenderer
        data={{
          boq_name: 'KCC',
          cards: [
            {
              position_id: 'p1',
              ordinal: '3',
              description: 'Бетон C25/30',
              unit: 'm3',
              quantity: 10,
              median: 21.0,
              voters: 5,
              provenance: { offers: ['MPG-1', 'MPG-2'], n_offers: 5, newest_price_as_of: '2025-03-12', oldest_price_as_of: '2024-01-01' },
              veto_summary: { conflicted_out: 2, leaks: 0, verdict: 'clean' },
            },
          ],
        }}
      />,
    );
    expect(screen.getByText(/оферти|оферта/)).toBeTruthy();
  });
});
