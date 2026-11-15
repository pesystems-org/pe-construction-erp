// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction

/** Distance from the transcript's end (px) that still counts as "at the
 *  bottom" — the same tolerance the dock uses. */
export const TRANSCRIPT_STICK_EPS_PX = 32;

const RETREAT_EPS_PX = 0.5;

/**
 * Follow-the-tail decision gate for the /chat transcript.
 *
 * A bare ``gap < eps`` check is not enough on a live transcript: scroll
 * events also arrive for things the reader never did — our own snap to
 * the end landing, a panel reflow growing ``scrollHeight`` under a fixed
 * viewport, a clamp when content shrank. Read as distance only, each of
 * those transiently reports ``gap >= eps`` and silently killed
 * follow-mode mid-stream; the transcript then alternated between
 * following and freezing — the visible up-down oscillation.
 *
 * The gate separates the two cases a scroll event can carry:
 *
 *   gap < eps            → the viewport IS at the end → follow.
 *   scrollTop retreated  → the only movement a reader's scroll-back can
 *                          produce → stop following.
 *   anything else        → content grew below the fold, our own write
 *                          landed, or a mid-glide smooth scroll frame —
 *                          keep whatever flag we had.
 *
 * Pure state, no DOM — unit-tested in __tests__/scrollPin.test.ts.
 */
export class ChatScrollPin {
  stick = true;
  private lastTop: number | null = null;

  /** Feed a scroll event; returns the follow flag afterwards. */
  observe(scrollTop: number, scrollHeight: number, viewHeight: number): boolean {
    const gap = scrollHeight - scrollTop - viewHeight;
    if (gap < TRANSCRIPT_STICK_EPS_PX) {
      this.stick = true;
    } else if (this.lastTop !== null && scrollTop < this.lastTop - RETREAT_EPS_PX) {
      this.stick = false;
    }
    this.lastTop = scrollTop;
    return this.stick;
  }

  /** Baseline for the retreat check when a transcript element mounts. */
  prime(scrollTop: number): void {
    this.lastTop = scrollTop;
  }

  /** Whoever sends wants to see the answer, wherever they had scrolled. */
  followSend(): void {
    this.stick = true;
  }
}
