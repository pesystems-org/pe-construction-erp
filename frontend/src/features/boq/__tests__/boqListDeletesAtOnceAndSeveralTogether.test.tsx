// The bill register kept a deleted bill on screen until the whole register had
// been read again, and that read is the slowest in the module (1.4-3.2 s in the
// operator's log of 2026-11-27, 10-20 s measured at scale). For that long the
// row still offered its trash can, so deleting bills quickly sent a second
// DELETE for a bill that was already gone; the server answered 404 and the page
// reported "Неуспешно изтриване - BOQ not found" for a deletion that had worked.
//
// What is pinned here:
//   * a deleted bill leaves the list at once, without waiting for the register;
//   * a bill that is already gone (404) is a deletion that is done, not a failure;
//   * several bills can be ticked and deleted together, one confirmation;
//   * a bill that cannot be deleted (locked) stays, stays ticked and is reported,
//     and the others still go.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, cleanup, fireEvent, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => vi.fn(),
    useParams: () => ({}),
    useSearchParams: () => [new URLSearchParams(), vi.fn()],
  };
});

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), del: vi.fn() }));

vi.mock('@/shared/lib/api', async () => {
  const actual = await vi.importActual<typeof import('@/shared/lib/api')>('@/shared/lib/api');
  return {
    ...actual,
    apiGet: (url: string) => api.get(url),
    apiPost: (url: string, body: unknown) => api.post(url, body),
    apiDelete: (url: string, _body?: unknown, init?: unknown) => api.del(url, init),
  };
});

vi.mock('@/modules/collaboration/components/PresenceAvatars', () => ({
  PresenceAvatars: () => null,
}));

vi.mock('../CreateBOQPage', () => ({
  CreateBOQModal: () => null,
}));

import { BOQListPage } from '../BOQListPage';
import { ApiError } from '@/shared/lib/api';
import { useProjectContextStore } from '@/stores/useProjectContextStore';
import { useToastStore } from '@/stores/useToastStore';

const BATCH_URL = '/v1/boq/boqs/by-projects/';
const ALPHA = { id: 'proj-a', name: 'Alpha Tower', currency: 'EUR', classification_standard: 'din276' };
const NAMES = ['Shell and core', 'Fit out', 'External works'] as const;

function bill(i: 0 | 1 | 2) {
  return {
    id: `boq-${i}`,
    project_id: 'proj-a',
    name: NAMES[i],
    description: '',
    status: 'draft',
    created_at: `2026-0${i + 1}-01T00:00:00Z`,
    updated_at: `2026-0${i + 1}-01T00:00:00Z`,
    direct_cost_total: '1000.00',
    markups_total: '0.00',
    grand_total: '1000.00',
    position_count: 10,
  };
}

/** What the server holds. A DELETE that succeeds removes the bill from it. */
let stored: ReturnType<typeof bill>[] = [];
/** When set, the register read after a deletion never answers. */
let registerHangs = false;
let registerReads = 0;

