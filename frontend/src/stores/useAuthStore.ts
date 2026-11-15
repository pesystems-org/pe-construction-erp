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
 * access decisions — an admin demoted to viewer retains their old role in the
 * stored JWT until the token expires. Always rely on `userRole` after
 * `syncRoleFromServer` has been called on startup.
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

interface AuthState {
  accessToken: string | null;
  isAuthenticated: boolean;
  /**
   * True while a token-less window is waiting for a sibling tab to answer
   * its cross-window session handoff (see {@link adoptSessionFromSibling}).
   * RequireAuth holds its /login redirect until this settles so "Open in
   * new window" on a session-only login doesn't bounce to the login page.
   */
  sessionHandoffPending: boolean;
  userEmail: string | null;
  /**
   * The signed-in user's id, read from the access token's `sub` claim without
   * verification. It keys what this browser caches per user, so the next
   * person on a shared browser never reads the previous one's entries; it
   * never grants anything. A token refresh keeps it, since `sub` does not
   * change. `null` when signed out or when the token carries no id.
   */
  userId: string | null;
  /**
   * The signed-in user's display name (== their profile ``full_name``; there
   * is no separate display_name field). Populated from the live
   * ``/v1/users/me/`` response by {@link AuthState.syncRoleFromServer} and
   * persisted alongside the email so a reload renders the real name
   * immediately instead of guessing it from the email local-part. ``null``
   * until known.
   */
  userFullName: string | null;
  /**
   * The authoritative role for the current user, sourced from the live
   * `/v1/users/me/` response after login / page load.
   *
   * - On first paint it is pre-populated from the stored JWT (fast, stale).
   * - `syncRoleFromServer()` overwrites it with the DB-authoritative value
   *   so a demoted/promoted user sees the correct UI on the next load.
   */
  userRole: string | null;
  setTokens: (access: string, refresh: string, remember?: boolean, email?: string) => void;
  logout: () => void;
  loadFromStorage: () => void;
  /**
   * Fetch `/v1/users/me/` and overwrite `userRole` (and `userFullName`) with
   * the live DB values.
   */
  syncRoleFromServer: () => Promise<void>;
  /**
   * Exchange the stored refresh token for a fresh access/refresh pair.
   *
   * Returns the new access token on success, or `null` when there is no
   * refresh token or the server rejected it (refresh token expired / user
   * deactivated). On `null` the caller is responsible for logging out — this
   * method intentionally does NOT mutate auth state on failure so a transient
   * network blip doesn't tear down the session.
   *
   * Single-flight: concurrent callers (a burst of 401s from parallel requests)
   * all await the same in-flight refresh rather than firing N refresh calls.
   */
  refreshAccessToken: () => Promise<string | null>;
}

const KEY_ACCESS = 'oe_access_token';
const KEY_REFRESH = 'oe_refresh_token';
const KEY_REMEMBER = 'oe_remember';
const KEY_EMAIL = 'oe_user_email';
const KEY_FULL_NAME = 'oe_user_full_name';
// ── Cross-window session handoff ─────────────────────────────────────────
// ``remember=false`` sessions live in ``sessionStorage``, which is per-tab:
// the browser's "Open in new window" menu creates a top-level context with
// NO opener, so the new window starts with an empty sessionStorage and
// RequireAuth bounces it to /login. The handoff lets the new window adopt
// the session from any still-open sibling: it drops a request key in
// localStorage, every sibling tab's listener answers with its own
// ``RESPONSE_<nonce>`` key, and the requester lifts the tokens into its own
// sessionStorage. Both keys are deleted afterwards — exposure is a few
// milliseconds on the same origin, and remember-me semantics are unchanged:
// the session still dies with the last window, it just isn't pinned to the
// first tab that happened to hold it.
const KEY_HANDOFF_REQ = 'oe_session_handoff_request';
const KEY_HANDOFF_RES_PREFIX = 'oe_session_handoff_response_';
const HANDOFF_TIMEOUT_MS = 350;
const HANDOFF_MAX_AGE_MS = 3_000;
// The company profile the sidebar picks its workspace from. Owned by
// `app/layout/useCompanyWorkspace.ts` (COMPANY_TYPE_STORAGE_KEY), spelled out
// here because importing it would close an import cycle through this store.
const KEY_COMPANY_TYPE = 'oe_company_type';

