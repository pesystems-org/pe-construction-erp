// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * PropagateRateModal — the "apply this price to identical lines too?" ask.
 *
 * Opened right after a rate commit (manual rate edit or a match ruling)
 * when the server reports same-BOQ siblings that are still unpriced.
 * Byte-identical lines arrive pre-checked; merely-similar lines (the
 * `d=8см` vs `d=12см` sibling) stay unchecked and show the differing
 * tokens so ticking one is a conscious decision, never a hidden copy.
 * The apply is the ordinary bulk `direct_rate` path — every applied row
 * goes through `update_position`, so totals recompute, the audit log gets
 * one umbrella entry, and the corpus learner folds the siblings into the
 * same operator-priced evidence row rather than minting twins.
 */

import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Loader2 } from 'lucide-react';
import { WideModal, Button, Badge } from '@/shared/ui';
import { useToastStore } from '@/stores/useToastStore';
import { getErrorMessage } from '@/shared/lib/api';
import { formatCurrency } from '@/shared/lib/money';
import { boqApi, type PropagationCandidatesResponse } from './api';
import { localizedUnitCode } from '@/shared/lib/unitLabels';

export interface PropagateRateModalProps {
  /** The loaded candidates response; null keeps the dialog closed. */
  data: PropagationCandidatesResponse | null;
  /** The committed rate to copy onto the checked rows. */
  rate: number;
  currencyCode: string;
  onClose: () => void;
  /** Fired after a successful apply so callers can drop selection state. */
  onApplied?: (appliedIds: string[]) => void;
}

export function PropagateRateModal({
  data,
  rate,
  currencyCode,
  onClose,
  onApplied,
}: PropagateRateModalProps) {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const addToast = useToastStore((s) => s.addToast);
  const candidates = useMemo(() => data?.candidates ?? [], [data]);
  // ``checked === null`` means "untouched" — identical rows start ticked,
  // similar rows start unticked; the first user interaction freezes a real
  // set so late-arriving renders can never re-check an unticked row.
  const [checked, setChecked] = useState<Set<string> | null>(null);
  const selected = useMemo(() => {
    if (checked !== null) return checked;
    return new Set(candidates.filter((c) => c.kind === 'identical').map((c) => c.position_id));
  }, [checked, candidates]);

  const toggle = (id: string) => {
    const next = new Set(selected);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setChecked(next);
  };

  const applyMutation = useMutation({
    mutationFn: (ids: string[]) =>
      boqApi.bulkUpdatePositions(data!.boq_id, { ids, direct_rate: rate }),
    onSuccess: (res, ids) => {
      queryClient.invalidateQueries({ queryKey: ['boq', data!.boq_id] });
      queryClient.invalidateQueries({ queryKey: ['cost-match'] });
      addToast({
        type: 'success',
        title: t('boq.propagate_applied_title', { defaultValue: 'Rate applied' }),
        message: t('boq.propagate_applied_detail', {
          defaultValue: '{{count}} line(s) now carry the same rate.',
          count: res.updated,
        }),
      });
      onApplied?.(ids);
      onClose();
    },
    onError: (err) =>
      addToast({
        type: 'error',
        title: t('boq.propagate_failed', { defaultValue: 'Could not apply the rate' }),
        message: getErrorMessage(err),
      }),
  });

  const open = !!data && candidates.length > 0;
  if (!open) {
    return null;
  }
  const identicalCount = candidates.filter((c) => c.kind === 'identical').length;
  const similarCount = candidates.length - identicalCount;

  return (
    <WideModal
      open={open}
      onClose={onClose}
      busy={applyMutation.isPending}
      size="lg"
      title={t('boq.propagate_title', { defaultValue: 'Apply this rate to identical lines?' })}
      subtitle={t('boq.propagate_subtitle', {
        defaultValue: 'Line {{ordinal}} now carries {{rate}} — the lines below are still unpriced.',
        ordinal: data!.source_ordinal || '—',
        rate: formatCurrency(rate, currencyCode, i18n.language),
      })}
      footer={
        <div className="flex items-center justify-between gap-3">
          <span className="text-xs text-gray-500 dark:text-gray-400">
            {t('boq.propagate_counts', {
              defaultValue: '{{identical}} identical · {{similar}} similar (unchecked)',
              identical: identicalCount,
              similar: similarCount,
            })}
          </span>
          <div className="flex gap-2">
            <Button variant="secondary" onClick={onClose} disabled={applyMutation.isPending}>
              {t('boq.propagate_skip', { defaultValue: 'Skip' })}
            </Button>
            <Button
              variant="primary"
              disabled={selected.size === 0 || applyMutation.isPending}
              onClick={() => applyMutation.mutate([...selected])}
            >
              {applyMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
              {t('boq.propagate_apply', {
                defaultValue: 'Apply to {{count}} line(s)',
                count: selected.size,
              })}
            </Button>
          </div>
        </div>
      }
      testId="propagate-rate-modal"
    >
      <ul className="divide-y divide-gray-200 dark:divide-gray-700">
        {candidates.map((c) => {
          const isChecked = selected.has(c.position_id);
          return (
            <li key={c.position_id}>
              <label className="flex cursor-pointer items-start gap-3 px-1 py-2.5 hover:bg-gray-50 dark:hover:bg-gray-800/60">
                <input
                  type="checkbox"
                  className="mt-1 h-4 w-4"
                  checked={isChecked}
                  onChange={() => toggle(c.position_id)}
                  data-testid={`propagate-check-${c.ordinal}`}
                />
                <span className="min-w-0 flex-1">
                  <span className="flex items-center gap-2">
                    <span className="font-mono text-xs text-gray-500 dark:text-gray-400">#{c.ordinal}</span>
                    {c.kind === 'identical' ? (
                      <Badge variant="success" size="sm">
                        {t('boq.propagate_kind_identical', { defaultValue: 'identical' })}
                      </Badge>
                    ) : c.kind === 'unit_mismatch' ? (
                      <Badge variant="warning" size="sm">
                        {t('boq.propagate_kind_unit_mismatch', {
                          defaultValue: '{{unit}} ≠ {{source}}',
                          unit: localizedUnitCode(c.unit, i18n.language),
                          source: localizedUnitCode(data!.source_unit, i18n.language),
                        })}
                      </Badge>
                    ) : (
                      <Badge variant="warning" size="sm">
                        {t('boq.propagate_kind_similar', { defaultValue: 'differs' })}
                      </Badge>
                    )}
                    <span className="ml-auto text-xs text-gray-500 dark:text-gray-400">
                      {c.quantity ?? '—'} {localizedUnitCode(c.unit, i18n.language)}
                    </span>
                  </span>
                  <span className="mt-0.5 block truncate text-sm text-gray-900 dark:text-gray-100" title={c.description}>
                    {c.description}
                  </span>
                  {c.kind !== 'identical' && c.diff_hint ? (
                    <span className="mt-0.5 block text-xs text-amber-600 dark:text-amber-400">
                      {t('boq.propagate_diff_hint', {
                        defaultValue: 'differs by: {{tokens}}',
                        tokens: c.diff_hint,
                      })}
                    </span>
                  ) : null}
                </span>
              </label>
            </li>
          );
        })}
      </ul>
    </WideModal>
  );
}
