// Errors captured in the browser are shown to the platform administrator in
// Settings -> Problems, never to the person using the app (2026-11-29).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      let s = String(opts?.defaultValue ?? key);
      for (const [k, v] of Object.entries(opts ?? {})) s = s.replaceAll(`{{${k}}}`, String(v));
      return s;
    },
    i18n: { language: 'en' },
  }),
  initReactI18next: { type: '3rdParty', init: () => undefined },
  I18nextProvider: ({ children }: { children: unknown }) => children,
  Trans: ({ children }: { children?: unknown }) => children ?? null,
}));

const api = vi.hoisted(() => ({ apiGet: vi.fn(), apiPost: vi.fn(), apiDelete: vi.fn() }));
vi.mock('@/shared/lib/api', () => api);

import { ProblemsPanel } from '../ProblemsPanel';

const ROW = {
  id: 'p-1', created_at: '2026-11-29T02:00:00+00:00', session_id: 'abcdef123456', level: 'error', category: 'ui_toast',
  message: 'Missing permission: cost_match.run', stack_lines: ['at run (match.ts:10)'], path: '/projects/55/boq',
  user_agent: 'Chrome', locale: 'bg', app_version: '10.2.9', context: {}, descriptors: ['toast'], fingerprint: 'f', is_read: false,
};

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><ProblemsPanel /></QueryClientProvider>);
}

describe('problems go to the administrator', () => {
  beforeEach(() => {
    api.apiGet.mockResolvedValue({ items: [ROW], total: 1, unread_count: 1 });
    api.apiPost.mockResolvedValue(undefined);
    api.apiDelete.mockResolvedValue(undefined);
  });
  afterEach(() => { cleanup(); vi.clearAllMocks(); });

  it('lists what was captured, with the page it happened on', async () => {
    show();
    expect(await screen.findByText('Missing permission: cost_match.run')).toBeTruthy();
    expect(screen.getByText('/projects/55/boq')).toBeTruthy();
    expect(screen.getByText('1 recorded, 1 new')).toBeTruthy();
  });

  it('opening a row shows the details and marks it seen', async () => {
    show();
    fireEvent.click(await screen.findByTestId('problem-row'));
    expect(await screen.findByText('at run (match.ts:10)')).toBeTruthy();
    await waitFor(() => expect(api.apiPost).toHaveBeenCalledWith('/v1/client-errors/p-1/read/'));
  });

  it('says who may see it when the server refuses', async () => {
    api.apiGet.mockRejectedValue(new Error('403'));
    show();
    expect(await screen.findByTestId('problems-denied')).toBeTruthy();
  });
});