/** Read the stored refresh token from either storage tier. */
function getStoredRefreshToken(): string | null {
  return localStorage.getItem(KEY_REFRESH) || sessionStorage.getItem(KEY_REFRESH);
}

/**
 * Called at boot by a window that found no token in either storage tier:
 * broadcast a handoff request and wait for a sibling tab to answer.
 * Resolves ``true`` once sibling tokens have been copied into this
 * window's sessionStorage; ``false`` on timeout or any storage failure.
 */
function adoptSessionFromSibling(): Promise<boolean> {
  if (typeof window === 'undefined' || !window.localStorage) {
    return Promise.resolve(false);
  }
  return new Promise<boolean>((resolve) => {
    const nonce = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    const resKey = `${KEY_HANDOFF_RES_PREFIX}${nonce}`;
    const finish = (ok: boolean) => {
      window.removeEventListener('storage', onStorage);
      try {
        localStorage.removeItem(KEY_HANDOFF_REQ);
        localStorage.removeItem(resKey);
      } catch { /* storage unavailable */ }
      resolve(ok);
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key !== resKey || !e.newValue) return;
      try {
        const data = JSON.parse(e.newValue) as { access?: string; refresh?: string };
        if (!data.access || !data.refresh) return;
        sessionStorage.setItem(KEY_ACCESS, data.access);
        sessionStorage.setItem(KEY_REFRESH, data.refresh);
        finish(true);
      } catch { /* malformed payload — ignore */ }
    };
    window.addEventListener('storage', onStorage);
    try {
      localStorage.setItem(KEY_HANDOFF_REQ, JSON.stringify({ nonce, resKey, at: Date.now() }));
    } catch {
      finish(false);
      return;
    }
    window.setTimeout(() => finish(false), HANDOFF_TIMEOUT_MS);
  });
}

// Sibling side: every tab carrying a session answers handoff requests.
// Session-scoped tokens only — a remembered session lives in localStorage,
// which the requesting window already sees and so never asks.
if (typeof window !== 'undefined') {
  window.addEventListener('storage', (e) => {
    if (e.key !== KEY_HANDOFF_REQ || !e.newValue) return;
    try {
      const req = JSON.parse(e.newValue) as { resKey?: string; at?: number };
      const access = sessionStorage.getItem(KEY_ACCESS);
      const refresh = sessionStorage.getItem(KEY_REFRESH);
      if (!req?.resKey || !access || !refresh) return;
      if (typeof req.at === 'number' && Date.now() - req.at > HANDOFF_MAX_AGE_MS) return;
      localStorage.setItem(req.resKey, JSON.stringify({ access, refresh }));
    } catch { /* storage unavailable or malformed — ignore */ }
  });
}

/**
 * Single-flight guard for {@link AuthState.refreshAccessToken}. When a page
 * fires several requests at once and they all 401 on an expired access token,
 * only the first triggers a network refresh; the rest await this promise so we
 * issue exactly one `/auth/refresh` call and never race two token rotations.
 */
let refreshInFlight: Promise<string | null> | null = null;

