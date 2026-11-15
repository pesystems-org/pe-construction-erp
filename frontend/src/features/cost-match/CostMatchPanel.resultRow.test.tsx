// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * The render contract the review cards live under: matcher vocabulary is a
 * machine dialect and must never reach the DOM, because the backend's
 * localisation falls back to humanising the raw code when a message key is
 * missing (`pool_diverged` -> "Pool diverged"). These fixtures carry exactly
 * the codes and the humanised `explanation`/`hint` strings that leaked into
 * the cards, and assert the card answers in reader language instead.
 */
import { describe, expect, it, vi } from 'vitest';
import { render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

import { ResultRow } from './CostMatchPanel';
import type { MatchResult, MatchRun } from './api';

const run: MatchRun = {
  id: 'run-1',
  project_id: 'p-1',
  name: 'run',
  source_label: 'bill',
  source_locale: 'bg',
  cost_source: 'base',
  region: null,
  catalog_id: null,
  status: 'open',
  item_count: 10,
  candidate_limit: 5,
  created_by: null,
  tenant_id: null,
  notes: null,
  counts: {
    total: 10,
    exact: 0,
    high_confidence: 0,
    needs_review: 0,
    unmatched: 10,
    pending: 10,
    confirmed: 0,
    overridden: 0,
    rejected: 0,
    manual: 0,
    queue_length: 10,
  },
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

function fixtureResult(overrides: Partial<MatchResult> = {}): MatchResult {
  return {
    id: 'r-1',
    run_id: 'run-1',
    project_id: 'p-1',
    line_no: 12,
    position_ordinal: '3',
    source_ref: 'POS-12',
    source_description: 'Корекция височината на съществуващ спирателен кран',
    source_unit: 'бр.',
    source_quantity: '4',
    tier: 'unmatched',
    confidence: '0.41',
    tie: true,
    hint_code: 'diverged',
    /* The exact payload from the screenshot run, plus plumbing tags. */
    reason_codes: [
      'pool_diverged',
      'twin_pool_arbitrated',
      'v2_diverged',
      'v2_primary',
      'v2_synonym_retry[0][1]',
      'root:кран',
      'exact_text',
    ],
    factors: {},
    alternatives: [
      {
        cost_item_id: 'ci-alt',
        code: 'СМР-9999',
        description: 'Корекция ниво на тротоарен спирателен кран',
        unit: 'бр.',
        rate: '40.00',
        currency: 'EUR',
        confidence: '0.55',
        band: 'medium',
        reason_codes: ['v2_primary', 'unit_match', 'root:кран', 'work_mismatch:ниво'],
        in_pool: true,
        matched_tokens: ['кран', 'спирателен'],
        unmatched_tokens: ['височина'],
      },
    ],
    suggested_cost_item_id: 'ci-9',
    suggested_code: 'СМР-0242',
    suggested_description: 'Корекция на спирателен кран',
    suggested_unit: 'бр.',
    suggested_rate: '42.50',
    suggested_currency: 'EUR',
    decision_state: 'pending',
    decisions: [],
    /* What the server sent when every message key missed - humanised code. */
    explanation:
      'Pool diverged · Twin pool arbitrated · V2 diverged · V2 primary · Exact text',
    hint: 'Diverged',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  };
}

function renderRow(result: MatchResult, locked = false) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ul>
        <ResultRow
          run={run}
          result={result}
          onDecide={vi.fn()}
          pendingId={null}
          locked={locked}
        />
      </ul>
    </QueryClientProvider>,
  );
}

/* Every code-shaped or server-humanised string that reached the DOM before. */
const JARGON = /pool_diverged|twin_pool_arbitrated|v2_diverged|v2_primary|v2_synonym_retry|exact_text|Pool diverged|Twin pool arbitrated|V2 diverged|V2 primary|Exact text|root:кран|work_mismatch/i;

