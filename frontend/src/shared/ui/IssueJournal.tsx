// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * IssueJournal — «дневник» inbox next to the notification bell.
 *
 * Lists every red message / error the frontend captured (error toasts,
 * JS errors, API failures, react boundary errors) as persisted by
 * POST /api/v1/client-errors/. Each row carries: issue id, session,
 * exact message, page, descriptors, stack and full metadata — so a bug
 * can be reported (or investigated by the agent) without screenshots.
 *
 * Polls the unread badge every 30s; the list query fires on open.
 */

import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  ScrollText,
  XCircle,
  AlertTriangle,
  Loader2,
  Trash2,
  ChevronDown,
  ChevronRight,
} from 'lucide-react';
import clsx from 'clsx';
import { apiGet, apiPost, apiDelete } from '@/shared/lib/api';
import { clearErrorLog } from '@/shared/lib/errorLogger';
import { useAuthStore } from '@/stores/useAuthStore';

// ── Types ────────────────────────────────────────────────────────────────────

interface ClientIssue {
  id: string;
  created_at: string;
  client_timestamp: string;
  error_id: string;
  session_id: string;
  level: string;
  category: string;
  message: string;
  stack_lines: string[];
  path: string;
  user_agent: string;
  locale: string;
  app_version: string;
  context: Record<string, string>;
  descriptors: string[];
  fingerprint: string;
  is_read: boolean;
}

interface IssuePage {
  items: ClientIssue[];
  total: number;
  unread_count: number;
}

const CATEGORY_BADGE: Record<string, string> = {
  ui_toast: 'bg-rose-100 text-rose-700 dark:bg-rose-900/40 dark:text-rose-300',
  api_error: 'bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300',
  js_error: 'bg-red-100 text-red-700 dark:bg-red-900/40 dark:text-red-300',
  react_error: 'bg-red-100 text-red-700 dark:bg-red-900/40 dark:text-red-300',
  network: 'bg-sky-100 text-sky-700 dark:bg-sky-900/40 dark:text-sky-300',
  validation: 'bg-purple-100 text-purple-700 dark:bg-purple-900/40 dark:text-purple-300',
  user_report: 'bg-slate-100 text-slate-600 dark:bg-slate-700/40 dark:text-slate-300',
};