export const useAuthStore = create<AuthState>((set, get) => ({
  accessToken: null,
  isAuthenticated: false,
  sessionHandoffPending: false,
  userEmail: null,
  userId: null,
  userFullName: null,
  userRole: null,

  setTokens: (access, refresh, remember = false, email) => {
    // Capture the previously signed-in account before we overwrite it below, so
    // we can detect a genuine account switch (a different user signing in on the
    // same browser) versus a same-user token refresh.
    const previousEmail = localStorage.getItem(KEY_EMAIL);
    if (remember) {
      localStorage.setItem(KEY_REMEMBER, '1');
      localStorage.setItem(KEY_ACCESS, access);
      localStorage.setItem(KEY_REFRESH, refresh);
      sessionStorage.removeItem(KEY_ACCESS);
      sessionStorage.removeItem(KEY_REFRESH);
    } else {
      localStorage.removeItem(KEY_REMEMBER);
      localStorage.removeItem(KEY_ACCESS);
      localStorage.removeItem(KEY_REFRESH);
      sessionStorage.setItem(KEY_ACCESS, access);
      sessionStorage.setItem(KEY_REFRESH, refresh);
    }
    if (email) localStorage.setItem(KEY_EMAIL, email);
    // The login response carries only the email; the display name arrives via
    // syncRoleFromServer(). Clear any persisted name from a previous session
    // so a different user's name never briefly leaks into the greeting.
    localStorage.removeItem(KEY_FULL_NAME);
    // On a genuine account switch, drop the previous user's per-browser
    // onboarding fast-path flag. It is set once the dashboard confirms the
    // signed-in user completed onboarding, but it is not scoped per account, so
    // a completed/demo user leaves it behind and the next (brand-new) user on
    // the same browser would never see the first-run wizard - the dashboard
    // redirect short-circuits on the stale flag before it ever consults the
    // server's authoritative per-user ``completed`` value. Clearing only on an
    // email change leaves same-user token refreshes untouched. The cached
    // company profile goes for the same reason: it would show the previous
    // user's workspace until the server answers for the new one.
    if (email && email !== previousEmail) {
      localStorage.removeItem('oe_onboarding_completed');
      localStorage.removeItem(KEY_COMPANY_TYPE);
    }
    set({
      accessToken: access,
      isAuthenticated: true,
      userEmail: email ?? null,
      userId: decodeUserIdFromToken(access),
      userFullName: null,
      userRole: decodeRoleFromToken(access),
    });
  },

  logout: () => {
    localStorage.removeItem(KEY_ACCESS);
    localStorage.removeItem(KEY_REFRESH);
    localStorage.removeItem(KEY_REMEMBER);
    localStorage.removeItem(KEY_EMAIL);
    localStorage.removeItem(KEY_FULL_NAME);
    // The next person to sign in on this browser must not open on this
    // user's workspace while the server answers for them.
    localStorage.removeItem(KEY_COMPANY_TYPE);
    sessionStorage.removeItem(KEY_ACCESS);
    sessionStorage.removeItem(KEY_REFRESH);
    // Desktop builds auto-bootstrap a local owner on /login. A deliberate
    // logout must NOT immediately re-bootstrap the user back in, so mark this
    // session as a manual login. Harmless on web (the flag is only read by the
    // desktop first-run gate). Session-scoped so a fresh launch bootstraps again.
    try {
      sessionStorage.setItem('oe_manual_login', '1');
    } catch {
      // sessionStorage unavailable -- ignore.
    }
    set({
      accessToken: null,
      isAuthenticated: false,
      userEmail: null,
      userId: null,
      userFullName: null,
      userRole: null,
    });
  },

  loadFromStorage: () => {
    const token =
      localStorage.getItem(KEY_ACCESS) || sessionStorage.getItem(KEY_ACCESS);
    // A token-less window may be a "Open in new window" sibling of an
    // authenticated session-only tab: broadcast the handoff request and let
    // RequireAuth hold its redirect while an answer can still arrive.
    if (!token) {
      set({ sessionHandoffPending: true });
      void adoptSessionFromSibling().then((adopted) => {
        set({ sessionHandoffPending: false });
        if (adopted) {
          get().loadFromStorage();
          void get().syncRoleFromServer();
        }
      });
    }
    const email = localStorage.getItem(KEY_EMAIL);
    const fullName = localStorage.getItem(KEY_FULL_NAME);
    set({
      accessToken: token,
      isAuthenticated: Boolean(token),
      userEmail: email,
      userId: decodeUserIdFromToken(token),
      // Hydrate the cached display name so the greeting shows the real name on
      // first paint after a reload; syncRoleFromServer refreshes it from the DB.
      userFullName: fullName,
      // Pre-populate from JWT so the UI renders immediately; syncRoleFromServer
      // will overwrite with the authoritative DB value shortly after.
      userRole: decodeRoleFromToken(token),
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
      const data = (await res.json()) as {
        role?: string;
        email?: string;
        full_name?: string;
      };
      if (typeof data.role === 'string') {
        set({ userRole: data.role });
      }
      // Cache the real display name (== full_name) for the greeting and any
      // other surface; persist it so a reload paints the name without waiting
      // on this round-trip. Ignore an empty/whitespace name.
      const fullName = (data.full_name ?? '').trim();
      if (fullName) {
        try {
          localStorage.setItem(KEY_FULL_NAME, fullName);
        } catch {
          // storage unavailable -- the in-memory value below still applies.
        }
        set({ userFullName: fullName });
      }
    } catch {
      // Network failure — keep the JWT-decoded role as best-effort fallback.
    }
  },

  refreshAccessToken: async () => {
    // Coalesce concurrent refreshes into a single network call.
    if (refreshInFlight) return refreshInFlight;

    const refreshToken = getStoredRefreshToken();
    if (!refreshToken) return null;

    // Whether the original session chose "remember me" decides where the
    // rotated tokens are persisted — mirror it so a refresh doesn't silently
    // migrate a session-only login into localStorage (or vice versa).
    const remember = localStorage.getItem(KEY_REMEMBER) === '1';

    refreshInFlight = (async (): Promise<string | null> => {
      try {
        const res = await fetch('/api/v1/users/auth/refresh/', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ refresh_token: refreshToken }),
        });
        if (!res.ok) {
          // 401 here means the refresh token itself is invalid/expired or the
          // account was deactivated — this is a genuine "must re-login". Any
          // other status (5xx, network hiccup surfaced as a thrown error
          // below) is transient and must NOT log the user out.
          return null;
        }
        const data = (await res.json()) as {
          access_token?: string;
          refresh_token?: string;
        };
        if (!data.access_token || !data.refresh_token) return null;

        const email = get().userEmail ?? undefined;
        get().setTokens(data.access_token, data.refresh_token, remember, email);
        return data.access_token;
      } catch {
        // Network failure — transient. Keep the session intact and let the
        // caller decide to retry later; do not log out.
        return null;
      } finally {
        refreshInFlight = null;
      }
    })();

    return refreshInFlight;
  },
}));

