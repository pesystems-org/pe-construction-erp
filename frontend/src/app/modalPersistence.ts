// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Menu-triggered windows persist until the operator closes them.
 *
 * The app hand-rolls its dialogs: ~60 overlays across ~40 files dismiss on a
 * backdrop pointer event, each wired a little differently (onClick on the
 * dim, onClick on the fixed frame, a document mousedown listener, an
 * e.target===e.currentTarget guard). One stray click outside the dialog and
 * a half-priced norm split, a drilled-in library search or a long form is
 * gone. This module changes the contract once, for every overlay — present
 * and future — without editing each site:
 *
 *   * A capture-phase listener swallows click / mousedown / pointerdown whose
 *     target IS the dim. React never sees the event, so whichever dismiss
 *     handler the overlay wired simply never fires.
 *   * A keydown listener turns Escape into the one universal closer: it finds
 *     the topmost dim and replays a flagged mousedown + click through the
 *     overlay's OWN handlers — busy locks and "don't close" guards inside the
 *     dialog still apply because we never bypass them, we only replay the
 *     pointer events they were already listening for. When the overlay
 *     carries no handler at all, Escape falls back to the dialog's own close
 *     affordance (aria-labelled button or an X icon button).
 *   * The same keydown also stopImmediatePropagation()s so an open window's
 *     own document-level Escape handlers do not fire underneath — nested
 *     windows (library hub over the price drawer) close one layer at a time.
 *     Element-level Escape consumers (a focused input clearing itself) run
 *     before the document and can still stopPropagation up the tree.
 *
 * What counts as "the dim": position fixed|absolute + inset-0 + a dark or
 * blurred surface (bg-black/*, backdrop-blur*), where the element itself is
 * fixed or a fixed full-viewport frame wraps it. Transparent catch-alls —
 * context menus, combobox and popover catchers — carry no dim class and are
 * deliberately untouched, so menus still dismiss on outside click exactly
 * as before. An element or subtree can opt back into outside-click dismissal
 * with `data-allow-outside-click`.
 */

const REPLAY_FLAG = '__oeDismissReplay';

type FlaggedEvent = Event & { [REPLAY_FLAG]?: true };

const cls = (el: Element | null): string =>
  el instanceof HTMLElement && typeof el.className === 'string' ? el.className : '';

const isDim = (s: string) => s.includes('bg-black') || s.includes('backdrop-blur');
const isInset = (s: string) =>
  s.includes('inset-0') || s.includes('inset-x-0') || s.includes('inset-y-0');
const isFixedFrame = (s: string) => s.includes('fixed') && isInset(s);

const optedOut = (el: HTMLElement) => Boolean(el.closest('[data-allow-outside-click]'));

/** Nearest full-viewport fixed ancestor, including the element itself. */
const fixedFrameOf = (el: HTMLElement): HTMLElement | null => {
  let n: HTMLElement | null = el;
  while (n) {
    if (isFixedFrame(cls(n))) return n;
    n = n.parentElement;
  }
  return null;
};

/** The element the pointer lands on when pressing the dim around a dialog. */
const isBackdrop = (el: Element | null): el is HTMLElement => {
  if (!(el instanceof HTMLElement)) return false;
  const s = cls(el);
  if (!s.includes('inset-0')) return false;
  if (!s.includes('fixed') && !s.includes('absolute')) return false;
  if (!isDim(s)) return false;
  if (optedOut(el)) return false;
  return s.includes('fixed') || fixedFrameOf(el) !== null;
};

/**
 * A fixed full-viewport frame that CONTAINS a dim descendant — a drag that
 * starts inside the dialog and releases outside lands here (the click's
 * common ancestor), not on the dim itself.
 */
const isDismissFrame = (el: Element | null): el is HTMLElement => {
  if (!(el instanceof HTMLElement)) return false;
  if (!isFixedFrame(cls(el))) return false;
  if (optedOut(el)) return false;
  return Boolean(
    el.querySelector(
      '[class*="inset-0"][class*="bg-black"], [class*="inset-0"][class*="backdrop-blur"]',
    ),
  );
};

const swallow = (e: Event) => {
  if ((e as FlaggedEvent)[REPLAY_FLAG]) return;
  const t = e.target as Element | null;
  if (isBackdrop(t) || isDismissFrame(t)) e.stopPropagation();
};

const topmostBackdrop = (): HTMLElement | null => {
  let best: HTMLElement | null = null;
  let bestZ = -1;
  document
    .querySelectorAll<HTMLElement>(
      '[class*="inset-0"][class*="bg-black"], [class*="inset-0"][class*="backdrop-blur"]',
    )
    .forEach((el) => {
      if (!isBackdrop(el)) return;
      const z = Number.parseInt(getComputedStyle(el).zIndex, 10);
      const zz = Number.isFinite(z) ? z : 0;
      // >= keeps the later DOM node among equal z — nested windows win.
      if (zz >= bestZ) {
        best = el;
        bestZ = zz;
      }
    });
  return best;
};

const replay = (el: HTMLElement) => {
  for (const type of ['mousedown', 'click'] as const) {
    const ev = new MouseEvent(type, { bubbles: true, cancelable: true });
    (ev as FlaggedEvent)[REPLAY_FLAG] = true;
    el.dispatchEvent(ev);
  }
};

const closeAffordance = (root: HTMLElement): HTMLElement | null =>
  root.querySelector<HTMLElement>(
    'button[aria-label*="lose" i], [role="button"][aria-label*="lose" i],' +
      'button[aria-label*="атвор" i], [role="button"][aria-label*="атвор" i],' +
      'button[aria-label*="dismiss" i], button:has(svg[class*="lucide-x"])',
  );

const onKeyDown = (e: KeyboardEvent) => {
  if (e.key !== 'Escape' || e.defaultPrevented) return;
  const backdrop = topmostBackdrop();
  if (!backdrop) return; // no window open — everyone else's Escape stays untouched
  e.preventDefault();
  e.stopImmediatePropagation();
  const frame = fixedFrameOf(backdrop) ?? backdrop;
  // The dim carries the handler in split overlays; the frame carries it in
  // single-div and target===currentTarget-guarded ones — replay both.
  replay(backdrop);
  if (frame !== backdrop) replay(frame);
  // Overlays with no pointer dismiss at all keep their close on an explicit
  // button; if the replay unmounted the frame there is nothing left to find.
  window.setTimeout(() => {
    if (frame.isConnected) closeAffordance(frame)?.click();
  }, 0);
};

let installed = false;

/**
 * Install the persistence contract. Idempotent; returns a disposer (used by
 * tests). Call once at app start, before any component mounts, so this
 * document-level keydown runs before every later-registered modal handler.
 */
export function installModalPersistence(): () => void {
  if (installed) return () => {};
  installed = true;
  document.addEventListener('click', swallow, true);
  document.addEventListener('mousedown', swallow, true);
  document.addEventListener('pointerdown', swallow, true);
  document.addEventListener('keydown', onKeyDown);
  return () => {
    installed = false;
    document.removeEventListener('click', swallow, true);
    document.removeEventListener('mousedown', swallow, true);
    document.removeEventListener('pointerdown', swallow, true);
    document.removeEventListener('keydown', onKeyDown);
  };
}
