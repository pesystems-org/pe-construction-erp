// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// installDialogDrag — one global delegation layer that makes EVERY
// `[role="dialog"]` in the app movable by its header. The codebase's modal
// contract is uniform (the panel carries role="dialog" and its first child
// div is the title/close header), so a hundred-and-seventy-something dialogs
// gain drag with zero per-modal edits and every future dialog inherits it.
//
// Behaviour:
//  - pointerdown inside the header (not on a button/input/link/tab) grabs
//    the dialog; pointermove translates it, clamped so at least 48px of the
//    header stays inside the viewport — a dialog can never be lost offscreen.
//  - double-click the header snaps it back to its layout position.
//  - `data-no-drag` on the dialog opts a surface out; `data-drag-handle`
//    marks a custom handle for dialogs whose header is not the first child.
//  - cursor affordance (grab/grabbing) is applied on pointerover of a handle.
//
// Text selection inside dialog content is untouched — only the header drags.

const HANDLE_SELECTOR = '[role="dialog"] > div:first-child';
const INTERACTIVE = 'button, a, input, textarea, select, [contenteditable="true"], [role="tab"], [data-no-drag]';
const EDGE_MARGIN = 8;
const HEADER_KEEP = 48;

interface DragState {
  dialog: HTMLElement;
  baseRect: DOMRect;
  offX: number;
  offY: number;
  startX: number;
  startY: number;
}

function findDialog(el: EventTarget | null): HTMLElement | null {
  if (!(el instanceof Element)) return null;
  const dialog = el.closest<HTMLElement>('[role="dialog"]');
  if (!dialog || dialog.hasAttribute('data-no-drag')) return null;
  return dialog;
}

function findHandle(dialog: HTMLElement): HTMLElement | null {
  const explicit = dialog.querySelector<HTMLElement>('[data-drag-handle]');
  if (explicit) return explicit;
  const first = dialog.querySelector<HTMLElement>(HANDLE_SELECTOR);
  if (!first) return null;
  // Header sanity check: the title/close pattern carries a heading or a
  // close button; a bare content div as first child is not a handle.
  if (first.querySelector('h1,h2,h3,h4,[role="heading"],button')) return first;
  return null;
}

export function installDialogDrag(): () => void {
  let drag: DragState | null = null;
  let prevUserSelect = '';

  const onPointerDown = (e: PointerEvent) => {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    const dialog = findDialog(e.target);
    if (!dialog) return;
    const handle = findHandle(dialog);
    if (!handle || !handle.contains(e.target as Node)) return;
    if ((e.target as Element).closest(INTERACTIVE)) return;

    e.preventDefault();
    // The untransformed layout rect: strip the current translate from the
    // live rect so clamping maths stay anchored to where CSS put the panel.
    const rect = dialog.getBoundingClientRect();
    const [, tx = '0', ty = '0'] =
      (dialog.style.transform || '').match(/translate\(([-\d.]+)px,\s*([-\d.]+)px\)/) ?? [];
    const offX = Number(tx);
    const offY = Number(ty);
    drag = {
      dialog,
      baseRect: new DOMRect(rect.x - offX, rect.y - offY, rect.width, rect.height),
      offX,
      offY,
      startX: e.clientX,
      startY: e.clientY,
    };
    prevUserSelect = document.body.style.userSelect;
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'grabbing';
  };

  const onPointerMove = (e: PointerEvent) => {
    if (!drag) return;
    const nextX = drag.offX + (e.clientX - drag.startX);
    const nextY = drag.offY + (e.clientY - drag.startY);
    const { baseRect } = drag;
    // Keep at least HEADER_KEEP px of the header visible on every edge.
    const minX = HEADER_KEEP - baseRect.width - baseRect.x;
    const maxX = window.innerWidth - HEADER_KEEP - baseRect.x;
    const minY = EDGE_MARGIN - baseRect.y;
    const maxY = window.innerHeight - HEADER_KEEP - baseRect.y;
    const x = Math.min(Math.max(nextX, minX), maxX);
    const y = Math.min(Math.max(nextY, minY), maxY);
    drag.dialog.style.transform = `translate(${x}px, ${y}px)`;
  };

  const endDrag = () => {
    if (!drag) return;
    drag = null;
    document.body.style.userSelect = prevUserSelect;
    document.body.style.cursor = '';
  };

  const onPointerOver = (e: PointerEvent) => {
    const dialog = findDialog(e.target);
    if (!dialog) return;
    const handle = findHandle(dialog);
    if (!handle) return;
    const inside = handle.contains(e.target as Node);
    handle.style.cursor = inside ? (drag ? 'grabbing' : 'grab') : '';
    handle.style.touchAction = inside ? 'none' : '';
  };

  // Double-click the header -> snap back to the layout position.
  const onDblClick = (e: MouseEvent) => {
    const dialog = findDialog(e.target);
    if (!dialog) return;
    const handle = findHandle(dialog);
    if (!handle || !handle.contains(e.target as Node)) return;
    if ((e.target as Element).closest(INTERACTIVE)) return;
    dialog.style.transform = '';
  };

  document.addEventListener('pointerdown', onPointerDown, true);
  document.addEventListener('pointermove', onPointerMove, true);
  document.addEventListener('pointerup', endDrag, true);
  document.addEventListener('pointercancel', endDrag, true);
  document.addEventListener('pointerover', onPointerOver, true);
  document.addEventListener('dblclick', onDblClick, true);

  return () => {
    endDrag();
    document.removeEventListener('pointerdown', onPointerDown, true);
    document.removeEventListener('pointermove', onPointerMove, true);
    document.removeEventListener('pointerup', endDrag, true);
    document.removeEventListener('pointercancel', endDrag, true);
    document.removeEventListener('pointerover', onPointerOver, true);
    document.removeEventListener('dblclick', onDblClick, true);
  };
}
