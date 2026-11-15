import { useCallback, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Loader2, Sparkles, X } from 'lucide-react';
import type { CopilotAction, Position } from './api';
import { boqApi } from './api';
import { isPending, PRESELECT_THRESHOLD, ReviewList } from './AIPositionCopilot';

/**
 * One position's pending copilot turn, produced by the bulk "Find price with
 * AI" run. ``messageId`` is the assistant turn the review endpoint writes
 * decisions onto; ``actions`` mirrors it and is refreshed after each review.
 */
export interface BulkAIEntry {
  position: Position;
  messageId: string;
  actions: CopilotAction[];
}

interface BulkAIReviewDrawerProps {
  entries: BulkAIEntry[];
  /** Mirrors an applied position into the editor cache + undo stack. */
  onReviewApplied: (position: Position) => void;
  onClose: () => void;
}

/**
 * Aggregate review surface for the bulk AI price search. Every proposal the
 * run produced is listed under its position; accepting or rejecting here
 * calls the exact same ``copilot/review`` endpoint the per-position copilot
 * uses, so a confirmation carries identical weight (server applies the stored
 * payload, statuses persist on the turn). Nothing is applied implicitly:
 * each suggestion waits for an explicit Accept - individually, per position,
 * or via Apply selected / Accept all.
 */
