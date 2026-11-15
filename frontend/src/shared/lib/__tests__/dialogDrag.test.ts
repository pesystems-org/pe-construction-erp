// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// installDialogDrag — the global delegation layer that makes every
// `[role="dialog"]` movable by its header. JSDOM has no layout, so
// getBoundingClientRect is stubbed to a fixed box; what is pinned is the
// behavioural contract: header drags move the panel, interactive controls
// inside the header do not, the panel can never leave the viewport, and
// double-click snaps it home.

import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { installDialogDrag } from '../dialogDrag';

const RECT = { x: 100, y: 80, width: 400, height: 300 } as const;

function buildDialog(opts: { noDrag?: boolean } = {}) {
  const overlay = document.createElement('div');
  overlay.innerHTML = `
    <div role="dialog" ${opts.noDrag ? 'data-no-drag' : ''}>
      <div class="header"><h2>Title</h2><button aria-label="Close">x</button></div>
      <div class="body"><input value="field" /></div>
    </div>`;
  document.body.appendChild(overlay);
  const dialog = overlay.querySelector<HTMLElement>('[role="dialog"]')!;
  dialog.getBoundingClientRect = () =>
    new DOMRect(RECT.x, RECT.y, RECT.width, RECT.height);
  return {
    dialog,
    header: dialog.querySelector<HTMLElement>('.header')!,
    body: dialog.querySelector<HTMLElement>('.body')!,
    closeBtn: dialog.querySelector<HTMLElement>('button')!,
    input: dialog.querySelector<HTMLElement>('input')!,
  };
}

function fire(target: EventTarget, type: string, x = 0, y = 0) {
  target.dispatchEvent(
    new MouseEvent(type, { bubbles: true, clientX: x, clientY: y, button: 0 }),
  );
}

describe('installDialogDrag', () => {
  let uninstall: () => void;

  beforeEach(() => {
    uninstall = installDialogDrag();
    // jsdom reports a 0x0 viewport; pretend a desktop one.
    Object.defineProperty(window, 'innerWidth', { value: 1280, configurable: true });
    Object.defineProperty(window, 'innerHeight', { value: 800, configurable: true });
  });

  afterEach(() => {
    uninstall();
    document.body.innerHTML = '';
    document.body.style.userSelect = '';
    document.body.style.cursor = '';
  });

  it('dragging the header translates the dialog', () => {
    const { dialog, header } = buildDialog();
    fire(header, 'pointerdown', 200, 100);
    fire(document, 'pointermove', 260, 140);
    fire(document, 'pointerup');
    expect(dialog.style.transform).toBe('translate(60px, 40px)');
  });

  it('clamps so the header cannot leave the viewport', () => {
    const { dialog, header } = buildDialog();
    fire(header, 'pointerdown', 200, 100);
    fire(document, 'pointermove', -5000, -5000);
    fire(document, 'pointerup');
    // y is clamped to keep the header inside the top edge.
    const m = dialog.style.transform.match(/translate\((-?[\d.]+)px, (-?[\d.]+)px\)/)!;
    expect(Number(m[2])).toBeGreaterThanOrEqual(-RECT.y + 8);
  });

  it('a pointerdown on a header button does not start a drag', () => {
    const { dialog, closeBtn } = buildDialog();
    fire(closeBtn, 'pointerdown', 380, 95);
    fire(document, 'pointermove', 600, 300);
    fire(document, 'pointerup');
    expect(dialog.style.transform).toBe('');
  });

  it('a pointerdown on dialog content does not start a drag', () => {
    const { dialog, input } = buildDialog();
    fire(input, 'pointerdown', 200, 250);
    fire(document, 'pointermove', 400, 400);
    fire(document, 'pointerup');
    expect(dialog.style.transform).toBe('');
  });

  it('double-click on the header resets the position', () => {
    const { dialog, header } = buildDialog();
    fire(header, 'pointerdown', 200, 100);
    fire(document, 'pointermove', 300, 200);
    fire(document, 'pointerup');
    expect(dialog.style.transform).not.toBe('');
    fire(header, 'dblclick', 200, 100);
    expect(dialog.style.transform).toBe('');
  });

  it('data-no-drag on the dialog opts the surface out', () => {
    const { dialog, header } = buildDialog({ noDrag: true });
    fire(header, 'pointerdown', 200, 100);
    fire(document, 'pointermove', 400, 300);
    fire(document, 'pointerup');
    expect(dialog.style.transform).toBe('');
  });
});