function formatTimeAgo(dateStr: string): string {
  const diff = Date.now() - new Date(dateStr).getTime();
  const seconds = Math.floor(diff / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h`;
  return `${Math.floor(hours / 24)}d`;
}

// ── Component ────────────────────────────────────────────────────────────────

export function IssueJournal() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const [open, setOpen] = useState(false);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const ref = useRef<HTMLDivElement>(null);

  const { data: unreadData } = useQuery({
    queryKey: ['issue-journal-unread'],
    queryFn: () => apiGet<{ count: number }>('/v1/client-errors/unread-count/'),
    enabled: isAuthenticated,
    refetchInterval: 30_000,
    refetchOnWindowFocus: true,
    staleTime: 15_000,
    retry: false,
  });
  const unreadCount = unreadData?.count ?? 0;

  const {
    data: page,
    isLoading,
    isError,
    refetch,
  } = useQuery({
    queryKey: ['issue-journal-list'],
    queryFn: () => apiGet<IssuePage>('/v1/client-errors/?limit=30'),
    enabled: open,
    staleTime: 10_000,
    retry: false,
  });

  const markReadMutation = useMutation({
    mutationFn: (id: string) => apiPost<void>(`/v1/client-errors/${id}/read/`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['issue-journal-unread'] });
      queryClient.invalidateQueries({ queryKey: ['issue-journal-list'] });
    },
  });

  const markAllReadMutation = useMutation({
    mutationFn: () => apiPost<void>('/v1/client-errors/read-all/'),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['issue-journal-unread'] });
      queryClient.invalidateQueries({ queryKey: ['issue-journal-list'] });
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => apiDelete(`/v1/client-errors/${id}`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['issue-journal-unread'] });
      queryClient.invalidateQueries({ queryKey: ['issue-journal-list'] });
    },
  });

  const clearAllMutation = useMutation({
    mutationFn: () => apiDelete('/v1/client-errors/clear-all/'),
    onSuccess: () => {
      clearErrorLog();
      queryClient.invalidateQueries({ queryKey: ['issue-journal-unread'] });
      queryClient.invalidateQueries({ queryKey: ['issue-journal-list'] });
    },
  });

  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) {
        setOpen(false);
        setExpandedId(null);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, []);

  useEffect(() => {
    if (!open) return;
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('keydown', handler);
    return () => document.removeEventListener('keydown', handler);
  }, [open]);

  const handleRowClick = useCallback(
    (issue: ClientIssue) => {
      setExpandedId((prev) => (prev === issue.id ? null : issue.id));
      if (!issue.is_read) markReadMutation.mutate(issue.id);
    },
    [markReadMutation],
  );

  const items = useMemo(() => page?.items ?? [], [page]);

  return (
    <div className="relative" ref={ref}>
      <button
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="menu"
        className={clsx(
          'flex h-9 w-9 items-center justify-center rounded-lg',
          'text-content-secondary transition-all duration-fast ease-oe',
          'hover:bg-surface-secondary hover:text-content-primary',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-oe-blue/40',
          open && 'bg-surface-secondary text-content-primary',
        )}
        title={t('journal.title', { defaultValue: 'Дневник — грешки' })}
        aria-label={t('journal.title', { defaultValue: 'Дневник — грешки' })}
      >
        <ScrollText size={16} strokeWidth={1.75} />
        {unreadCount > 0 && (
          <span
            className={clsx(
              'absolute -top-0.5 -right-0.5 flex h-4 min-w-[16px] items-center justify-center',
              'rounded-full bg-semantic-error px-1 text-[10px] font-bold text-white',
            )}
          >
            {unreadCount > 99 ? '99+' : unreadCount}
          </span>
        )}
      </button>

      {open && (
        <div
          role="menu"
          className={clsx(
            'absolute right-0 top-full mt-1.5 z-50',
            'w-[min(440px,calc(100vw-1rem))]',
            'rounded-xl border border-border-light bg-surface-elevated shadow-xl',
            'animate-scale-in overflow-hidden',
          )}
        >
          {/* Header */}
          <div className="flex items-center justify-between px-4 py-2.5 border-b border-border-light">
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold text-content-primary">
                {t('journal.title', { defaultValue: 'Дневник' })}
              </span>
              {page && page.total > 0 && (
                <span className="text-2xs text-content-quaternary tabular-nums">
                  {page.total}
                </span>
              )}
            </div>
            <div className="flex items-center gap-3">
              {unreadCount > 0 && !isLoading && (
                <button
                  onClick={() => markAllReadMutation.mutate()}
                  disabled={markAllReadMutation.isPending}
                  className="text-2xs font-medium text-oe-blue hover:underline disabled:opacity-50 inline-flex items-center gap-1"
                >
                  {markAllReadMutation.isPending && <Loader2 size={10} className="animate-spin" />}
                  {t('journal.mark_all_read', { defaultValue: 'Прочети всички' })}
                </button>
              )}
              {items.length > 0 && !isLoading && (
                <button
                  onClick={() => clearAllMutation.mutate()}
                  disabled={clearAllMutation.isPending}
                  className="text-2xs font-medium text-rose-500 hover:underline disabled:opacity-50 inline-flex items-center gap-1"
                >
                  <Trash2 size={10} />
                  {t('journal.clear_all', { defaultValue: 'Изчисти всички' })}
                </button>
              )}
            </div>
          </div>

          {/* Body */}
          {isLoading ? (
            <div className="px-4 py-6 space-y-3" aria-busy="true">
              {[0, 1, 2].map((i) => (
                <div key={i} className="flex items-start gap-2.5">
                  <div className="h-6 w-6 rounded-md bg-surface-secondary animate-pulse shrink-0" />
                  <div className="flex-1 space-y-1.5">
                    <div className="h-2.5 w-3/4 rounded bg-surface-secondary animate-pulse" />
                    <div className="h-2 w-full rounded bg-surface-secondary animate-pulse" />
                  </div>
                </div>
              ))}
            </div>
          ) : isError ? (
            <div className="px-4 py-6 text-center">
              <XCircle size={20} className="mx-auto mb-2 text-semantic-error" />
              <p className="text-xs text-content-secondary mb-2">
                {t('journal.load_error', { defaultValue: "Couldn't load the journal" })}
              </p>
              <button
                onClick={() => refetch()}
                className="text-2xs font-medium text-oe-blue hover:underline"
              >
                {t('common.retry', { defaultValue: 'Try again' })}
              </button>
            </div>
          ) : items.length === 0 ? (
            <div className="px-4 py-8 text-center">
              <ScrollText size={24} className="mx-auto mb-2 text-content-quaternary" />
              <p className="text-xs text-content-secondary font-medium">
                {t('journal.empty', { defaultValue: 'No captured issues' })}
              </p>
              <p className="text-2xs text-content-tertiary mt-0.5">
                {t('journal.empty_hint', {
                  defaultValue: 'Every red error message the app shows lands here automatically.',
                })}
              </p>
            </div>
          ) : (
            <div className="max-h-[460px] overflow-y-auto">
              {items.map((issue) => {
                const expanded = expandedId === issue.id;
                const badgeCls =
                  CATEGORY_BADGE[issue.category] ?? CATEGORY_BADGE.js_error;
                return (
                  <div key={issue.id} className="border-b border-border-light/50 last:border-0">
                    <button
                      onClick={() => handleRowClick(issue)}
                      className={clsx(
                        'w-full text-left px-4 py-2.5 transition-colors',
                        'hover:bg-surface-secondary/60',
                        !issue.is_read && 'bg-oe-blue/5',
                      )}
                    >
                      <div className="flex items-start gap-2">
                        <span className="mt-0.5 shrink-0">
                          {issue.level === 'warning' ? (
                            <AlertTriangle size={13} className="text-amber-500" />
                          ) : (
                            <XCircle size={13} className="text-semantic-error" />
                          )}
                        </span>
                        <div className="flex-1 min-w-0">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span
                              className={clsx(
                                'text-[10px] font-semibold px-1.5 py-0.5 rounded',
                                badgeCls,
                              )}
                            >
                              {issue.category}
                            </span>
                            <span className="text-[10px] font-mono text-content-quaternary">
                              {issue.error_id}
                            </span>
                            <span className="text-[10px] text-content-quaternary ml-auto tabular-nums">
                              {formatTimeAgo(issue.created_at)}
                            </span>
                          </div>
                          <p className="mt-1 text-xs text-content-primary leading-snug line-clamp-2 break-words">
                            {issue.message}
                          </p>
                          {issue.path && (
                            <p className="mt-0.5 text-[10px] font-mono text-content-quaternary truncate">
                              {issue.path}
                            </p>
                          )}
                        </div>
                        <span className="shrink-0 mt-1 text-content-quaternary">
                          {expanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                        </span>
                      </div>
                    </button>

                    {expanded && (
                      <div className="px-4 pb-3 pt-1 bg-surface-secondary/40">
                        {/* Descriptors */}
                        {issue.descriptors.length > 0 && (
                          <div className="flex flex-wrap gap-1 mb-2">
                            {issue.descriptors.map((d, i) => (
                              <span
                                key={i}
                                className="text-[9px] font-mono px-1.5 py-0.5 rounded bg-surface-elevated border border-border-light text-content-tertiary"
                              >
                                {d}
                              </span>
                            ))}
                          </div>
                        )}
                        {/* Metadata grid */}
                        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-[10px] font-mono">
                          <dt className="text-content-quaternary">issue</dt>
                          <dd className="text-content-secondary truncate">{issue.id}</dd>
                          <dt className="text-content-quaternary">session</dt>
                          <dd className="text-content-secondary">{issue.session_id || '—'}</dd>
                          <dt className="text-content-quaternary">when</dt>
                          <dd className="text-content-secondary">
                            {new Date(issue.created_at).toLocaleString()}
                          </dd>
                          {issue.app_version && (
                            <>
                              <dt className="text-content-quaternary">build</dt>
                              <dd className="text-content-secondary">{issue.app_version}</dd>
                            </>
                          )}
                          {Object.entries(issue.context).map(([k, v]) => (
                            <span key={k} className="contents">
                              <dt className="text-content-quaternary">{k}</dt>
                              <dd className="text-content-secondary break-all">{v}</dd>
                            </span>
                          ))}
                        </dl>
                        {/* Stack */}
                        {issue.stack_lines.length > 0 && (
                          <pre className="mt-2 max-h-32 overflow-auto rounded bg-surface-elevated border border-border-light p-2 text-[9px] font-mono text-content-tertiary leading-relaxed">
                            {issue.stack_lines.slice(0, 24).join('\n')}
                          </pre>
                        )}
                        <div className="mt-2 flex justify-end">
                          <button
                            onClick={(e) => {
                              e.stopPropagation();
                              deleteMutation.mutate(issue.id);
                            }}
                            className="text-[10px] text-content-quaternary hover:text-semantic-error inline-flex items-center gap-1"
                          >
                            <Trash2 size={10} />
                            {t('journal.delete', { defaultValue: 'Delete' })}
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
