// A first sign-in through Google (or another provider) is a request: the
// administrator sees it in the Requests tab, picks a role and approves, or rejects.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const toastMocks = vi.hoisted(() => ({ addToast: vi.fn() }));
vi.mock('@/stores/useToastStore', () => ({
  useToastStore: Object.assign(
    (selector: (s: { addToast: typeof toastMocks.addToast }) => unknown) =>
      selector({ addToast: toastMocks.addToast }),
    { getState: () => ({ addToast: toastMocks.addToast }) },
  ),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { defaultValue?: string }) => opts?.defaultValue ?? key,
    i18n: { language: 'en' },
  }),
  initReactI18next: { type: '3rdParty', init: () => undefined },
  I18nextProvider: ({ children }: { children: unknown }) => children,
  Trans: ({ children }: { children?: unknown }) => children ?? null,
}));

const api = vi.hoisted(() => ({
  fetchAccessRequests: vi.fn(),
  approveAccessRequest: vi.fn(),
  rejectAccessRequest: vi.fn(),
}));
vi.mock('../api', () => api);

import { AccessRequestsPanel } from '../AccessRequestsPanel';

const WAITING = {
  id: 'u-1',
  email: 'new.person@example.com',
  full_name: 'New Person',
  role: 'viewer',
  status: 'pending',
  provider: 'Google',
  requested_at: '2026-11-29T08:00:00+00:00',
  role_hint: '',
};

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AccessRequestsPanel />
    </QueryClientProvider>,
  );
}

describe('access requests', () => {
  beforeEach(() => {
    api.fetchAccessRequests.mockResolvedValue([WAITING]);
    api.approveAccessRequest.mockResolvedValue({ ...WAITING, status: 'approved' });
    api.rejectAccessRequest.mockResolvedValue({ ...WAITING, status: 'rejected' });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('shows who asked and through which provider', async () => {
    show();
    expect(await screen.findByText('New Person')).toBeTruthy();
    expect(screen.getByText('new.person@example.com')).toBeTruthy();
    expect(screen.getByText('Google')).toBeTruthy();
    expect(api.fetchAccessRequests).toHaveBeenCalledWith('pending');
  });

  it('approves with the role the administrator picked', async () => {
    show();
    await screen.findByText('New Person');
    fireEvent.change(screen.getByLabelText('Role to give'), { target: { value: 'editor' } });
    fireEvent.click(screen.getByText('Approve'));
    await waitFor(() => expect(api.approveAccessRequest).toHaveBeenCalledWith('u-1', 'editor'));
  });

  it('does not approve until a role is chosen, and can reject', async () => {
    show();
    await screen.findByText('New Person');
    fireEvent.click(screen.getByText('Approve'));
    await new Promise((r) => setTimeout(r, 20));
    expect(api.approveAccessRequest).not.toHaveBeenCalled();     // no silent "viewer"
    fireEvent.click(screen.getByText('Reject'));
    await waitFor(() => expect(api.rejectAccessRequest).toHaveBeenCalledWith('u-1'));
  });

  it('says so when nobody is waiting', async () => {
    api.fetchAccessRequests.mockResolvedValue([]);
    show();
    expect(await screen.findByText('No requests are waiting.')).toBeTruthy();
  });
});
