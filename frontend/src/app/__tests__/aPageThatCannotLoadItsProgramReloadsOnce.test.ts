// 2026-11-29: after a deploy the entry script of the page held in the offline
// cache answered 404 and the site stayed a blank white page. public/boot-guard.js
// (fixed name, loaded before the program) drops the caches and reloads once.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'fs';
import path from 'path';

const ROOT = path.resolve(__dirname, '../../..');
const GUARD = readFileSync(path.join(ROOT, 'public/boot-guard.js'), 'utf-8');
const INDEX = readFileSync(path.join(ROOT, 'index.html'), 'utf-8');

function failedToLoad(tag: 'script' | 'link', url: string) {
  const el = document.createElement(tag);
  if (tag === 'script') (el as HTMLScriptElement).src = url;
  else (el as HTMLLinkElement).href = url;
  document.body.appendChild(el);
  el.dispatchEvent(new Event('error'));          // a resource error: does not bubble
}

describe('a page that cannot load its program', () => {
  const reload = vi.fn();
  const dropped: string[] = [];
  const unregister = vi.fn().mockResolvedValue(true);
  let realLocation: Location;

  beforeEach(() => {
    sessionStorage.clear();
    reload.mockClear();
    unregister.mockClear();
    dropped.length = 0;
    realLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...realLocation, reload } });
    Object.defineProperty(window, 'caches', {
      configurable: true,
      value: {
        keys: () => Promise.resolve(['workbox-precache-v2']),
        delete: (n: string) => { dropped.push(n); return Promise.resolve(true); },
      },
    });
    Object.defineProperty(navigator, 'serviceWorker', {
      configurable: true,
      value: { getRegistrations: () => Promise.resolve([{ unregister }]) },
    });
    // eslint-disable-next-line no-new-func
    new Function(GUARD)();
  });
  afterEach(() => {
    Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  });

  it('is loaded before the program, from a file with a fixed name', () => {
    const guard = INDEX.indexOf('<script src="/boot-guard.js"></script>');
    const program = INDEX.indexOf('<script type="module"');
    expect(guard).toBeGreaterThan(-1);
    expect(guard).toBeLessThan(program);
    // the build moves the program's tag up into the head: the guard has to sit above every
    // stylesheet and script there, or the failure can arrive before the guard listens
    expect(guard).toBeLessThan(INDEX.indexOf('<link rel="stylesheet"'));
    expect(guard).toBeLessThan(INDEX.indexOf('<title>'));
  });

  it('drops the offline caches, lets the worker go and reloads when the entry script is gone', async () => {
    failedToLoad('script', 'https://erp.example/assets/index-OLDHASH.js');
    await vi.waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    expect(dropped).toEqual(['workbox-precache-v2']);
    expect(unregister).toHaveBeenCalledTimes(1);
  });

  it('reloads once, not in a loop', async () => {
    failedToLoad('script', 'https://erp.example/assets/index-OLDHASH.js');
    await vi.waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    failedToLoad('link', 'https://erp.example/assets/index-OLDHASH.css');
    await new Promise((r) => setTimeout(r, 30));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('leaves other failures alone (an image, a third-party script)', async () => {
    failedToLoad('script', 'https://elsewhere.example/widget.js');
    await new Promise((r) => setTimeout(r, 30));
    expect(reload).not.toHaveBeenCalled();
  });
});
