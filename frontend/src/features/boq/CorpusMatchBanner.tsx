// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * One-click corpus pricing for a BOQ.
 *
 * The flow the whole product is sold on: upload a bill, press one button,
 * get an estimate populated from the local cost corpus. The backend runs
 * the match as a job - a large bill takes minutes, longer than any proxy
 * timeout - so this component starts it, polls it, and can re-attach to a
 * job already running when the page was reloaded mid-match. Behind the
 * button the ordinary cost-match pipeline (chunked runs, tiers, review
 * queue) writes each suggestion onto its position with the evidence tier
 * as ``price_basis`` - so the price carries how strong its evidence is,
 * and lines with no offer stay unpriced rather than guessed.
 *
 * A ruling recorded later in Cost Match re-syncs the position, which is why
 * the summary toast points the reviewer at the queue.
 */
import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { CheckCheck, Coins, Loader2 } from 'lucide-react';


import { Button, ConfirmDialog } from '@/shared/ui';
import { SearchableSelect } from '@/shared/ui/SearchableSelect';
import { useAuthStore } from '@/stores/useAuthStore';
import { useToastStore } from '@/stores/useToastStore';
import {
  fetchBidders,
  fetchCorpusItemCount,
  fetchHealthIdentity,
  getActiveBoqConfirmJob,
  getActiveBoqMatchJob,
  listRuns,
  pollBoqConfirmJob,
  pollBoqMatchJob,
  startBoqConfirmJob,
  startBoqMatchJob,
  type BoqConfirmResponse,
  type BoqMatchRunResponse,
} from '@/features/cost-match/api';

/** Ordered base cascade offered in the match dialog - mirrors
 * ``cost_match.bases.BASE_CHOICES`` on the backend. Checked bases run in
 * this order, each stage receiving only positions the earlier stages left
 * unpriced. */
const COST_BASE_CHOICES = [
  { key: 'sek', label: 'SEK / Buildly', i18nKey: 'boq.corpus_base_sek' },
  { key: 'opr', label: 'Operator price files', i18nKey: 'boq.corpus_base_opr' },
  { key: 'operator', label: 'Operator', i18nKey: 'boq.corpus_base_operator' },
  { key: 'web', label: 'Web sources', i18nKey: 'boq.corpus_base_web' },
  { key: 'cwicr', label: 'CWICR corpus', i18nKey: 'boq.corpus_base_cwicr' },
  { key: 'tenders', label: 'Won tenders', i18nKey: 'boq.corpus_base_tenders' },
  { key: 'learned', label: 'Learned (confirmed)', i18nKey: 'boq.corpus_base_learned' },
  { key: 'labor', label: 'Labour list', i18nKey: 'boq.corpus_base_labor' },
] as const;

interface CorpusMatchBannerProps {
  boqId: string;
  projectId?: string;
  disabled?: boolean;
  /** Currently selected grid rows - enables "Confirm selected". */
  selectedPositionIds?: string[];
  /** Priced-by-machine rows still awaiting a ruling - enables "Confirm all". */
  unconfirmedCount?: number;
  onSelectionConsumed?: () => void;
  /** Fired once when a match run (re)attached to this page completes. */
  onMatchFinished?: () => void;
}

/** Running clock for the in-flight job, ticking once a second. Seeded from
 * the job's ``started_at`` so a page re-attach mid-run resumes at the true
 * elapsed time rather than restarting at zero. */
