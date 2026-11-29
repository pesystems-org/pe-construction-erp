/**
 * Problems - every error the app captured, from every account, for the platform
 * administrator only. People using the app are not shown an error journal or a
 * "report a bug" menu: what goes wrong on their screen is recorded silently and
 * lands here (operator ruling 2026-11-29).
 */

import { Fragment, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { ChevronDown, ChevronRight, Trash2, CheckCheck, Inbox, RefreshCw } from 'lucide-react';
import clsx from 'clsx';
import { Card, Badge, Button } from '@/shared/ui';
import { apiGet, apiPost, apiDelete } from '@/shared/lib/api';

export interface Problem {
  id: string;
  created_at: string;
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

interface ProblemPage {
  items: Problem[];
  total: number;
  unread_count: number;
}

export const PROBLEMS_KEY = ['admin-problems'] as const;
const PAGE = 50;

export function fetchProblems(offset: number, unreadOnly: boolean): Promise<ProblemPage> {
  return apiGet<ProblemPage>(`/v1/client-errors/?limit=${PAGE}&offset=${offset}${unreadOnly ? '&unread_only=true' : ''}`);
}

export function ProblemsPanel() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const [offset, setOffset] = useState(0);
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);

  const { data, isLoading, isError, isFetching, refetch } = useQuery({
    queryKey: [...PROBLEMS_KEY, offset, unreadOnly],
    queryFn: () => fetchProblems(offset, unreadOnly),
    retry: false,
  });
  const again = () => queryClient.invalidateQueries({ queryKey: PROBLEMS_KEY });
  const readOne = useMutation({ mutationFn: (id: string) => apiPost<void>(`/v1/client-errors/${id}/read/`), onSuccess: again });
  const readAll = useMutation({ mutationFn: () => apiPost<void>('/v1/client-errors/read-all/'), onSuccess: again });
  const removeOne = useMutation({ mutationFn: (id: string) => apiDelete(`/v1/client-errors/${id}`), onSuccess: again });
  const removeAll = useMutation({ mutationFn: () => apiDelete('/v1/client-errors/clear-all/'), onSuccess: again });

  const items = data?.items ?? [];
  const total = data?.total ?? 0;

  if (isError) {
    return (
      <Card className="p-6 text-sm text-content-secondary" data-testid="problems-denied">
        {t('settings.problems.denied', {
          defaultValue: 'Only the platform administrator can see the problems captured across all accounts.',
        })}
      </Card>
    );
  }

  return (
    <div className="space-y-3" data-testid="problems-panel">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-content-secondary max-w-2xl">
          {t('settings.problems.intro', {
            defaultValue:
              'Every error the app captured on any screen of any account. People using the app do not see this list or a report form - it is recorded silently and shown here.',
          })}
        </p>
        <div className="flex items-center gap-2">
          <label className="flex items-center gap-1.5 text-xs text-content-secondary">
            <input
              type="checkbox"
              checked={unreadOnly}
              onChange={(e) => { setUnreadOnly(e.target.checked); setOffset(0); }}
            />
            {t('settings.problems.unread_only', { defaultValue: 'New only' })}
          </label>
          <Button variant="secondary" size="sm" icon={<RefreshCw size={14} />} loading={isFetching} onClick={() => refetch()}>
            {t('common.refresh', { defaultValue: 'Refresh' })}
          </Button>
          <Button variant="secondary" size="sm" icon={<CheckCheck size={14} />} disabled={!data?.unread_count} onClick={() => readAll.mutate()}>
            {t('settings.problems.read_all', { defaultValue: 'Mark all seen' })}
          </Button>
          <Button variant="secondary" size="sm" icon={<Trash2 size={14} />} disabled={total === 0} onClick={() => removeAll.mutate()}>
            {t('settings.problems.clear_all', { defaultValue: 'Delete all' })}
          </Button>
        </div>
      </div>

      <div className="text-xs text-content-tertiary">
        {t('settings.problems.counts', {
          defaultValue: '{{total}} recorded, {{unread}} new',
          total,
          unread: data?.unread_count ?? 0,
        })}
      </div>

      <Card className="overflow-hidden">
        {isLoading ? (
          <div className="px-4 py-8 text-center text-sm text-content-tertiary">{t('common.loading', { defaultValue: 'Loading...' })}</div>
        ) : items.length === 0 ? (
          <div className="px-4 py-10 text-center text-sm text-content-tertiary">
            <Inbox size={22} className="mx-auto mb-2 opacity-60" />
            {t('settings.problems.none', { defaultValue: 'No problems recorded.' })}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-border bg-surface-secondary/50 text-xs font-semibold text-content-secondary uppercase tracking-wider">
                  <th className="w-8" />
                  <th className="text-left px-3 py-2.5">{t('settings.problems.when', { defaultValue: 'When' })}</th>
                  <th className="text-left px-3 py-2.5">{t('settings.problems.kind', { defaultValue: 'Kind' })}</th>
                  <th className="text-left px-3 py-2.5">{t('settings.problems.what', { defaultValue: 'What happened' })}</th>
                  <th className="text-left px-3 py-2.5">{t('settings.problems.where', { defaultValue: 'Page' })}</th>
                  <th className="text-left px-3 py-2.5">{t('settings.problems.session', { defaultValue: 'Session' })}</th>
                  <th className="w-10" />
                </tr>
              </thead>
              <tbody>
                {items.map((p) => {
                  const open = openId === p.id;
                  return (
                    <Fragment key={p.id}>
                      <tr
                        data-testid="problem-row"
                        className={clsx('border-b border-border-light cursor-pointer hover:bg-surface-secondary/40', !p.is_read && 'font-medium')}
                        onClick={() => {
                          setOpenId(open ? null : p.id);
                          if (!p.is_read) readOne.mutate(p.id);
                        }}
                      >
                        <td className="pl-3 text-content-tertiary">{open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}</td>
                        <td className="px-3 py-2.5 text-xs whitespace-nowrap text-content-secondary">
                          {new Date(p.created_at).toLocaleString(i18n.language, { dateStyle: 'short', timeStyle: 'medium' })}
                        </td>
                        <td className="px-3 py-2.5">
                          <Badge variant={p.level === 'error' ? 'error' : 'neutral'}>{p.category}</Badge>
                        </td>
                        <td className="px-3 py-2.5 max-w-md truncate" title={p.message}>{p.message}</td>
                        <td className="px-3 py-2.5 text-xs text-content-secondary max-w-[14rem] truncate" title={p.path}>{p.path}</td>
                        <td className="px-3 py-2.5 text-xs font-mono text-content-tertiary">{p.session_id.slice(0, 8)}</td>
                        <td className="pr-3">
                          <button
                            type="button"
                            aria-label={t('common.delete', { defaultValue: 'Delete' })}
                            className="p-1 text-content-tertiary hover:text-semantic-error"
                            onClick={(e) => { e.stopPropagation(); removeOne.mutate(p.id); }}
                          >
                            <Trash2 size={14} />
                          </button>
                        </td>
                      </tr>
                      {open && (
                        <tr className="border-b border-border-light bg-surface-secondary/30">
                          <td />
                          <td colSpan={6} className="px-3 py-3 text-xs text-content-secondary space-y-2">
                            <div className="whitespace-pre-wrap break-words text-content-primary">{p.message}</div>
                            {p.descriptors.length > 0 && <div>{p.descriptors.join(' · ')}</div>}
                            <div>
                              {p.app_version} · {p.locale} · {p.user_agent}
                            </div>
                            {Object.keys(p.context).length > 0 && (
                              <pre className="overflow-x-auto rounded bg-surface-primary p-2">{JSON.stringify(p.context, null, 1)}</pre>
                            )}
                            {p.stack_lines.length > 0 && (
                              <pre className="overflow-x-auto rounded bg-surface-primary p-2">{p.stack_lines.join('\n')}</pre>
                            )}
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {total > PAGE && (
        <div className="flex items-center justify-end gap-2">
          <Button variant="secondary" size="sm" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
            {t('common.previous', { defaultValue: 'Previous' })}
          </Button>
          <span className="text-xs text-content-tertiary">
            {offset + 1}-{Math.min(offset + PAGE, total)} / {total}
          </span>
          <Button variant="secondary" size="sm" disabled={offset + PAGE >= total} onClick={() => setOffset(offset + PAGE)}>
            {t('common.next', { defaultValue: 'Next' })}
          </Button>
        </div>
      )}
    </div>
  );
}