/* ── Cross-tab session coherence ────────────────────────────────────────
 *
 * The remembered session lives in localStorage, shared by every tab on
 * this origin; each tab keeps its own in-memory copy of the access token.
 * Without this listener the copies drift: tab A silently refreshes and
 * tab B keeps a stale token until its next 401 (one wasted doomed round
 * trip), and a logout in tab A leaves tab B looking signed-in until its
 * token expires - one browser, two contradictory sessions.
 *
 * `storage` events fire only in OTHER tabs, so the writer never loops
 * back through this handler.
 *
 * Scope is deliberate:
 *  - A tab whose refresh token is in sessionStorage chose a per-tab
 *    session - localStorage churn is not its business, so it is left
 *    completely alone (that is the session separation contract).
 *  - A remembered-session tab adopts a fresher access token instead of
 *    burning a refresh round trip, and a cleared token means the shared
 *    session was logged out elsewhere.
 */
if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event) => {
    const key = event.key ?? '';
    if (key !== KEY_ACCESS && key !== KEY_REFRESH && key !== KEY_REMEMBER) return;

    // Per-tab sessions are deliberately insulated from the shared store.
    if (sessionStorage.getItem(KEY_REFRESH)) return;

    const { accessToken, logout } = useAuthStore.getState();
    const storedAccess = localStorage.getItem(KEY_ACCESS);

    if (storedAccess && storedAccess !== accessToken) {
      // Another tab refreshed or signed in on the shared session - adopt
      // the fresh token so our next request doesn't take a doomed 401.
      useAuthStore.setState({
        accessToken: storedAccess,
        isAuthenticated: true,
        userId: decodeUserIdFromToken(storedAccess),
        userRole: decodeRoleFromToken(storedAccess),
        userEmail: localStorage.getItem(KEY_EMAIL),
        userFullName: localStorage.getItem(KEY_FULL_NAME),
      });
    } else if (!storedAccess && accessToken) {
      // The shared session was ended in another tab.
      logout();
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