function ElapsedTimer({ since }: { since: number }) {
  const [, setTick] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => setTick((n) => n + 1), 1000);
    return () => window.clearInterval(id);
  }, []);
  const secs = Math.max(0, Math.floor((Date.now() - since) / 1000));
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  const text =
    m >= 60
      ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2, '0')}:${String(s).padStart(2, '0')}`
      : `${m}:${String(s).padStart(2, '0')}`;
  return (
    <span
      className="inline-flex items-center rounded-full border border-oe-blue/30 bg-oe-blue/10 px-1.5 py-px font-mono text-2xs font-medium tabular-nums text-oe-blue"
      data-testid="job-elapsed-timer"
    >
      {text}
    </span>
  );
}

export function CorpusMatchBanner({
  boqId,
  projectId,
  disabled,
  selectedPositionIds = [],
  unconfirmedCount = 0,
  onSelectionConsumed,
  onMatchFinished,
}: CorpusMatchBannerProps) {
  const { t } = useTranslation();
    const queryClient = useQueryClient();
  const addToast = useToastStore((s) => s.addToast);
  const [confirming, setConfirming] = useState(false);
  const [confirmingAll, setConfirmingAll] = useState(false);
  // Opt-in: bulk-confirm may declare the ratified prices durable operator
  // evidence (corpus rows). Default on for admins - the role that owns the
  // corpus gets to untick; everyone else opts in per click.
  const isAdmin = useAuthStore((s) => s.userRole === 'admin');
  const [learnOnConfirm, setLearnOnConfirm] = useState(isAdmin);
  const [starting, setStarting] = useState(false);
  const [confirmStarting, setConfirmStarting] = useState(false);
  // The confirm job this page is polling - set by a fresh click OR recovered
  // on mount, so a reload mid-confirm re-attaches instead of showing stale
  // pending counts while the server is still writing rulings.
  const [confirmPollJobId, setConfirmPollJobId] = useState<string | null>(null);
  // Whether the in-flight confirm was scoped to selected rows - a re-attached
  // job does not know, so it never consumes the selection.
  const confirmScopedRef = useRef(false);
  const confirmBusy = confirmStarting || confirmPollJobId !== null;
  // The job this page is polling - set by a fresh start OR recovered from the
  // server on mount, so a reload mid-match re-attaches instead of looking dead.
  const [pollJobId, setPollJobId] = useState<string | null>(null);
  const [matchStartedAt, setMatchStartedAt] = useState<number | null>(null);
  const [confirmStartedAt, setConfirmStartedAt] = useState<number | null>(null);
  const [progress, setProgress] = useState<{ done: number | null; total: number | null }>({
    done: null,
    total: null,
  });
  const [doneResult, setDoneResult] = useState<BoqMatchRunResponse | null>(null);
  // Ordered base cascade: the checked databases are tried in the listed
  // order, and each stage only sees the positions the earlier stages left
  // unpriced. Nothing checked = the whole corpus, exactly as before.
  const [selectedBases, setSelectedBases] = useState<string[]>([]);
  // Default scope is gap-fill: only lines without a rate are matched.
  // Unchecked, every priceable line is re-scored - which also lets the run
  // retract an auto-written price that no longer holds up.
  const [unpricedOnly, setUnpricedOnly] = useState(true);
  // Company pin: price from one company's own tender offers only. Empty =
  // the whole market, exactly as before.
  const [bidder, setBidder] = useState('');

  // The list is counted from the index the matcher runs on, so every entry
  // is a company the run can actually find. Fetched when the dialog opens.
  const biddersQuery = useQuery({
    queryKey: ['cost-match-bidders'],
    queryFn: fetchBidders,
    enabled: confirming,
    staleTime: 5 * 60_000,
  });

  const corpusQuery = useQuery({
    queryKey: ['corpus-item-count'],
    queryFn: fetchCorpusItemCount,
    staleTime: 60_000,
  });

  // Which database the banner's count describes. ``/api/health`` is
  // unauthenticated on purpose (the desktop shell polls it), so the badge
  // works even before a token exists. Two valid clusters can coexist on
  // one machine - erp-data vs erp-data-fresh - and a launcher that picked
  // the stale one used to look identical from here; ``data_dir_name`` is
  // the tag that tells them apart.
  const healthQuery = useQuery({
    queryKey: ['api-health-identity'],
    queryFn: fetchHealthIdentity,
    staleTime: 60_000,
  });
  const dataDirName = healthQuery.data?.data_dir_name;

  // On mount: is a match already running for this BOQ? If so, resume polling.
  const activeJobQuery = useQuery({
    queryKey: ['boq-match-active-job', boqId],
    queryFn: () => getActiveBoqMatchJob(boqId),
    staleTime: 0,
    refetchOnWindowFocus: false,
  });
  useEffect(() => {
    // Only a fresh answer may re-attach (hunt 2026-11-23): on remount the cached "running" entry
    // arrived before the refetch, so a job that had already finished was polled again and its
    // result applied twice (duplicate toast + invalidations).
    if (!activeJobQuery.isFetchedAfterMount) return;
    const job = activeJobQuery.data;
    if (job && job.status === 'running' && pollJobId === null) {
      setPollJobId(job.job_id);
      setProgress({ done: job.lines_done ?? null, total: job.lines_total ?? null });
      setMatchStartedAt(Date.parse(job.started_at) || Date.now());
    }
  }, [activeJobQuery.data, activeJobQuery.isFetchedAfterMount, pollJobId]);

  // On mount: is a bulk confirm already running for this BOQ? If so, resume
  // polling it - the rulings are written either way, but only the poll makes
  // this page refresh when they land.
  const activeConfirmJobQuery = useQuery({
    queryKey: ['boq-confirm-active-job', boqId],
    queryFn: () => getActiveBoqConfirmJob(boqId),
    staleTime: 0,
    refetchOnWindowFocus: false,
  });
  useEffect(() => {
    const job = activeConfirmJobQuery.data;
    if (job && job.status === 'running' && confirmPollJobId === null) {
      setConfirmPollJobId(job.job_id);
      setConfirmStartedAt(Date.parse(job.started_at) || Date.now());
    }
  }, [activeConfirmJobQuery.data, confirmPollJobId]);

  // The review-queue button must not depend on a match finishing while this
  // page was open: a run raised earlier (or before a reload/restart) lives in
  // the database either way, and the queue is how its rulings are reached.
  // Runs raised from a BOQ carry {"boq_id": ...} in notes - match on that.
  const existingRunsQuery = useQuery({
    queryKey: ['cost-match-runs', projectId],
    queryFn: () => listRuns({ projectId: projectId as string, limit: 50 }),
    enabled: Boolean(projectId),
    staleTime: 30_000,
    refetchOnWindowFocus: false,
  });
  const boqRun = (existingRunsQuery.data ?? []).find((run) => {
    try {
      const notes = JSON.parse(run.notes ?? '');
      return notes?.boq_id === boqId;
    } catch {
      return false;
    }
  });
  const hasRunForThisBoq = Boolean(boqRun);
  /* Carry the bill context through navigation: /cost-match honors
   * ?project=&boq=&run= and opens this bill's queue on the run that
   * priced it. A bare link lands on a run picker that has to guess. */
  const reviewQueueUrl = (() => {
    const params = new URLSearchParams({ boq: boqId });
    if (projectId) params.set('project', projectId as string);
    if (boqRun) params.set('run', boqRun.id);
    return `/cost-match?${params.toString()}`;
  })();

  const finishWithResult = (res: BoqMatchRunResponse) => {
    setDoneResult(res);
    queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
    queryClient.invalidateQueries({ queryKey: ['boq-cost-breakdown', boqId] });
    queryClient.invalidateQueries({ queryKey: ['boq-resource-summary', boqId] });
    queryClient.invalidateQueries({ queryKey: ['cost-match'] });
    addToast({
      type: 'success',
      title: t('boq.corpus_match_done_title', { defaultValue: 'Bill priced from the corpus' }),
      message: t('boq.corpus_match_done', {
        defaultValue:
          '{{priced}} of {{lines}} positions priced ({{exact}} exact, {{high}} confident, {{review}} to review). {{unpriced}} lines have no corpus evidence and stay unpriced. The review queue holds every ruling.',
        priced: res.positions_priced,
        lines: res.lines,
        exact: res.counts.exact,
        high: res.counts.high_confidence,
        review: res.counts.needs_review,
        unpriced: res.positions_unpriced,
      }),
    });
    // Host page decides what "a run ended" means downstream - today that
    // is the 'Без цена' chip's slow alarm while unpriced lines remain.
    onMatchFinished?.();
  };

  const failWithError = (error: unknown) => {
    addToast({
      type: 'error',
      title: t('boq.corpus_match_failed', { defaultValue: 'Corpus match failed' }),
      message:
        error instanceof Error && error.message
          ? error.message
          : t('boq.corpus_match_failed_detail', {
              defaultValue: 'The match run could not finish. Try again - already priced lines keep their values.',
            }),
    });
  };

  // The single polling loop - both a fresh start and a reloaded-page
  // re-attach end up here.
  useEffect(() => {
    if (!pollJobId) return;
    let cancelled = false;
    // Abort, not just mute: the poll loop used to keep fetching every 3 s after unmount, and a
    // return to the page started a second loop (hunt 2026-11-23).
    const ctrl = new AbortController();
    pollBoqMatchJob(boqId, pollJobId, {
      signal: ctrl.signal,
      onProgress: (job) => {
        if (!cancelled) setProgress({ done: job.lines_done ?? null, total: job.lines_total ?? null });
      },
    })
      .then((res) => {
        if (cancelled) return;
        setPollJobId(null);
        finishWithResult(res);
      })
      .catch((err) => {
        if (cancelled) return;
        setPollJobId(null);
        failWithError(err);
      });
    return () => {
      cancelled = true;
      ctrl.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pollJobId, boqId]);

  const startMatch = async () => {
    setStarting(true);
    try {
      const job = await startBoqMatchJob(boqId, {
        ...(selectedBases.length ? { bases: selectedBases } : {}),
        ...(bidder ? { bidder } : {}),
        unpriced_only: unpricedOnly,
      });
      setDoneResult(null);
      setProgress({ done: job.lines_done ?? null, total: job.lines_total ?? null });
      setMatchStartedAt(Date.parse(job.started_at) || Date.now());
      setPollJobId(job.job_id);
    } catch (err) {
      failWithError(err);
    } finally {
      setStarting(false);
      setConfirming(false);
    }
  };

  const running = starting || pollJobId !== null;
  const corpusCount = corpusQuery.data;

  // Bulk confirm: every priced-but-unruled row stays in the "Needs review"
  // filter until a person confirms it here or in the review queue. The
  // ruling goes through the same decision flow either way - the only
  // difference is how many rows one click covers. Confirm-all on a large
  // bill is minutes of server writes, so it runs as a polled job: the click
  // outlives the request, and a reload mid-confirm re-attaches.
  const finishWithConfirm = (res: BoqConfirmResponse) => {
    queryClient.invalidateQueries({ queryKey: ['boq', boqId] });
    queryClient.invalidateQueries({ queryKey: ['boq-cost-breakdown', boqId] });
    queryClient.invalidateQueries({ queryKey: ['cost-match'] });
    addToast({
      type: 'success',
      title: t('boq.corpus_confirm_done', {
        defaultValue: '{{confirmed}} positions confirmed{{learned}}',
        confirmed: res.confirmed,
        learned:
          res.learned > 0
            ? t('boq.corpus_confirm_learned', {
                defaultValue: ' - {{n}} added to the corpus',
                n: res.learned,
              })
            : '',
      }),
      message:
        [
          res.skipped - (res.orphaned ?? 0) > 0
            ? t('boq.corpus_confirm_skipped', {
                defaultValue: '{{skipped}} rows had nothing pending to confirm',
                skipped: res.skipped - (res.orphaned ?? 0),
              })
            : '',
          (res.orphaned ?? 0) > 0
            ? t('boq.corpus_confirm_orphaned', {
                defaultValue:
                  '{{orphaned}} lines carried an auto price whose match run is gone (e.g. the project was archived) - the dead flag was cleared, the rate stays',
                orphaned: res.orphaned,
              })
            : '',
        ]
          .filter(Boolean)
          .join('. ') || undefined,
    });
    if (confirmScopedRef.current) {
      confirmScopedRef.current = false;
      onSelectionConsumed?.();
    }
    setConfirmingAll(false);
  };

  const failWithConfirm = (err: unknown) => {
    addToast({
      type: 'error',
      title: t('boq.corpus_confirm_failed', { defaultValue: 'Confirm failed' }),
      message: err instanceof Error ? err.message : undefined,
    });
    confirmScopedRef.current = false;
    setConfirmingAll(false);
  };

  // The single confirm polling loop - a fresh click and a reloaded-page
  // re-attach end up here.
  useEffect(() => {
    if (!confirmPollJobId) return;
    let cancelled = false;
    pollBoqConfirmJob(boqId, confirmPollJobId)
      .then((res) => {
        if (cancelled) return;
        setConfirmPollJobId(null);
        finishWithConfirm(res);
      })
      .catch((err) => {
        if (cancelled) return;
        setConfirmPollJobId(null);
        failWithConfirm(err);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [confirmPollJobId, boqId]);

  const runConfirm = async (positionIds?: string[]) => {
    confirmScopedRef.current = Boolean(positionIds);
    // The teach flag is an explicit per-click opt-in shown only in the
    // confirm-all dialog - a scoped "confirm selected" click never inherits
    // a stale checked state, and every confirm-all run re-arms it.
    const learn = positionIds === undefined && learnOnConfirm;
    setConfirmStarting(true);
    try {
      const job = await startBoqConfirmJob(boqId, positionIds, learn);
      setConfirmStartedAt(Date.parse(job.started_at) || Date.now());
      setConfirmPollJobId(job.job_id);
      // Same posture as startMatch: once the job is running the dialog closes
      // and the banner's spinner carries the wait.
      setConfirmingAll(false);
      setLearnOnConfirm(isAdmin);
    } catch (err) {
      failWithConfirm(err);
    } finally {
      setConfirmStarting(false);
    }
  };

  return (
    <div
      className="mb-2 flex items-center gap-3 rounded-lg border border-border-light bg-surface-elevated px-3 py-2"
      data-testid="corpus-match-banner"
    >
      <Coins size={16} className="text-oe-blue shrink-0" />
      <span className="text-sm text-content-secondary flex-1 min-w-0 truncate">
        {t('boq.corpus_match_hint', {
          defaultValue: 'Price this bill against the local cost corpus.',
        })}
        {corpusCount != null && (
          <span className="text-content-tertiary">
            {' '}
            {t('boq.corpus_match_corpus', {
              defaultValue: '(corpus: {{count}} prices)',
              count: corpusCount.toLocaleString(),
            })}
          </span>
        )}
        {dataDirName && (
          <span
            className="text-content-tertiary"
            title={t('boq.corpus_match_db_title', {
              defaultValue: 'Which database this backend is serving',
            })}
            data-testid="corpus-db-tag"
          >
            {' '}
            · db {dataDirName}
          </span>
        )}
      </span>
      {running && (
        <span className="text-xs text-content-tertiary inline-flex items-center gap-1.5">
          <Loader2 size={12} className="animate-spin" />
          {progress.done != null && progress.total != null
            ? t('boq.corpus_match_running_progress', {
                defaultValue: 'Matching - {{done}} of {{total}} lines',
                done: progress.done,
                total: progress.total,
              })
            : t('boq.corpus_match_running', { defaultValue: 'Matching - can take a few minutes' })}
          {matchStartedAt != null && <ElapsedTimer since={matchStartedAt} />}
        </span>
      )}
      {confirmPollJobId !== null && (
        <span className="text-xs text-content-tertiary inline-flex items-center gap-1.5">
          <Loader2 size={12} className="animate-spin" />
          {t('boq.corpus_confirm_running', {
            defaultValue: 'Confirming suggestions - can take a few minutes on a large bill',
          })}
          {confirmStartedAt != null && <ElapsedTimer since={confirmStartedAt} />}
        </span>
      )}
      {selectedPositionIds.length > 0 && (
        <Button
          size="sm"
          variant="secondary"
          disabled={disabled || confirmBusy}
          onClick={() => runConfirm(selectedPositionIds)}
          data-testid="corpus-confirm-selected"
        >
          <CheckCheck size={13} />
          {t('boq.corpus_confirm_selected', {
            defaultValue: 'Confirm selected ({{n}})',
            n: selectedPositionIds.length,
          })}
        </Button>
      )}
      {unconfirmedCount > 0 && (
        <Button
          size="sm"
          variant="secondary"
          disabled={disabled || confirmBusy}
          onClick={() => setConfirmingAll(true)}
          data-testid="corpus-confirm-all"
        >
          {t('boq.corpus_confirm_all', {
            defaultValue: 'Confirm all ({{n}})',
            n: unconfirmedCount,
          })}
        </Button>
      )}
      <Button
        size="sm"
        variant="primary"
        disabled={disabled || running}
        onClick={() => setConfirming(true)}
        data-testid="corpus-match-button"
      >
        {t('boq.corpus_match_button', { defaultValue: 'Match against corpus' })}
      </Button>
      {(doneResult || hasRunForThisBoq) && (
        <Button
          size="sm"
          variant="ghost"
          to={reviewQueueUrl}
          data-testid="corpus-match-review"
        >
          {t('boq.corpus_match_review', { defaultValue: 'Open review queue' })}
        </Button>
      )}
      <ConfirmDialog
        open={confirming}
        variant="warning"
        title={t('boq.corpus_match_title', { defaultValue: 'Price this bill from the corpus?' })}
        message={t('boq.corpus_match_confirm', {
          defaultValue:
            'Every priceable position is matched against the local cost corpus. Suggestions are written onto the positions immediately with their evidence tier, lines without evidence stay unpriced, and every line lands in the review queue for a person. This can take a few minutes on a large bill.',
        })}
        confirmLabel={t('boq.corpus_match_go', { defaultValue: 'Match & price' })}
        onConfirm={startMatch}
        onCancel={() => setConfirming(false)}
        loading={starting}
      >
        <div className="mt-3 text-left">
          <label className="flex items-start gap-2 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={unpricedOnly}
              onChange={(e) => setUnpricedOnly(e.target.checked)}
              className="mt-0.5 h-3.5 w-3.5 accent-oe-blue"
              data-testid="corpus-match-unpriced-only"
            />
            <span className="text-xs text-content-secondary">
              {t('boq.corpus_match_unpriced_only', {
                defaultValue: 'Only lines without a price',
              })}
              <span className="block text-2xs text-content-tertiary mt-0.5">
                {t('boq.corpus_match_unpriced_hint', {
                  defaultValue:
                    'Checked: fills gaps and leaves priced lines untouched. Unchecked: re-scores every line - a stale auto-written price can be retracted.',
                })}
              </span>
            </span>
          </label>
          <p className="text-xs text-content-tertiary mb-1.5 mt-3">
            {t('boq.corpus_match_bases_hint', {
              defaultValue:
                'Limit the bases - checked ones run in this order, each on the lines the previous left unpriced:',
            })}
          </p>
          <div className="flex flex-wrap gap-1.5">
            {COST_BASE_CHOICES.map((base) => {
              const active = selectedBases.includes(base.key);
              return (
                <button
                  key={base.key}
                  type="button"
                  onClick={() =>
                    setSelectedBases((prev) =>
                      active ? prev.filter((b) => b !== base.key) : [...prev, base.key],
                    )
                  }
                  className={[
                    'rounded-full border px-2.5 py-1 text-xs font-medium transition-colors',
                    active
                      ? 'border-oe-blue bg-oe-blue/15 text-oe-blue'
                      : 'border-border bg-surface-primary text-content-secondary hover:border-oe-blue/50',
                  ].join(' ')}
                  data-testid={`corpus-base-${base.key}`}
                >
                  {t(base.i18nKey, { defaultValue: base.label })}
                </button>
              );
            })}
          </div>
          <label
            htmlFor="corpus-match-bidder"
            className="block text-xs text-content-tertiary mb-1.5 mt-3"
          >
            {t('boq.corpus_match_bidder_label', {
              defaultValue: 'Price only from one company’s own tender offers:',
            })}
          </label>
          <SearchableSelect
            id="corpus-match-bidder"
            value={bidder}
            onChange={setBidder}
            options={(biddersQuery.data ?? []).map((b) => ({
              value: b.key,
              label: b.name,
              hint: b.rows.toLocaleString(),
            }))}
            allowEmpty
            emptyLabel={t('boq.corpus_match_bidder_all', {
              defaultValue: 'All companies (whole market)',
            })}
            placeholder={t('boq.corpus_match_bidder_all', {
              defaultValue: 'All companies (whole market)',
            })}
            loading={biddersQuery.isLoading}
            popoverClassName="bottom-full mb-1"
            data-testid="corpus-match-bidder"
          />
          <span className="block text-2xs text-content-tertiary mt-1">
            {bidder
              ? t('boq.corpus_match_bidder_hint_pinned', {
                  defaultValue:
                    'Only this company’s offers price a line. A line it never priced stays unpriced - there is no fallback to the market. The number is how many of its prices are on record.',
                })
              : t('boq.corpus_match_bidder_hint', {
                  defaultValue:
                    'The number beside each company is how many of its own prices are on record.',
                })}
          </span>
        </div>
      </ConfirmDialog>
      <ConfirmDialog
        open={confirmingAll}
        variant="warning"
        title={t('boq.corpus_confirm_all_title', { defaultValue: 'Confirm all suggestions?' })}
        message={t('boq.corpus_confirm_all_msg', {
          defaultValue:
            'Every position still holding an unruled corpus price gets a confirmed ruling by you. Rows already confirmed, overridden or rejected are not touched.',
          n: unconfirmedCount,
        })}
        confirmLabel={t('boq.corpus_confirm_all_go', { defaultValue: 'Confirm all' })}
        onConfirm={() => runConfirm()}
        onCancel={() => setConfirmingAll(false)}
        loading={confirmBusy}
      >
        <div className="mt-3 text-left">
          <label className="flex items-start gap-2 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={learnOnConfirm}
              onChange={(e) => setLearnOnConfirm(e.target.checked)}
              className="mt-0.5 h-3.5 w-3.5 accent-oe-blue"
              data-testid="corpus-confirm-learn"
            />
            <span className="text-xs text-content-secondary">
              {t('boq.corpus_confirm_learn', {
                defaultValue: 'Learn the confirmed prices into the corpus',
              })}
              <span className="block text-2xs text-content-tertiary mt-0.5">
                {t('boq.corpus_confirm_learn_hint', {
                  defaultValue:
                    'Checked: each confirmed rate is written to the corpus as durable company evidence and prices future bills even after this bill is deleted. Unchecked: the rulings stay on this bill only.',
                })}
              </span>
            </span>
          </label>
        </div>
      </ConfirmDialog>
    </div>
  );
}
