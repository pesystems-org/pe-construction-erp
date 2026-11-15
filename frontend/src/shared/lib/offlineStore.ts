// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Offline data persistence using IndexedDB.
 * Provides caching for API responses and a queue for offline mutations.
 *
 * Uses the raw IndexedDB API (no dependencies) for maximum lightweight.
 */

const DB_NAME = 'oe_offline';
const DB_VERSION = 1;

// Store names
const CACHE_STORE = 'apiCache';
const MUTATION_QUEUE = 'mutationQueue';

/* ── Types ─────────────────────────────────────────────────────────── */

export interface CachedResponse {
  /** API path used as key */
  path: string;
  /** Cached response data */
  data: unknown;
  /** Timestamp of when this was cached */
  cachedAt: number;
  /** Cache expiry in ms (default 1 hour) */
  expiresAt: number;
}

export interface QueuedMutation {
  /** Auto-incremented id */
  id?: number;
  /** HTTP method */
  method: 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  /** API path */
  path: string;
  /** Request body */
  body?: unknown;
  /** Timestamp when queued */
  queuedAt: number;
  /** Number of retry attempts */
  retries: number;
  /**
   * Client-generated key sent as `X-Idempotency-Key` on replay so the
   * server can collapse a mutation that actually landed the first time
   * but whose response was lost (the classic offline double-apply).
   */
  idempotencyKey?: string;
  /**
   * Replay claim timestamp. IndexedDB is shared by every tab on this
   * origin, so on reconnect all open tabs would otherwise replay the
   * same queue concurrently. A claim written inside one readwrite
   * transaction serializes across tabs: the first claimer wins, the
   * rest skip the entry.
   */
  claimedAt?: number;
}

/* ── DB initialization ─────────────────────────────────────────────── */

let dbPromise: Promise<IDBDatabase> | null = null;

function getDB(): Promise<IDBDatabase> {
  if (dbPromise) return dbPromise;

  dbPromise = new Promise<IDBDatabase>((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);

    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(CACHE_STORE)) {
        db.createObjectStore(CACHE_STORE, { keyPath: 'path' });
      }
      if (!db.objectStoreNames.contains(MUTATION_QUEUE)) {
        db.createObjectStore(MUTATION_QUEUE, { keyPath: 'id', autoIncrement: true });
      }
    };

    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });

  return dbPromise;
}

/* ── Cache operations ──────────────────────────────────────────────── */

const DEFAULT_TTL = 60 * 60 * 1000; // 1 hour

/**
 * Cache an API response for offline use.
 */
export async function cacheResponse(path: string, data: unknown, ttl = DEFAULT_TTL): Promise<void> {
  try {
    const db = await getDB();
    const tx = db.transaction(CACHE_STORE, 'readwrite');
    const store = tx.objectStore(CACHE_STORE);
    const entry: CachedResponse = {
      path,
      data,
      cachedAt: Date.now(),
      expiresAt: Date.now() + ttl,
    };
    store.put(entry);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // IndexedDB unavailable — silently fail
  }
}

/**
 * Retrieve a cached response. Returns null if not found or expired.
 */
export async function getCachedResponse<T>(path: string): Promise<T | null> {
  try {
    const db = await getDB();
    const tx = db.transaction(CACHE_STORE, 'readonly');
    const store = tx.objectStore(CACHE_STORE);
    const req = store.get(path);

    return new Promise<T | null>((resolve) => {
      req.onsuccess = () => {
        const entry = req.result as CachedResponse | undefined;
        if (!entry) {
          resolve(null);
          return;
        }
        if (Date.now() > entry.expiresAt) {
          // Expired — clean up
          const delTx = db.transaction(CACHE_STORE, 'readwrite');
          delTx.objectStore(CACHE_STORE).delete(path);
          resolve(null);
          return;
        }
        resolve(entry.data as T);
      };
      req.onerror = () => resolve(null);
    });
  } catch {
    return null;
  }
}

/**
 * Clear all cached responses.
 */
export async function clearCache(): Promise<void> {
  try {
    const db = await getDB();
    const tx = db.transaction(CACHE_STORE, 'readwrite');
    tx.objectStore(CACHE_STORE).clear();
    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
    });
  } catch {
    // ignore
  }
}

/* ── Mutation queue operations ─────────────────────────────────────── */

/**
 * Queue a mutation for later execution when back online.
 *
 * Two safeguards against replay double-applying:
 *
 * - Same-resource dedupe: a second PATCH/PUT/DELETE to an already-queued
 *   method+path collapses into the queued record (latest body wins) —
 *   replaying five queued edits to one position must not fire five
 *   requests. POST is exempt: two POSTs to a collection path are usually
 *   two different creates and must both replay.
 * - Every queued record carries an idempotencyKey; POST creates are the
 *   real hazard (request reached the server, response didn't → replay
   *   creates a duplicate row) and the server honors the key on
 *   position-create.
 */
