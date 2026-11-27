// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { COOKIE_AUTH_HEADERS, useAuthStore } from './useAuthStore';
import { COMPANY_TYPE_STORAGE_KEY } from '@/app/layout/useCompanyWorkspace';

const tokenFor = (userId: string) => `header.${btoa(JSON.stringify({ sub: userId, role: 'editor' }))}.signature`;

function okRefresh(access: string) {
  return vi.fn(async () => new Response(JSON.stringify({ access_token: access, refresh_token: '' }), { status: 200 }));
}

const flush = () => new Promise((r) => setTimeout(r, 0));

describe('useAuthStore (refresh token in an httpOnly cookie, access token in memory)', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    useAuthStore.setState({
      accessToken: null,
      isAuthenticated: false,
      sessionHandoffPending: false,
      userEmail: null,
      userId: null,
      userFullName: null,
      userRole: null,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('starts unauthenticated', () => {
    const state = useAuthStore.getState();
    expect(state.isAuthenticated).toBe(false);
    expect(state.accessToken).toBeNull();
  });

  it('never writes a token to either storage tier', () => {
    useAuthStore.getState().setTokens(tokenFor('u1'), 'refresh-ignored', true, 'a@example.com');
    expect(useAuthStore.getState().accessToken).toBe(tokenFor('u1'));
    for (const store of [localStorage, sessionStorage]) {
      for (let i = 0; i < store.length; i++) {
        const value = store.getItem(store.key(i)!) ?? '';
        expect(value).not.toContain('signature');
        expect(value).not.toContain('refresh-ignored');
      }
    }
    expect(localStorage.getItem('oe_remember')).toBe('1');
    expect(localStorage.getItem('oe_user_email')).toBe('a@example.com');
  });

  it('remember=false clears the remember hint', () => {
    localStorage.setItem('oe_remember', '1');
    useAuthStore.getState().setTokens(tokenFor('u1'), '', false, 'a@example.com');
    expect(localStorage.getItem('oe_remember')).toBeNull();
  });

  it('restores the session from the cookie on page load', async () => {
    localStorage.setItem('oe_user_email', 'a@example.com');
    const fetchMock = okRefresh(tokenFor('u1'));
    vi.stubGlobal('fetch', fetchMock);
    useAuthStore.getState().loadFromStorage();
    expect(useAuthStore.getState().sessionHandoffPending).toBe(true);
    await flush();
    await flush();
    const state = useAuthStore.getState();
    expect(state.isAuthenticated).toBe(true);
    expect(state.userId).toBe('u1');
    expect(state.sessionHandoffPending).toBe(false);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain('/auth/refresh/');
    expect((init.headers as Record<string, string>)['X-OE-Cookie-Auth']).toBe('1');
    expect(JSON.parse(init.body as string)).not.toHaveProperty('refresh_token');
  });

  it('restores a session opened without an email (register / SSO / invite) after a reload', async () => {
    vi.stubGlobal('fetch', okRefresh(tokenFor('u1')));
    useAuthStore.getState().setTokens(tokenFor('u1'), '', false);
    expect(localStorage.getItem('oe_user_email')).toBeNull();
    // simulate a reload: memory gone, storage kept
    useAuthStore.setState({ accessToken: null, isAuthenticated: false, userId: null });
    useAuthStore.getState().loadFromStorage();
    await flush();
    await flush();
    expect(useAuthStore.getState().isAuthenticated).toBe(true);
  });

  it('logout clears the session marker so the next load does not ask', () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 204 })));
    useAuthStore.getState().setTokens(tokenFor('u1'), '', false);
    useAuthStore.getState().logout();
    expect(localStorage.getItem('oe_session_hint')).toBeNull();
  });

  it('does not ask the server when nobody signed in on this browser', () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    useAuthStore.getState().loadFromStorage();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(useAuthStore.getState().sessionHandoffPending).toBe(false);
  });

  it('migrates a pre-cookie session once and wipes the stored tokens', async () => {
    localStorage.setItem('oe_access_token', 'old-access');
    localStorage.setItem('oe_refresh_token', 'old-refresh');
    const fetchMock = okRefresh(tokenFor('u1'));
    vi.stubGlobal('fetch', fetchMock);
    useAuthStore.getState().loadFromStorage();
    expect(localStorage.getItem('oe_access_token')).toBeNull();
    expect(localStorage.getItem('oe_refresh_token')).toBeNull();
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(init.body as string).refresh_token).toBe('old-refresh');
    await flush();
    await flush();
    expect(useAuthStore.getState().isAuthenticated).toBe(true);
  });

  it('stays signed out when the cookie is rejected', async () => {
    localStorage.setItem('oe_user_email', 'a@example.com');
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })));
    useAuthStore.getState().loadFromStorage();
    await flush();
    await flush();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(useAuthStore.getState().sessionHandoffPending).toBe(false);
  });

  it('logout ends the session on the server, clears this tab and tells the others', () => {
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal('fetch', fetchMock);
    useAuthStore.getState().setTokens(tokenFor('u1'), '', true, 'a@example.com');
    useAuthStore.getState().logout();
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain('/auth/logout/');
    expect((init.headers as Record<string, string>)['X-OE-Cookie-Auth']).toBe(COOKIE_AUTH_HEADERS['X-OE-Cookie-Auth']);
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(localStorage.getItem('oe_user_email')).toBeNull();
    expect(localStorage.getItem('oe_auth_event')).toMatch(/^logout:/);
  });

  it('a logout in another tab drops this tab’s token', () => {
    useAuthStore.getState().setTokens(tokenFor('u1'), '', true, 'a@example.com');
    window.dispatchEvent(new StorageEvent('storage', { key: 'oe_auth_event', newValue: `logout:${Date.now()}` }));
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect(useAuthStore.getState().accessToken).toBeNull();
  });

  describe('on a browser two people share', () => {
    it('reads the user id from the token and clears it on logout', () => {
      vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 204 })));
      useAuthStore.getState().setTokens(tokenFor('user-a'), '', true, 'a@example.com');
      expect(useAuthStore.getState().userId).toBe('user-a');
      useAuthStore.getState().logout();
      expect(useAuthStore.getState().userId).toBeNull();
    });

    it('forgets the cached company profile on logout', () => {
      vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 204 })));
      useAuthStore.getState().setTokens(tokenFor('user-a'), '', true, 'a@example.com');
      localStorage.setItem(COMPANY_TYPE_STORAGE_KEY, 'general_contractor');
      useAuthStore.getState().logout();
      expect(localStorage.getItem(COMPANY_TYPE_STORAGE_KEY)).toBeNull();
    });

    it('forgets it when another account signs in, and keeps it on a same-user refresh', () => {
      useAuthStore.getState().setTokens(tokenFor('user-a'), '', true, 'a@example.com');
      localStorage.setItem(COMPANY_TYPE_STORAGE_KEY, 'general_contractor');
      useAuthStore.getState().setTokens(tokenFor('user-a'), '', true, 'a@example.com');
      expect(localStorage.getItem(COMPANY_TYPE_STORAGE_KEY)).toBe('general_contractor');
      useAuthStore.getState().setTokens(tokenFor('user-b'), '', true, 'b@example.com');
      expect(localStorage.getItem(COMPANY_TYPE_STORAGE_KEY)).toBeNull();
    });
  });

  describe('refreshAccessToken', () => {
    it('adopts the new access token from the cookie refresh', async () => {
      useAuthStore.getState().setTokens(tokenFor('u1'), '', false, 'a@example.com');
      vi.stubGlobal('fetch', okRefresh(tokenFor('u1') + 'x'));
      const token = await useAuthStore.getState().refreshAccessToken();
      expect(token).toBe(tokenFor('u1') + 'x');
      expect(useAuthStore.getState().accessToken).toBe(token);
    });

    it('returns null without tearing the session down when rejected', async () => {
      useAuthStore.getState().setTokens(tokenFor('u1'), '', false, 'a@example.com');
      vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })));
      expect(await useAuthStore.getState().refreshAccessToken()).toBeNull();
      expect(useAuthStore.getState().isAuthenticated).toBe(true);
    });

    it('returns null on a network failure', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => {
        throw new TypeError('offline');
      }));
      expect(await useAuthStore.getState().refreshAccessToken()).toBeNull();
    });

    it('coalesces concurrent refreshes into a single network call', async () => {
      const fetchMock = okRefresh(tokenFor('u1'));
      vi.stubGlobal('fetch', fetchMock);
      const [a, b, c] = await Promise.all([
        useAuthStore.getState().refreshAccessToken(),
        useAuthStore.getState().refreshAccessToken(),
        useAuthStore.getState().refreshAccessToken(),
      ]);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(a).toBe(b);
      expect(b).toBe(c);
    });
  });
});
