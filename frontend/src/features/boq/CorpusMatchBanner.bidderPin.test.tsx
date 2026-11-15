// The company pin on the "price this bill" dialog.
//
// The picker must offer exactly the companies the backend lists (with how
// many prices each has on record), and a picked company must travel to the
// match job as `bidder` - while an untouched picker sends no pin at all, so
// the whole-market run stays byte-identical to what it was.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock('@/shared/lib/api', async () => {
  const actual = await vi.importActual<typeof import('@/shared/lib/api')>('@/shared/lib/api');
  return {
    ...actual,
    apiGet: (url: string) => api.get(url),
    apiPost: (url: string, body: unknown) => api.post(url, body),
  };
});

import { CorpusMatchBanner } from './CorpusMatchBanner';

const BIDDERS = [
  { key: 'ник строй 2000 еоод', name: 'НИК СТРОЙ 2000 ЕООД', rows: 1759 },
  { key: 'хидрострой ад', name: 'ХИДРОСТРОЙ АД', rows: 171 },
];

beforeEach(() => {
  // jsdom does not implement scrollIntoView; SearchableSelect calls it to
  // keep the active row visible.
  Element.prototype.scrollIntoView = vi.fn();
  api.get.mockImplementation((url: string) => {
    if (url === '/v1/cost-match/bidders/') return Promise.resolve(BIDDERS);
    if (url.includes('/run-jobs/active') || url.includes('/confirm-jobs/active')) {
      return Promise.reject(new Error('404'));
    }
    if (url.includes('/run-jobs/')) {
      return Promise.resolve({ status: 'failed', error: 'test over' });
    }
    return Promise.resolve({});
  });
  api.post.mockResolvedValue({
    job_id: 'job-1',
    boq_id: 'boq-1',
    status: 'running',
    started_at: new Date().toISOString(),
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function openDialog() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CorpusMatchBanner boqId="boq-1" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByTestId('corpus-match-button'));
}

function startedBody(): Record<string, unknown> {
  const call = api.post.mock.calls.find(([url]) => url === '/v1/cost-match/boq/boq-1/run-async');
  expect(call).toBeDefined();
  return call![1] as Record<string, unknown>;
}

describe('CorpusMatchBanner company pin', () => {
  it('lists the companies on record and sends the picked one as bidder', async () => {
    openDialog();
    fireEvent.click(await screen.findByTestId('corpus-match-bidder'));

    const options = screen.getAllByRole('option');
    // The "whole market" row plus one row per company, each with its count.
    expect(options).toHaveLength(BIDDERS.length + 1);
    const hidro = options.find((o) => o.textContent?.includes('ХИДРОСТРОЙ АД'));
    expect(hidro?.textContent).toContain('171');
    fireEvent.click(hidro!);

    fireEvent.click(screen.getByTestId('confirm-dialog-confirm'));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(startedBody()).toEqual({ bidder: 'хидрострой ад', unpriced_only: true });
  });

  it('sends no pin when the picker is left on the whole market', async () => {
    openDialog();
    await screen.findByTestId('corpus-match-bidder');

    fireEvent.click(screen.getByTestId('confirm-dialog-confirm'));
    await waitFor(() => expect(api.post).toHaveBeenCalled());
    expect(startedBody()).toEqual({ unpriced_only: true });
  });
});
