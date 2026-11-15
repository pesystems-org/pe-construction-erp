// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * GlobalProgress — thin animated bar at top of viewport for long operations.
 * Usage: useProgressStore.getState().start() / .done()
 *
 * PERF NOTE (2026-10-17): the rAF tick writes the bar width directly to the
 * DOM (barRef) instead of calling `set({progress})` every frame. The store
 * update version scheduled a normal-priority React render ~60×/s for the
 * whole duration of a route navigation; React Router commits navigations
 * inside startTransition, and every one of those updates preempted the
 * in-flight transition render and forced it to restart — ~500k discarded
 * fiber renders per navigation, ~5s wall time for a page that renders in
 * a fraction of that. Only `isActive` lives in the store now (one update
 * at start, one at done/cancel), so a ticking bar can never preempt a
 * committed navigation.
 */
import { useEffect, useRef, useState } from 'react';
import { create } from 'zustand';

interface ProgressStore {
  isActive: boolean;
  start: () => void;
  done: () => void;
  cancel: () => void;
}

let animationFrame: number | null = null;
let startTime = 0;
let safetyTimer: ReturnType<typeof setTimeout> | null = null;
let doneTimer: ReturnType<typeof setTimeout> | null = null;

/** Latest bar width in % — kept outside React so the rAF tick can paint
 *  without scheduling renders, and so a bar that mounts mid-animation
 *  (the SHOW_DELAY_MS grace) can initialise itself at the right width. */
let latestProgress = 0;

/** The mounted bar element, registered by GlobalProgress while visible.
 *  The tick writes width here directly — no React state per frame. */
let barEl: HTMLDivElement | null = null;

const ANIMATION_DURATION_MS = 10_000; // time to reach 90%
const SAFETY_TIMEOUT_MS = 30_000; // auto-cancel after 30s

function paintProgress(pct: number) {
  latestProgress = pct;
  if (barEl) barEl.style.width = `${pct}%`;
}

export const useProgressStore = create<ProgressStore>((set, get) => ({
  isActive: false,

  start: () => {
    // Clear any pending done/safety timers
    if (doneTimer) {
      clearTimeout(doneTimer);
      doneTimer = null;
    }
    if (safetyTimer) {
      clearTimeout(safetyTimer);
      safetyTimer = null;
    }
    if (animationFrame) {
      cancelAnimationFrame(animationFrame);
      animationFrame = null;
    }

    startTime = performance.now();
    paintProgress(0);
    set({ isActive: true });

    const tick = () => {
      const elapsed = performance.now() - startTime;
      // Ease-out: fast at start, slowing as it approaches 90%
      const t = Math.min(elapsed / ANIMATION_DURATION_MS, 1);
      paintProgress(t * 90);

      if (t < 1 && get().isActive) {
        animationFrame = requestAnimationFrame(tick);
      }
    };
    animationFrame = requestAnimationFrame(tick);

    // Safety timeout: auto-cancel after 30s
    safetyTimer = setTimeout(() => {
      get().cancel();
    }, SAFETY_TIMEOUT_MS);
  },

  done: () => {
    if (animationFrame) {
      cancelAnimationFrame(animationFrame);
      animationFrame = null;
    }
    if (safetyTimer) {
      clearTimeout(safetyTimer);
      safetyTimer = null;
    }

    // Paint 100% BEFORE isActive flips: the component reads
    // latestProgress at render time to decide fade-out vs idle.
    paintProgress(100);
    set({ isActive: false });

    // Reset after the 300ms linger/fade window.
    doneTimer = setTimeout(() => {
      paintProgress(0);
      doneTimer = null;
    }, 300);
  },

  cancel: () => {
    if (animationFrame) {
      cancelAnimationFrame(animationFrame);
      animationFrame = null;
    }
    if (safetyTimer) {
      clearTimeout(safetyTimer);
      safetyTimer = null;
    }
    if (doneTimer) {
      clearTimeout(doneTimer);
      doneTimer = null;
    }
    paintProgress(0);
    set({ isActive: false });
  },
}));

/** Operations faster than this never show the bar — route changes that
 *  resolve instantly (warm chunk + cached data) must not flash chrome. */
const SHOW_DELAY_MS = 150;

export function GlobalProgress() {
  const isActive = useProgressStore((s) => s.isActive);
  const [shown, setShown] = useState(false);
  const fading = !isActive && latestProgress === 100;

  // Visibility lifecycle:
  //   isActive → bar reveals only after the SHOW_DELAY_MS grace, so
  //   instant operations never flash chrome.
  //   done()   → isActive flips with latestProgress=100 → keep the bar
  //   mounted ~300ms so the completion sweep/fade is visible.
  //   cancel() → isActive flips with latestProgress=0 → hide at once.
  useEffect(() => {
    if (isActive) {
      const timer = setTimeout(() => setShown(true), SHOW_DELAY_MS);
      return () => clearTimeout(timer);
    }
    if (latestProgress === 100) {
      const timer = setTimeout(() => setShown(false), 300);
      return () => clearTimeout(timer);
    }
    setShown(false);
  }, [isActive]);

  // While mounted, hand the DOM node to the tick so it can paint width
  // directly (see PERF NOTE above). On mount, sync to where the
  // animation already is — the bar can appear mid-flight.
  const barRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = barRef.current;
    if (!el) return;
    barEl = el;
    el.style.width = `${latestProgress}%`;
    return () => {
      if (barEl === el) barEl = null;
    };
  });

  if (!shown) return null;

  return (
    <div
      style={{
        position: 'fixed',
        top: 0,
        left: 0,
        right: 0,
        height: '3px',
        zIndex: 9999,
        pointerEvents: 'none',
      }}
    >
      <div
        ref={barRef}
        style={{
          height: '100%',
          width: '0%',
          backgroundColor: 'var(--color-oe-blue, #2563eb)',
          transition: fading ? 'width 200ms ease-out, opacity 200ms ease-out' : 'width 100ms linear',
          opacity: fading ? 0 : 1,
          borderRadius: '0 2px 2px 0',
          boxShadow: '0 0 8px var(--color-oe-blue, #2563eb)',
        }}
      />
    </div>
  );
}
