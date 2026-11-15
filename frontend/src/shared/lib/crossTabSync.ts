// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Cross-tab data sync over BroadcastChannel.
 *
 * The SPA keeps per-tab react-query caches: a write in tab A leaves tab B's
 * cached views (pending reviews, position lists, run queues) stale until a
 * refetch happens to fire. That was the visible complaint: "a pending review
 * item still pends after I set the price in the other tab".
 *
 * The bus is deliberately blunt: a successful mutation in one tab posts
 * ``{ type: 'oe:data-changed' }``; every other tab invalidates its entire
 * query cache. Active queries refetch (fresh data), inactive ones are just
 * marked stale - so the cost is a refetch burst in sibling tabs, which is
 * exactly the semantic wanted. No server round trip, no protocol version,
 * same-origin only.
 *
 * Auth state is NOT synced here on purpose: login/logout already flows
 * through the shared localStorage token + storage events; mixing it into the
 * data bus would log a user out of every tab when any tab's write lands.
 */

import type { QueryClient } from '@tanstack/react-query';

const CHANNEL_NAME = 'oe-data-sync-v1';

type SyncMessage = { type: 'oe:data-changed'; path?: string; at?: number };

let channel: BroadcastChannel | null | undefined;

function getChannel(): BroadcastChannel | null {
  if (channel !== undefined) return channel;
  try {
    channel =
      typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(CHANNEL_NAME) : null;
  } catch {
    channel = null;
  }
  return channel;
}

/** Called by the API layer after any successful non-read request. */
export function broadcastDataChanged(path?: string): void {
  try {
    getChannel()?.postMessage({ type: 'oe:data-changed', path, at: Date.now() } satisfies SyncMessage);
  } catch {
    /* a broken channel must never fail the write that triggered it */
  }
}

/**
 * Wire the receiving side once at app boot: any cross-tab data change marks
 * every cached query stale so the next render (or an active query's refetch)
 * shows what the other tab wrote.
 */
export function installCrossTabSync(queryClient: QueryClient): () => void {
  const ch = getChannel();
  if (!ch) return () => {};
  const handler = (event: MessageEvent<SyncMessage>) => {
    if (event.data?.type === 'oe:data-changed') {
      void queryClient.invalidateQueries();
    }
  };
  ch.addEventListener('message', handler);
  return () => ch.removeEventListener('message', handler);
}
