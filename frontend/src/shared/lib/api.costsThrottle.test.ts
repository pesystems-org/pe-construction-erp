// @ts-nocheck
/**
 * ``apiGet`` corpus-search throttle — the client side of the 503-storm fix.
 *
 * Nine concurrent ``GET /v1/costs/?q=…`` calls held backend pool
 * connections for 80+ s each and exhausted the pool behind every other
 * endpoint. ``apiGet`` now queues collection searches at two in-flight
 * slots so a single client can never stage that pile-up. These tests pin:
 * max two concurrent fetches, FIFO drain on completion, and that only the
 * ``/v1/costs/`` collection path is throttled (autocomplete + single-item
 * GETs bypass the queue).
 *
 * The throttle is module-level state, so each test re-imports ``./api``
 * after ``vi.resetModules()`` to get a clean budget — otherwise a queued
 * request from one test holds a slot into the next.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';

const okJson = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });

const tick = () => new Promise((r) => setTimeout(r, 15));

/** Fresh ``./api`` module + a fetch stub whose resolutions we control. */
async function setupHarness() {
  vi.resetModules();
  const { apiGet } = await import('./api');
  const pending: Array<{ url: string; resolve: (v: unknown) => void }> = [];
  const calls: string[] = [];
  vi.stubGlobal('fetch', (url: string) => {
    calls.push(url);
    let resolve!: (v: unknown) => void;
    const promise = new Promise((res) => (resolve = res));
    pending.push({ url, resolve });
    return promise;
  });
  /** Resolve every fetch pending right now; queued requests that fire
   *  afterwards are picked up by the next call. */
  const flush = async (rounds = 20) => {
    for (let i = 0; i < rounds && pending.length; i++) {
      for (const d of pending.splice(0)) d.resolve(okJson({ items: [] }));
      await tick();
    }
  };
  return { apiGet, pending, calls, flush };
}

describe('apiGet /v1/costs/ throttle', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('caps concurrent /v1/costs/ collection calls at two', async () => {
    const { apiGet, pending, calls, flush } = await setupHarness();
    const settled: string[] = [];
    const track = (p: Promise<unknown>, tag: string) =>
      p.then(() => settled.push(tag), () => settled.push(`${tag}:err`));

    const p1 = track(apiGet('/v1/costs/?q=a'), 'a');
    const p2 = track(apiGet('/v1/costs/?q=b'), 'b');
    const p3 = track(apiGet('/v1/costs/?q=c'), 'c');
    const p4 = track(apiGet('/v1/costs/?q=d'), 'd');
    await tick();

    // Two in flight, two queued behind the semaphore.
    expect(calls).toHaveLength(2);

    await flush();
    expect(calls).toHaveLength(4);
    await Promise.allSettled([p1, p2, p3, p4]);
    expect(settled).toHaveLength(4);
  });

  it('queued searches fire FIFO after a slot frees', async () => {
    const { apiGet, pending, calls, flush } = await setupHarness();
    const p1 = apiGet('/v1/costs/?q=first');
    const p2 = apiGet('/v1/costs/?q=second');
    const p3 = apiGet('/v1/costs/?q=third');
    await tick();
    expect(calls).toHaveLength(2);

    // Free one slot - the third call fires.
    pending[0].resolve(okJson({}));
    await p1;
    await tick();
    expect(calls).toHaveLength(3);
    expect(calls[2]).toContain('third');

    await flush();
    await Promise.allSettled([p2, p3]);
  });

  it('does not throttle single-item costs GETs or autocomplete', async () => {
    const { apiGet, calls, flush } = await setupHarness();
    const ps = [
      apiGet('/v1/costs/abc-123/'),
      apiGet('/v1/costs/autocomplete/?q=wall'),
      apiGet('/v1/costs/abc-456/'),
      apiGet('/v1/costs/autocomplete/?q=roof'),
    ];
    await tick();
    expect(calls).toHaveLength(4);
    await flush();
    await Promise.allSettled(ps);
  });

  it('does not throttle non-costs endpoints', async () => {
    const { apiGet, calls, flush } = await setupHarness();
    const ps = [
      apiGet('/v1/boq/boqs/'),
      apiGet('/v1/projects/'),
      apiGet('/v1/users/me'),
    ];
    await tick();
    expect(calls).toHaveLength(3);
    await flush();
    await Promise.allSettled(ps);
  });

  it('releases the slot even when the request fails', async () => {
    const { apiGet, pending, calls, flush } = await setupHarness();
    const p1 = apiGet('/v1/costs/?q=x');
    const p2 = apiGet('/v1/costs/?q=y');
    const p3 = apiGet('/v1/costs/?q=z');
    await tick();
    expect(calls).toHaveLength(2);

    // Reject the first fetch outright - slot must free for the queued call.
    pending[0].resolve(new Response('boom', { status: 500 }));
    await expect(p1).rejects.toBeTruthy();
    await tick();
    expect(calls.filter((u) => u.includes('?q=')).length).toBeGreaterThanOrEqual(3);

    await flush();
    await Promise.allSettled([p2, p3]);
  });
});