export async function queueMutation(mutation: Omit<QueuedMutation, 'id'>): Promise<void> {
  try {
    const db = await getDB();
    const tx = db.transaction(MUTATION_QUEUE, 'readwrite');
    const store = tx.objectStore(MUTATION_QUEUE);

    const newKey =
      typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
    const withKey: Omit<QueuedMutation, 'id'> = {
      ...mutation,
      idempotencyKey: mutation.idempotencyKey ?? newKey,
    };

    if (mutation.method !== 'POST') {
      // The dedupe read and its follow-up write must stay inside the same
      // transaction task - an `await` between them can let the transaction
      // deactivate, so the write is issued from `onsuccess` directly.
      const req = store.getAll();
      req.onsuccess = () => {
        const existing = (req.result as QueuedMutation[] | undefined)?.find(
          (m) => m.method === mutation.method && m.path === mutation.path,
        );
        if (existing?.id !== undefined) {
          // Keep an in-flight claim: overwriting the record mid-replay
          // must not silently un-claim it and let a second tab fire too.
          store.put({ ...withKey, id: existing.id, claimedAt: existing.claimedAt });
        } else {
          store.add(withKey);
        }
      };
    } else {
      // POSTs are exempt from method+path dedupe (two creates are usually
      // two rows) - but a byte-identical body is the SAME intent queued
      // twice, e.g. a double submit while offline. Reusing the queued
      // key also means the server's idempotency check sees one logical
      // request, not two unrelated ones.
      const bodyText = mutation.body !== undefined ? JSON.stringify(mutation.body) : '';
      const req = store.getAll();
      req.onsuccess = () => {
        const existing = (req.result as QueuedMutation[] | undefined)?.find(
          (m) =>
            m.method === 'POST' &&
            m.path === mutation.path &&
            (m.body !== undefined ? JSON.stringify(m.body) : '') === bodyText,
        );
        if (existing?.id !== undefined) {
          store.put({ ...existing, queuedAt: mutation.queuedAt });
        } else {
          store.add(withKey);
        }
      };
    }

    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
  } catch {
    // ignore
  }
}

/**
 * Get all queued mutations.
 */
export async function getQueuedMutations(): Promise<QueuedMutation[]> {
  try {
    const db = await getDB();
    const tx = db.transaction(MUTATION_QUEUE, 'readonly');
    const store = tx.objectStore(MUTATION_QUEUE);
    const req = store.getAll();

    return new Promise<QueuedMutation[]>((resolve) => {
      req.onsuccess = () => resolve(req.result ?? []);
      req.onerror = () => resolve([]);
    });
  } catch {
    return [];
  }
}

const CLAIM_TTL_MS = 60_000;

/**
 * Atomically claim a queued mutation for replay. Returns true when this
 * caller became the owner; false when another tab claimed it recently.
 * get+put run inside a single readwrite transaction, which IndexedDB
 * serializes against other tabs' readwrite transactions on the same
 * store - there is no interleaving window to double-claim through.
 */
export async function claimMutation(id: number): Promise<boolean> {
  try {
    const db = await getDB();
    const tx = db.transaction(MUTATION_QUEUE, 'readwrite');
    const store = tx.objectStore(MUTATION_QUEUE);
    let claimed = false;
    const req = store.get(id);
    await new Promise<void>((resolve) => {
      req.onsuccess = () => {
        const entry = req.result as QueuedMutation | undefined;
        if (!entry) {
          // Another tab already replayed and removed it - do not fire.
          claimed = false;
          return;
        }
        const stale = !entry.claimedAt || Date.now() - entry.claimedAt > CLAIM_TTL_MS;
        if (stale) {
          entry.claimedAt = Date.now();
          store.put(entry);
          claimed = true;
        }
      };
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
    return claimed;
  } catch {
    return true; // fail-open: a broken claim check must not strand the queue
  }
}

/**
 * Release a claim after a failed replay so the next online event can
 * retry the mutation.
 */
export async function releaseMutationClaim(id: number): Promise<void> {
  try {
    const db = await getDB();
    const tx = db.transaction(MUTATION_QUEUE, 'readwrite');
    const store = tx.objectStore(MUTATION_QUEUE);
    const req = store.get(id);
    req.onsuccess = () => {
      const entry = req.result as QueuedMutation | undefined;
      if (entry && entry.claimedAt) {
        delete entry.claimedAt;
        store.put(entry);
      }
    };
    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
  } catch {
    // ignore
  }
}

/**
 * Remove a mutation from the queue after successful replay.
 */
export async function removeMutation(id: number): Promise<void> {
  try {
    const db = await getDB();
    const tx = db.transaction(MUTATION_QUEUE, 'readwrite');
    tx.objectStore(MUTATION_QUEUE).delete(id);
    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
    });
  } catch {
    // ignore
  }
}

/**
 * Clear the entire mutation queue.
 */
export async function clearMutationQueue(): Promise<void> {
  try {
    const db = await getDB();
    const tx = db.transaction(MUTATION_QUEUE, 'readwrite');
    tx.objectStore(MUTATION_QUEUE).clear();
    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
    });
  } catch {
    // ignore
  }
}
