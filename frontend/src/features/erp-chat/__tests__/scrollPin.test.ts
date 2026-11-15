// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// The follow-the-tail gate the /chat transcript runs every scroll event
// through (full-page/left/scrollPin.ts). The bug it pins: a bare
// "gap < 32px" check could not tell a reader's scroll-back from a reflow
// transient — growth below the fold, our own snap landing, a panel
// resize — so mid-stream reflows silently killed follow-mode and the
// transcript alternated between following and freezing.
//
// Run:  npx vitest run src/features/erp-chat/__tests__/scrollPin.test.ts

import { describe, it, expect } from 'vitest';
import { ChatScrollPin, TRANSCRIPT_STICK_EPS_PX } from '../full-page/left/scrollPin';

const VIEW = 400;

describe('ChatScrollPin', () => {
  it('keeps following while content grows below the fold mid-stream', () => {
    const pin = new ChatScrollPin();
    pin.prime(600);
    expect(pin.observe(600, 1000, VIEW)).toBe(true); // snapped at the end
    // A chunk lands: scrollHeight grows, scrollTop untouched — distance
    // says ">= eps" but nobody scrolled. The old check un-stuck here.
    expect(pin.observe(600, 1300, VIEW)).toBe(true);
    expect(pin.observe(600, 1600, VIEW)).toBe(true);
    // The coalesced snap lands — still at the end.
    expect(pin.observe(1200, 1600, VIEW)).toBe(true);
  });

  it('a stale scroll event during a panel reflow cannot un-stick', () => {
    const pin = new ChatScrollPin();
    pin.prime(600);
    pin.observe(600, 1000, VIEW);
    // Right panel expanding re-wraps the transcript taller; a pending
    // scroll event reports the transient gap with no retreat.
    expect(pin.observe(600, 1400, VIEW)).toBe(true);
  });

  it('stops following only when the reader actually scrolls back up', () => {
    const pin = new ChatScrollPin();
    pin.prime(600);
    pin.observe(600, 1000, VIEW); // at the end
    pin.observe(560, 1000, VIEW); // pulled up past the tolerance
    expect(pin.stick).toBe(false);
    // Reading on while more content streams in — stays free.
    expect(pin.observe(560, 1400, VIEW)).toBe(false);
    // Scrolling back down mid-way does not re-engage until near the end.
    expect(pin.observe(540, 1400, VIEW)).toBe(false);
    expect(pin.observe(1400 - VIEW - TRANSCRIPT_STICK_EPS_PX + 4, 1400, VIEW)).toBe(true);
  });

  it('a clamp-shrink is distance, not retreat — the flag survives', () => {
    const pin = new ChatScrollPin();
    pin.prime(600);
    pin.observe(600, 1000, VIEW);
    // Content got shorter: scrollTop clamped to the new max by the
    // browser itself. Position moved, distance did not.
    expect(pin.observe(300, 700, VIEW)).toBe(true);
  });

  it('followSend re-engages whoever just asked a question', () => {
    const pin = new ChatScrollPin();
    pin.prime(600);
    pin.observe(600, 1000, VIEW);
    pin.observe(500, 1000, VIEW);
    expect(pin.stick).toBe(false);
    pin.followSend();
    expect(pin.stick).toBe(true);
    // The send glide is smooth: mid-animation positions report gap >=
    // eps with rising scrollTop — growth semantics, not retreat.
    expect(pin.observe(700, 1600, VIEW)).toBe(true);
    expect(pin.observe(1100, 1600, VIEW)).toBe(true);
    expect(pin.observe(1200, 1600, VIEW)).toBe(true); // landed
  });
});
