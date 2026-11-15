// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Contract of the app-wide modal persistence layer (modalPersistence.ts):
 *
 *   * a pointer landing on the dim around a dialog never reaches the
 *     overlay's own dismiss handler — clicks, mousedowns and pointerdowns on
 *     it are swallowed before any listener sees them;
 *   * Escape replays a flagged mousedown+click through the topmost overlay's
 *     own handlers (busy/lock guards inside still apply) and falls back to
 *     the dialog's close button when the overlay carries no handler;
 *   * transparent catch-alls (context menus, popovers), card veils inside
 *     non-modal containers and opted-out subtrees keep working as before.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { installModalPersistence } from '../modalPersistence';

const DIM = 'inset-0 bg-black/40';

const mount = (html: string) => {
  document.body.innerHTML = html;
};

const click = (el: Element) =>
  el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
const escape = () =>
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

describe('modalPersistence', () => {
  const disposers: Array<() => void> = [];
  afterEach(() => {
    while (disposers.length) disposers.pop()!();
    document.body.innerHTML = '';
  });
  const install = () => disposers.push(installModalPersistence());

  it('swallows click, mousedown and pointerdown on a single-div overlay', () => {
    mount(`<div class="fixed ${DIM} z-50 flex" id="ov"><div id="panel"></div></div>`);
    const ov = document.getElementById('ov')!;
    const spy = vi.fn();
    ov.addEventListener('click', spy);
    const mdSpy = vi.fn();
    ov.addEventListener('mousedown', mdSpy);
    install();

    click(ov);
    ov.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    ov.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true }));
    expect(spy).not.toHaveBeenCalled();
    expect(mdSpy).not.toHaveBeenCalled();
  });

  it('lets clicks inside the dialog bubble normally', () => {
    mount(`<div class="fixed ${DIM} z-50 flex" id="ov"><div id="panel"></div></div>`);
    const ov = document.getElementById('ov')!;
    const spy = vi.fn();
    ov.addEventListener('click', spy);
    install();
    click(document.getElementById('panel')!);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('swallows the dim child of a split overlay (frame carries the handler)', () => {
    mount(
      `<div class="fixed inset-0 z-50 flex justify-end" id="frame">` +
        `<div class="absolute ${DIM}" id="dim"></div>` +
        `<div id="panel"></div></div>`,
    );
    const frame = document.getElementById('frame')!;
    const spy = vi.fn();
    frame.addEventListener('click', spy);
    install();
    click(document.getElementById('dim')!);
    expect(spy).not.toHaveBeenCalled();
  });

  it('Escape replays a click through the overlay own handler', () => {
    mount(`<div class="fixed ${DIM} z-50 flex" id="ov"><div id="panel"></div></div>`);
    const ov = document.getElementById('ov')!;
    const spy = vi.fn();
    ov.addEventListener('click', spy);
    install();
    escape();
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('Escape replays mousedown too — covers onMouseDown dismissers', () => {
    mount(
      `<div class="fixed inset-0 z-50 flex justify-end" id="frame">` +
        `<div class="absolute ${DIM}" id="dim"></div></div>`,
    );
    const frame = document.getElementById('frame')!;
    const spy = vi.fn();
    // mirror the target===currentTarget guard real overlays use
    frame.addEventListener('mousedown', (e) => {
      if (e.target === e.currentTarget) spy();
    });
    install();
    escape();
    // dim-bubbled mousedown fails the guard; the frame replay passes it
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('Escape falls back to the dialog close button when the overlay has no handler', async () => {
    mount(
      `<div class="fixed ${DIM} z-50 flex" id="ov">` +
        `<div id="panel"><button id="x"><svg class="lucide lucide-x"></svg></button></div></div>`,
    );
    const spy = vi.fn();
    document.getElementById('x')!.addEventListener('click', spy);
    install();
    escape();
    await new Promise((r) => setTimeout(r, 5));
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('Escape suppresses lower-layer document handlers — one window at a time', () => {
    mount(`<div class="fixed ${DIM} z-50 flex" id="ov"><div></div></div>`);
    install();
    // a modal's own document Escape registers after the boot-time install
    const lower = vi.fn();
    document.addEventListener('keydown', lower);
    escape();
    expect(lower).not.toHaveBeenCalled();
  });

  it('ignores transparent catch-alls (context menus, popovers)', () => {
    mount(`<div class="fixed inset-0 z-[9998]" id="catcher"></div>`);
    const catcher = document.getElementById('catcher')!;
    const spy = vi.fn();
    catcher.addEventListener('click', spy);
    install();
    click(catcher);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('ignores dim veils inside non-modal containers (cards, tiles)', () => {
    mount(
      `<div class="relative" id="card"><div class="absolute inset-0 bg-black/30" id="veil"></div></div>`,
    );
    const spy = vi.fn();
    document.getElementById('card')!.addEventListener('click', spy);
    install();
    click(document.getElementById('veil')!);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('honours the data-allow-outside-click opt-out', () => {
    mount(
      `<div class="fixed inset-0 z-50" id="frame" data-allow-outside-click>` +
        `<div class="absolute ${DIM}" id="dim"></div></div>`,
    );
    const spy = vi.fn();
    document.getElementById('frame')!.addEventListener('click', spy);
    install();
    click(document.getElementById('dim')!);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('Escape does nothing when no window is open', () => {
    mount(`<div id="plain"></div>`);
    const lower = vi.fn();
    document.addEventListener('keydown', lower);
    install();
    escape();
    expect(lower).toHaveBeenCalledTimes(1); // untouched for everyone else
  });
});
