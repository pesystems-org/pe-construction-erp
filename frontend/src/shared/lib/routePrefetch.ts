// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Idle prefetch of route chunks.
 *
 * Every page in `app/App.tsx` is a `React.lazy` boundary, so the first
 * visit to a route pays the full chunk download + parse on the click.
 * The routes below are the heavy, everyday surfaces (the ag-grid BOQ
 * editor alone is the single biggest chunk in the bundle) — pulling them
 * while the browser is idle turns the common tab-switch into a cache
 * hit instead of a spinner.
 *
 * `import()` here resolves through the exact same module specifiers the
 * lazy boundaries use, so the prefetched chunk is the chunk the route
 * later renders — the browser module cache dedupes the rest.
 *
 * Scheduling: each candidate runs inside its own `requestIdleCallback`
 * with a hard timeout, so prefetch work never competes with input or
 * paint, and never fires before first mount settles. `setTimeout` is the
 * fallback for environments without `requestIdleCallback` (tests, older
 * embedded webviews).
 */

/** Chunk loaders, in the order users most commonly reach them. */
const ROUTE_LOADERS: ReadonlyArray<() => Promise<unknown>> = [
  () => import('@/features/boq/BOQEditorPage'),
  () => import('@/features/costmodel/CostModelPage'),
  () => import('@/features/catalog/CatalogPage'),
  () => import('@/features/takeoff/TakeoffPage'),
  () => import('@/features/tendering/TenderingPage'),
  () => import('@/features/schedule/SchedulePage'),
  () => import('@/features/reports/ReportsPage'),
  () => import('@/features/analytics/AnalyticsPage'),
];

const IDLE_TIMEOUT_MS = 4000;

type IdleWindow = Window & {
  requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
};

/**
 * Kick off idle prefetching. Safe to call once at startup; errors inside
 * a loader are swallowed — a prefetch miss just means the route loads on
 * demand, exactly as before.
 */
export function prefetchRouteChunks(): void {
  const w = window as IdleWindow;
  const schedule =
    typeof w.requestIdleCallback === 'function'
      ? (cb: () => void) => w.requestIdleCallback!(cb, { timeout: IDLE_TIMEOUT_MS })
      : (cb: () => void) => window.setTimeout(cb, 1500);

  for (const load of ROUTE_LOADERS) {
    schedule(() => {
      // `.catch(() => {})` — a missing chunk mid-deploy surfaces through
      // `vite:preloadError` on the navigation that actually needs it;
      // prefetch must never be the thing that reports it.
      void load().catch(() => {});
    });
  }
}
