// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { create } from 'zustand';

/**
 * Decode the `role` claim from a JWT access token without external deps.
 *
 * The token shape is `header.payload.signature`, all base64url-encoded JSON.
 * We only need the `role` claim — everything else is verified server-side.
 * Returns the role string, or `null` for any decoding error / missing claim.
 *
 * NOTE: this is used only as the *initial* value until the live `/me` response
 * arrives. Never use the JWT-decoded role as the authoritative source for
 * access decisions — always rely on `userRole` after `syncRoleFromServer`.
 */
function decodeRoleFromToken(token: string | null): string | null {
  const role = decodeTokenPayload(token)?.role;
  return typeof role === 'string' ? role : null;
}

/** The id of the user a token was issued to (the `sub` claim), or `null`. */
function decodeUserIdFromToken(token: string | null): string | null {
  const sub = decodeTokenPayload(token)?.sub;
  return typeof sub === 'string' ? sub : null;
}

function decodeTokenPayload(token: string | null): Record<string, unknown> | null {
  if (!token) return null;
  try {
    const parts = token.split('.');
    if (parts.length !== 3) return null;
    // base64url → base64
    const payload = parts[1]!.replace(/-/g, '+').replace(/_/g, '/');
    const padded = payload + '='.repeat((4 - (payload.length % 4)) % 4);
    const json: unknown = JSON.parse(atob(padded));
    return json !== null && typeof json === 'object' ? (json as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

/*
 * ── Where the credentials live (security audit 2026-11-27) ─────────────────
 *
 * The REFRESH token is an httpOnly, SameSite=Strict cookie the server sets on
 * the auth path. Script never sees it, so an XSS cannot read a long-lived
 * credential out of storage anymore. The server only reads that cookie when
 * the request carries {@link COOKIE_AUTH_HEADERS}.
 *
 * The ACCESS token (short-lived) lives in this store's memory only. A page
 * load starts without one and restores it with a cookie refresh
 * ({@link AuthState.loadFromStorage}); `sessionHandoffPending` is true while
 * that runs so RequireAuth holds its /login redirect.
 *
 * Every tab shares the cookie, so a new tab or window restores the session by
 * itself — the old storage-based cross-window handoff is gone. A logout is
 * broadcast through one storage key so other tabs drop their in-memory token
 * at once instead of at their next refresh.
 *
 * localStorage keeps only non-secret hints: the remember-me choice, the
 * signed-in email and display name.
 */

/** Marks a request as a browser session: refresh token travels as a cookie. */
export const COOKIE_AUTH_HEADERS: Readonly<Record<string, string>> = Object.freeze({ 'X-OE-Cookie-Auth': '1' });

const REFRESH_URL = '/api/v1/users/auth/refresh/';
const LOGOUT_URL = '/api/v1/users/auth/logout/';

// Pre-2026-11-27 builds kept both tokens here. Read once for migration, then wiped.
const LEGACY_KEY_ACCESS = 'oe_access_token';
const LEGACY_KEY_REFRESH = 'oe_refresh_token';
const LEGACY_HANDOFF_KEYS = ['oe_session_handoff_request'];
const KEY_REMEMBER = 'oe_remember';
const KEY_EMAIL = 'oe_user_email';
const KEY_FULL_NAME = 'oe_user_full_name';
/**
 * Non-secret marker: a session was opened in this browser, so a page load
 * should try the refresh cookie. Set by EVERY sign-in path (register, SSO
 * and invite pages pass no email, so the email hint alone missed them and
 * a reload signed those users out), cleared on logout.
 */
const KEY_SESSION_HINT = 'oe_session_hint';
/** Cross-tab signal: `logout:<ts>` / `login:<ts>`. Carries no credential. */
const KEY_AUTH_EVENT = 'oe_auth_event';
// The company profile the sidebar picks its workspace from. Owned by
// `app/layout/useCompanyWorkspace.ts` (COMPANY_TYPE_STORAGE_KEY), spelled out
// here because importing it would close an import cycle through this store.
const KEY_COMPANY_TYPE = 'oe_company_type';

interface AuthState {
  accessToken: string | null;
  isAuthenticated: boolean;
  /**
   * True while a page load restores the session from the refresh cookie.
   * RequireAuth holds its /login redirect until this settles. (Name kept for
   * the existing readers; it used to mean the cross-window handoff.)
   */
  sessionHandoffPending: boolean;
  userEmail: string | null;
  /**
   * The signed-in user's id, read from the access token's `sub` claim without
   * verification. It keys what this browser caches per user, so the next
   * person on a shared browser never reads the previous one's entries; it
   * never grants anything. `null` when signed out.
   */
  userId: string | null;
  /** The signed-in user's display name (profile ``full_name``), or `null`. */
  userFullName: string | null;
  /** Authoritative role after {@link AuthState.syncRoleFromServer}; JWT-decoded until then. */
  userRole: string | null;
  /**
   * Adopt a freshly issued access token. The refresh argument is ignored for
   * browser sessions (the server set it as a cookie) and kept for signature
   * compatibility with the call sites.
   */
  setTokens: (access: string, refresh: string, remember?: boolean, email?: string) => void;
  /** Sign out: end the session on the server, clear this tab, tell the others. */
  logout: () => void;
  /** Page-load bootstrap: restore the session from the refresh cookie. */
  loadFromStorage: () => void;
  /** Fetch `/v1/users/me/` and overwrite `userRole` / `userFullName` with live values. */
  syncRoleFromServer: () => Promise<void>;
  /**
   * Exchange the refresh cookie for a fresh access token. Returns it, or `null`
   * when the server rejected the session or the network failed; on `null` the
   * caller decides (this never tears the session down by itself, so a network
   * blip does not log anyone out). Single-flight across concurrent callers.
   */
  refreshAccessToken: () => Promise<string | null>;
}

function safeLocal(fn: () => void): void {
  try {
    fn();
  } catch {
    /* storage unavailable (private mode, quota) — memory state still applies */
  }
}

/** Remove every pre-cookie token copy from both storage tiers. */
function wipeLegacyTokens(): void {
  safeLocal(() => {
    for (const store of [localStorage, sessionStorage]) {
      store.removeItem(LEGACY_KEY_ACCESS);
      store.removeItem(LEGACY_KEY_REFRESH);
    }
    for (const key of LEGACY_HANDOFF_KEYS) localStorage.removeItem(key);
  });
}

function remembered(): boolean {
  try {
    return localStorage.getItem(KEY_REMEMBER) === '1';
  } catch {
    return false;
  }
}

function broadcast(event: 'login' | 'logout'): void {
  safeLocal(() => localStorage.setItem(KEY_AUTH_EVENT, `${event}:${Date.now()}`));
}

interface RefreshAnswer {
  access: string | null;
  /** True when the server answered 401: the session is gone, not a network blip. */
  rejected: boolean;
}

async function postRefresh(legacyRefreshToken: string | null): Promise<RefreshAnswer> {
  try {
    const res = await fetch(REFRESH_URL, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...COOKIE_AUTH_HEADERS },
      body: JSON.stringify(
        legacyRefreshToken
          ? { refresh_token: legacyRefreshToken, remember: remembered() }
          : { remember: remembered() },
      ),
    });
    if (!res.ok) return { access: null, rejected: res.status === 401 };
    const data = (await res.json()) as { access_token?: string };
    return { access: data.access_token || null, rejected: false };
  } catch {
    return { access: null, rejected: false };
  }
}

/**
 * Single-flight guard for refreshes: a burst of 401s from parallel requests
 * awaits one network refresh instead of firing N.
 */
let refreshInFlight: Promise<string | null> | null = null;

export const useAuthStore = create<AuthState>((set, get) => {
  /** Clear this tab's session without telling the server or other tabs. */
  const clearSession = () => {
    safeLocal(() => {
      localStorage.removeItem(KEY_REMEMBER);
      localStorage.removeItem(KEY_SESSION_HINT);
      localStorage.removeItem(KEY_EMAIL);
      localStorage.removeItem(KEY_FULL_NAME);
      // The next person to sign in on this browser must not open on this
      // user's workspace while the server answers for them.
      localStorage.removeItem(KEY_COMPANY_TYPE);
    });
    wipeLegacyTokens();
    set({
      accessToken: null,
      isAuthenticated: false,
      sessionHandoffPending: false,
      userEmail: null,
      userId: null,
      userFullName: null,
      userRole: null,
    });
  };

  const adopt = (access: string) => {
    set({
      accessToken: access,
      isAuthenticated: true,
      userId: decodeUserIdFromToken(access),
      userRole: get().userRole ?? decodeRoleFromToken(access),
    });
  };

  return {
    accessToken: null,
    isAuthenticated: false,
    sessionHandoffPending: false,
    userEmail: null,
    userId: null,
    userFullName: null,
    userRole: null,

    setTokens: (access, _refresh, remember = false, email) => {
      // Capture the previously signed-in account before we overwrite it below, so
      // we can detect a genuine account switch (a different user signing in on the
      // same browser) versus a same-user token refresh.
      let previousEmail: string | null = null;
      try {
        previousEmail = localStorage.getItem(KEY_EMAIL);
      } catch {
        /* storage unavailable */
      }
      safeLocal(() => {
        localStorage.setItem(KEY_SESSION_HINT, '1');
        if (remember) localStorage.setItem(KEY_REMEMBER, '1');
        else localStorage.removeItem(KEY_REMEMBER);
        if (email) localStorage.setItem(KEY_EMAIL, email);
      });
      wipeLegacyTokens();
      const accountSwitch = Boolean(email && email !== previousEmail);
      if (accountSwitch) {
        // A different user on this browser: drop the previous user's
        // per-browser onboarding fast-path flag, cached company profile and
        // display name so nothing of theirs leaks into the new session.
        safeLocal(() => {
          localStorage.removeItem('oe_onboarding_completed');
          localStorage.removeItem(KEY_COMPANY_TYPE);
          localStorage.removeItem(KEY_FULL_NAME);
        });
      }
      set({
        accessToken: access,
        isAuthenticated: true,
        sessionHandoffPending: false,
        userEmail: email ?? get().userEmail ?? null,
        userId: decodeUserIdFromToken(access),
        userFullName: accountSwitch ? null : get().userFullName,
        userRole: decodeRoleFromToken(access),
      });
      if (accountSwitch) broadcast('login');
    },

    logout: () => {
      // End the session on the server (revokes it, clears the cookie). keepalive
      // lets the request finish even when logout navigates away immediately.
      try {
        void fetch(LOGOUT_URL, {
          method: 'POST',
          credentials: 'same-origin',
          keepalive: true,
          headers: { 'Content-Type': 'application/json', ...COOKIE_AUTH_HEADERS },
          body: '{}',
        }).catch(() => undefined);
      } catch {
        /* fetch unavailable — the cookie still expires with the session */
      }
      clearSession();
      broadcast('logout');
      // Desktop builds auto-bootstrap a local owner on /login. A deliberate
      // logout must NOT immediately re-bootstrap the user back in, so mark this
      // session as a manual login. Harmless on web.
      try {
        sessionStorage.setItem('oe_manual_login', '1');
      } catch {
        /* sessionStorage unavailable */
      }
    },

    loadFromStorage: () => {
      let legacyRefresh: string | null = null;
      let hint = false;
      let email: string | null = null;
      let fullName: string | null = null;
      try {
        legacyRefresh = localStorage.getItem(LEGACY_KEY_REFRESH) || sessionStorage.getItem(LEGACY_KEY_REFRESH);
        email = localStorage.getItem(KEY_EMAIL);
        hint = localStorage.getItem(KEY_SESSION_HINT) === '1';
        fullName = localStorage.getItem(KEY_FULL_NAME);
      } catch {
        /* storage unavailable */
      }
      // Tokens never stay in storage: a pre-cookie session is migrated by the
      // refresh below (the server answers with the cookie) and wiped right away.
      wipeLegacyTokens();
      set({ userEmail: email, userFullName: fullName });
      if (get().accessToken) return;
      // Only someone who signed in on this browser can have a cookie worth asking about.
      if (!legacyRefresh && !email && !hint) return;
      set({ sessionHandoffPending: true });
      void postRefresh(legacyRefresh).then(({ access }) => {
        if (access) {
          adopt(access);
          set({ sessionHandoffPending: false });
          void get().syncRoleFromServer();
        } else {
          set({ sessionHandoffPending: false });
        }
      });
    },

    syncRoleFromServer: async () => {
      const { accessToken } = get();
      if (!accessToken) return;
      try {
        const res = await fetch('/api/v1/users/me/', {
          headers: { Authorization: `Bearer ${accessToken}` },
        });
        if (!res.ok) return; // 401 handled by the app's global error boundary
        const data = (await res.json()) as { role?: string; email?: string; full_name?: string };
        if (typeof data.role === 'string') set({ userRole: data.role });
        const fullName = (data.full_name ?? '').trim();
        if (fullName) {
          safeLocal(() => localStorage.setItem(KEY_FULL_NAME, fullName));
          set({ userFullName: fullName });
        }
        if (typeof data.email === 'string' && data.email && !get().userEmail) {
          safeLocal(() => localStorage.setItem(KEY_EMAIL, data.email as string));
          set({ userEmail: data.email });
        }
      } catch {
        // Network failure — keep the JWT-decoded role as best-effort fallback.
      }
    },

    refreshAccessToken: async () => {
      if (refreshInFlight) return refreshInFlight;
      refreshInFlight = (async (): Promise<string | null> => {
        try {
          const { access } = await postRefresh(null);
          if (!access) return null;
          adopt(access);
          return access;
        } finally {
          refreshInFlight = null;
        }
      })();
      return refreshInFlight;
    },
  };
});

/* ── Cross-tab session coherence ────────────────────────────────────────
 * `storage` events fire only in OTHER tabs. A logout anywhere drops this
 * tab's in-memory token now (the server already revoked the session); a
 * sign-in elsewhere lets a signed-out tab pick the session up from the
 * shared cookie without a reload.
 */
if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event) => {
    if (event.key !== KEY_AUTH_EVENT || !event.newValue) return;
    const state = useAuthStore.getState();
    if (event.newValue.startsWith('logout:')) {
      if (state.isAuthenticated) {
        // Local clear only: the tab that logged out already told the server.
        useAuthStore.setState({
          accessToken: null,
          isAuthenticated: false,
          sessionHandoffPending: false,
          userEmail: null,
          userId: null,
          userFullName: null,
          userRole: null,
        });
      }
    } else if (event.newValue.startsWith('login:') && !state.isAuthenticated) {
      void state.refreshAccessToken().then((access) => {
        if (access) void useAuthStore.getState().syncRoleFromServer();
      });
    }
  });
}

/**
 * Roles that count as "granted further privileges" for the access gates.
 *
 * Operator ruling (2026-10-29): a default user is anyone who registered
 * and signed in without being promoted — they see only the Overview,
 * Automation & AI, Cost Data and Estimating nav groups, every admin
 * affordance hidden, and hidden routes bounce to /404. `admin`,
 * `superuser` and `owner` are the privileged set; `manager`, `editor`,
 * `viewer` and any future unprivileged role are default users. This is
 * the ONE definition — nav rows, route guards and button hides all read
 * it so the answer can never drift between surfaces.
 */
export const PRIVILEGED_ROLES: ReadonlySet<string> = new Set(['admin', 'superuser', 'owner']);

/** Non-hook variant for guards, reducers and other non-React code. */
export function isPrivilegedRole(role: string | null | undefined): boolean {
  return role != null && PRIVILEGED_ROLES.has(role);
}

/** True while the signed-in user holds a privileged role (admin-grade). */
export function useIsPrivileged(): boolean {
  return useAuthStore((s) => isPrivilegedRole(s.userRole));
}