export function BulkAIReviewDrawer({ entries, onReviewApplied, onClose }: BulkAIReviewDrawerProps) {
  const { t } = useTranslation();

  /** Live copy of the groups; a review rewrites its message's actions. */
  const [groups, setGroups] = useState<BulkAIEntry[]>(entries);
  /** Checked suggestions, keyed `${messageId}:${idx}` like the copilot. */
  const [selected, setSelected] = useState<Set<string>>(() => {
    const init = new Set<string>();
    for (const g of entries) {
      g.actions.forEach((a, idx) => {
        if (isPending(a) && (a.confidence ?? 0) >= PRESELECT_THRESHOLD) {
          init.add(`${g.messageId}:${idx}`);
        }
      });
    }
    return init;
  });
  /** Message ids whose review request is in flight. */
  const [busy, setBusy] = useState<Set<string>>(new Set());
  /** A drawer-wide apply is in flight; every control waits for it. */
  const [busyAll, setBusyAll] = useState(false);
  const [applyError, setApplyError] = useState(false);

  const pendingTotal = useMemo(
    () => groups.reduce((sum, g) => sum + g.actions.filter(isPending).length, 0),
    [groups],
  );
  const toggleSelected = useCallback((key: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  /** One review call for one position's turn; updates that group's actions. */
  const reviewGroup = useCallback(
    async (entry: BulkAIEntry, accept: number[], reject: number[]) => {
      if (accept.length === 0 && reject.length === 0) return;
      setBusy((prev) => new Set(prev).add(entry.messageId));
      try {
        const resp = await boqApi.positionCopilotReview(
          entry.position.id,
          entry.messageId,
          accept,
          reject,
        );
        const nextActions = resp.message.actions ?? entry.actions;
        setGroups((prev) =>
          prev.map((g) =>
            g.messageId === entry.messageId ? { ...g, actions: nextActions } : g,
          ),
        );
        // Indices that were decided are no longer selectable.
        setSelected((prev) => {
          const next = new Set(prev);
          for (const i of accept) next.delete(`${entry.messageId}:${i}`);
          for (const i of reject) next.delete(`${entry.messageId}:${i}`);
          return next;
        });
        onReviewApplied(resp.position);
      } finally {
        setBusy((prev) => {
          const next = new Set(prev);
          next.delete(entry.messageId);
          return next;
        });
      }
    },
    [onReviewApplied],
  );

  /** Apply the checked suggestions (and explicit group accepts) sequentially. */
  const applyAll = useCallback(
    async (mode: 'selected' | 'accept_all' | 'reject_all') => {
      setBusyAll(true);
      setApplyError(false);
      try {
        for (const g of groups) {
          const pendingIdx = g.actions
            .map((a, idx) => (isPending(a) ? idx : -1))
            .filter((idx) => idx >= 0);
          if (pendingIdx.length === 0) continue;
          let accept: number[] = [];
          let reject: number[] = [];
          if (mode === 'accept_all') accept = pendingIdx;
          else if (mode === 'reject_all') reject = pendingIdx;
          else accept = pendingIdx.filter((idx) => selected.has(`${g.messageId}:${idx}`));
          if (accept.length === 0 && reject.length === 0) continue;
          try {
            await reviewGroup(g, accept, reject);
          } catch {
            setApplyError(true);
          }
        }
      } finally {
        setBusyAll(false);
      }
    },
    [groups, reviewGroup, selected],
  );

  return (
    <div className="fixed inset-0 z-50 flex justify-end" role="dialog" aria-modal="true">
      <div className="absolute inset-0 bg-black/30" onClick={onClose} />
      <div className="relative flex h-full w-full max-w-lg flex-col border-l border-border-light bg-surface-primary shadow-2xl">
        {/* Header */}
        <div className="flex shrink-0 items-start justify-between gap-3 border-b border-border-light px-4 py-3">
          <div className="min-w-0">
            <h2 className="flex items-center gap-1.5 text-sm font-semibold text-content-primary">
              <Sparkles size={14} className="shrink-0 text-violet-600" />
              {t('boq.bulk_ai_review.title', { defaultValue: 'AI price proposals' })}
            </h2>
            <p className="mt-0.5 text-2xs text-content-tertiary">
              {pendingTotal > 0
                ? t('boq.bulk_ai_review.subtitle', {
                    defaultValue:
                      '{{positions}} positions · {{pending}} suggestions awaiting review',
                    positions: groups.length,
                    pending: pendingTotal,
                  })
                : t('boq.bulk_ai_review.all_done', {
                    defaultValue: 'All suggestions reviewed',
                  })}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={t('common.close', { defaultValue: 'Close' })}
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-content-tertiary hover:bg-surface-secondary hover:text-content-primary transition-colors"
          >
            <X size={15} />
          </button>
        </div>

        {/* Groups */}
        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
          {groups.map((g) => {
            const groupBusy = busyAll || busy.has(g.messageId);
            return (
              <div
                key={g.messageId}
                className="mb-4 rounded-xl border border-border-light bg-surface-elevated px-3 py-2.5"
              >
                <div className="mb-2 min-w-0">
                  <p className="text-2xs font-semibold text-content-secondary break-words">
                    {g.position.ordinal && (
                      <span className="mr-1.5 font-mono text-content-tertiary">
                        {g.position.ordinal}
                      </span>
                    )}
                    {g.position.description}
                  </p>
                </div>
                <ReviewList
                  messageId={g.messageId}
                  actions={g.actions}
                  selected={selected}
                  undoableKeys={new Set()}
                  busy={groupBusy}
                  onToggle={toggleSelected}
                  onReview={(accept, reject) => {
                    void reviewGroup(g, accept, reject).catch(() => setApplyError(true));
                  }}
                />
              </div>
            );
          })}
        </div>

        {/* Footer */}
        <div className="shrink-0 border-t border-border-light px-4 py-3">
          {applyError && (
            <p className="mb-2 text-2xs text-semantic-error">
              {t('boq.bulk_ai_review.apply_failed', {
                defaultValue: 'Some suggestions could not be applied - they stay open for retry.',
              })}
            </p>
          )}
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void applyAll('selected')}
              disabled={busyAll || selected.size === 0}
              className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-md bg-oe-blue px-3 py-1.5 text-xs font-semibold text-white hover:bg-oe-blue-hover disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              {busyAll ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} strokeWidth={3} />}
              {t('boq.copilot.apply_selected', { defaultValue: 'Apply selected' })}
              <span className="rounded-full bg-white/20 px-1.5 tabular-nums">{selected.size}</span>
            </button>
            <button
              type="button"
              onClick={() => void applyAll('accept_all')}
              disabled={busyAll || pendingTotal === 0}
              className="rounded-md border border-oe-blue/40 px-2.5 py-1.5 text-xs font-semibold text-oe-blue hover:bg-oe-blue-subtle/30 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              {t('boq.copilot.accept_all', { defaultValue: 'Accept all' })}
            </button>
            <button
              type="button"
              onClick={() => void applyAll('reject_all')}
              disabled={busyAll || pendingTotal === 0}
              className="rounded-md px-2.5 py-1.5 text-xs font-medium text-content-secondary hover:bg-surface-secondary disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              {t('boq.copilot.reject_all', { defaultValue: 'Reject all' })}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