describe('ResultRow - no matcher vocabulary reaches the DOM', () => {
  it('renders the jargon-laden diverged result in reader language', () => {
    const { container } = renderRow(fixtureResult());
    const text = container.textContent ?? '';

    // The leak itself: neither raw codes nor the server's humanised
    // explanation/hint strings may appear anywhere in the card.
    expect(text).not.toMatch(JARGON);

    // The line stage.
    expect(text).toContain('Корекция височината на съществуващ спирателен кран');
    expect(text).toContain('§3');
    expect(text).toContain('4 бр.');
    expect(text).toContain('POS-12');

    // The verdict stage: diverged pool + kept offer reads honestly.
    expect(text).toContain('strongest offer to judge, not a decision');
    // The reason codes, as translated phrases.
    expect(text).toContain('The pooled prices diverge widely');
    expect(text).toContain('Rival same-text prices were arbitrated between');
    expect(text).toContain('A corpus row carries the same wording');
    // The tie warning survives.
    expect(text).toContain('picked by input order');

    // The offer stage: framed as a judgement, never a decision.
    expect(text).toContain('The strongest offer to judge - not a decision');
    expect(text).toContain('СМР-0242');
    expect(text).toContain('42.50');
    // The hint code rendered from the map, not the humanised 'Diverged'.
    expect(text).toContain('Corpus prices for this work disagree too widely');

    // The actions stage.
    expect(text).toContain('Confirm');
    expect(text).toContain('Price against something else');
    expect(text).toContain('Set price');
    expect(text).toContain('Nothing here fits');

    // The evidence stage starts open for the judge-tier result and shows
    // the alternative with its codes translated (v2_*/root:* dropped).
    expect(text).toContain('Evidence');
    expect(text).toContain('in median');
    expect(text).toContain('Units are compatible');
    expect(text).toContain('The detail wording differs');
    expect(text).toContain('кран');
    expect(text).toContain('височина');
  });

  it('renders an unmatched line with no offer as a plain nothing-found', () => {
    const { container } = renderRow(
      fixtureResult({
        tier: 'unmatched',
        suggested_cost_item_id: null,
        suggested_code: '',
        suggested_description: '',
        suggested_unit: '',
        suggested_rate: null,
        suggested_currency: '',
        alternatives: [],
        hint_code: 'no_candidates',
        hint: 'No candidate came close enough to offer.',
        reason_codes: ['no_cell_voters', 'v2_cell_median'],
        explanation: 'No cell voters · V2 cell median',
      }),
    );
    const text = container.textContent ?? '';
    expect(text).not.toMatch(JARGON);
    expect(text).not.toMatch(/no_cell_voters|No cell voters|V2 cell median/i);
    // `no_candidates` is one of the three hint codes the backend translates -
    // the server-rendered hint is trusted for it.
    expect(text).toContain('No candidate came close enough to offer.');
  });

  it('shows the offered row own rate when no decision rate exists', () => {
    // Measured illness: a diverged card persists the strongest offer's
    // identity (code/desc/unit) with suggested_rate = NULL (no decision),
    // while the same corpus row's real price sits in alternatives - the
    // card printed "no rate" next to a priced row (HRV-202610030: 168.81).
    const { container } = renderRow(
      fixtureResult({
        tier: 'unmatched',
        confidence: '0',
        suggested_cost_item_id: 'd1e215fe-17d3-4775-8b79-5ca8bb4e07f0',
        suggested_code: 'HRV-202610030-КСС (ост-117.0-116',
        suggested_description:
          'двуслойна облицовка на колони по системата к253v на кнауф',
        suggested_unit: 'м2',
        suggested_rate: null,
        suggested_currency: 'EUR',
        alternatives: [
          {
            cost_item_id: 'd1e215fe-17d3-4775-8b79-5ca8bb4e07f0',
            code: 'HRV-202610030-КСС (ост-117.0-116',
            description:
              'двуслойна облицовка на колони по системата к253v на кнауф',
            unit: 'м2',
            rate: '168.81',
            currency: 'EUR',
            confidence: '0',
            band: 'low',
            reason_codes: ['exact_text', 'corpus_price_disagreement'],
            in_pool: true,
          },
        ],
      }),
    );
    const text = container.textContent ?? '';
    expect(text).toContain('168.81');
    expect(text).toContain('EUR');
    expect(text).not.toContain('no rate');
  });
});