beforeEach(() => {
  localStorage.clear();
  // The table is the view in the operator's screenshot.
  localStorage.setItem('oe_boq_list_view', 'table');
  useProjectContextStore.setState({ activeProjectId: null, activeProjectName: '' });
  useToastStore.setState({ toasts: [] });
  stored = [bill(0), bill(1), bill(2)];
  registerHangs = false;
  registerReads = 0;
  api.get.mockImplementation((url: string) => {
    if (url.startsWith('/v1/projects/')) return Promise.resolve([ALPHA]);
    if (url === '/v1/documents/file-types-by-project/') return Promise.resolve({});
    return Promise.resolve([]);
  });
  api.post.mockImplementation((url: string) => {
    if (url !== BATCH_URL) return Promise.resolve({});
    registerReads += 1;
    if (registerHangs && registerReads > 1) return new Promise(() => {});
    return Promise.resolve({ 'proj-a': [...stored] });
  });
  api.del.mockImplementation((url: string) => {
    const id = url.split('/').pop() as string;
    stored = stored.filter((b) => b.id !== id);
    return Promise.resolve(undefined);
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function mountList() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <BOQListPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function listed() {
  await waitFor(() => expect(screen.getAllByText(NAMES[0]).length).toBeGreaterThan(0));
}

function rowOf(name: string): HTMLElement {
  const row = screen.getAllByText(name)[0]!.closest('[role="button"]');
  if (!row) throw new Error(`no row for ${name}`);
  return row as HTMLElement;
}

function confirm() {
  fireEvent.click(screen.getByTestId('confirm-dialog-confirm'));
}

function errorToasts() {
  return useToastStore.getState().toasts.filter((t) => t.type === 'error');
}

describe('a deleted bill leaves the register at once', () => {
  it('is gone before the register has been read again', async () => {
    registerHangs = true;
    mountList();
    await listed();

    fireEvent.click(within(rowOf(NAMES[0])).getByTitle(/delete/i));
    confirm();

    // The register read that follows the deletion never answers in this test,
    // so the only thing that can remove the row is the deletion itself.
    await waitFor(() => expect(screen.queryByText(NAMES[0])).toBeNull());
    expect(screen.getAllByText(NAMES[1]).length).toBeGreaterThan(0);
    expect(api.del).toHaveBeenCalledTimes(1);
    // 404 is declared expected, so an already-deleted bill stays out of the
    // error diary (it used to write three entries per occurrence).
    expect(api.del).toHaveBeenCalledWith('/v1/boq/boqs/boq-0', { expectedStatuses: [404] });
    expect(errorToasts()).toEqual([]);
  });

  it('treats a bill that is already gone as deleted, not as a failure', async () => {
    api.del.mockImplementation(() =>
      Promise.reject(new ApiError(404, 'Not Found', { detail: 'BOQ not found' })),
    );
    registerHangs = true;
    mountList();
    await listed();

    fireEvent.click(within(rowOf(NAMES[1])).getByTitle(/delete/i));
    confirm();

    await waitFor(() => expect(screen.queryByText(NAMES[1])).toBeNull());
    expect(errorToasts()).toEqual([]);
  });
});

describe('several bills can be deleted together', () => {
  it('deletes every ticked bill after one confirmation and leaves the rest', async () => {
    mountList();
    await listed();

    fireEvent.click(screen.getByRole('checkbox', { name: new RegExp(NAMES[0]) }));
    fireEvent.click(screen.getByRole('checkbox', { name: new RegExp(NAMES[2]) }));
    expect(screen.getByTestId('boq-bulk-bar').textContent).toMatch(/2/);

    fireEvent.click(screen.getByTestId('boq-bulk-delete'));
    confirm();

    await waitFor(() => expect(api.del).toHaveBeenCalledTimes(2));
    expect(api.del.mock.calls.map(([u]) => u).sort()).toEqual(['/v1/boq/boqs/boq-0', '/v1/boq/boqs/boq-2']);
    await waitFor(() => expect(screen.queryByText(NAMES[0])).toBeNull());
    expect(screen.queryByText(NAMES[2])).toBeNull();
    expect(screen.getAllByText(NAMES[1]).length).toBeGreaterThan(0);
    // Nothing is left ticked, so the bar is gone.
    await waitFor(() => expect(screen.queryByTestId('boq-bulk-bar')).toBeNull());
    expect(errorToasts()).toEqual([]);
  });

  it('ticks every bill on the page from the header box', async () => {
    mountList();
    await listed();

    fireEvent.click(screen.getByTestId('boq-select-all'));
    expect(screen.getByTestId('boq-bulk-bar').textContent).toMatch(/3/);
    fireEvent.click(screen.getByTestId('boq-select-all'));
    expect(screen.queryByTestId('boq-bulk-bar')).toBeNull();
  });

  it('keeps and names a bill that cannot be deleted, and still deletes the others', async () => {
    api.del.mockImplementation((url: string) => {
      const id = url.split('/').pop() as string;
      if (id === 'boq-1') {
        return Promise.reject(new ApiError(409, 'Conflict', { detail: 'BOQ is locked and cannot be modified' }));
      }
      stored = stored.filter((b) => b.id !== id);
      return Promise.resolve(undefined);
    });
    mountList();
    await listed();

    fireEvent.click(screen.getByTestId('boq-select-all'));
    fireEvent.click(screen.getByTestId('boq-bulk-delete'));
    confirm();

    await waitFor(() => expect(api.del).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(screen.queryByText(NAMES[0])).toBeNull());
    expect(screen.queryByText(NAMES[2])).toBeNull();
    // The locked bill is still listed and still ticked, and the reader is told.
    expect(screen.getAllByText(NAMES[1]).length).toBeGreaterThan(0);
    expect((screen.getByRole('checkbox', { name: new RegExp(NAMES[1]) }) as HTMLInputElement).checked).toBe(true);
    await waitFor(() => expect(errorToasts().length).toBe(1));
    expect(JSON.stringify(errorToasts()[0])).toMatch(/locked/i);
  });
});
