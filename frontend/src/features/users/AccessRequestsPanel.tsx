/**
 * Access requests - people who signed on through the identity provider (Google
 * and the like) for the first time. Their account exists but is dormant until
 * an administrator approves it here and picks the role, or refuses it.
 */

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Check, X, Clock, Inbox } from 'lucide-react';
import { Card, Badge, Button } from '@/shared/ui';
import { useToastStore } from '@/stores/useToastStore';
import {
  approveAccessRequest,
  fetchAccessRequests,
  rejectAccessRequest,
  type AccessRequest,
  type UserRole,
} from './api';

const ROLES: UserRole[] = ['viewer', 'editor', 'manager', 'admin'];

export const ACCESS_REQUESTS_KEY = ['users', 'access-requests'] as const;

function when(iso: string, locale: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString(locale, { dateStyle: 'medium', timeStyle: 'short' });
}

export function AccessRequestsPanel() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const addToast = useToastStore((s) => s.addToast);
  const [state, setState] = useState<'pending' | 'rejected'>('pending');
  const [roles, setRoles] = useState<Record<string, UserRole>>({});

  const { data: requests = [], isLoading } = useQuery({
    queryKey: [...ACCESS_REQUESTS_KEY, state],
    queryFn: () => fetchAccessRequests(state),
  });

  const done = (title: string) => {
    queryClient.invalidateQueries({ queryKey: ['users'] });
    addToast({ type: 'success', title });
  };
  const failed = (e: Error) =>
    addToast({ type: 'error', title: t('common.error', { defaultValue: 'Error' }), message: e.message });

  const approveMut = useMutation({
    mutationFn: (r: AccessRequest) => approveAccessRequest(r.id, roles[r.id] as UserRole),
    onSuccess: () => done(t('users.requests.approved', { defaultValue: 'Access approved' })),
    onError: failed,
  });
  const rejectMut = useMutation({
    mutationFn: (r: AccessRequest) => rejectAccessRequest(r.id),
    onSuccess: () => done(t('users.requests.rejected', { defaultValue: 'Request rejected' })),
    onError: failed,
  });
  const busy = approveMut.isPending || rejectMut.isPending;

  return (
    <div className="space-y-3" data-testid="access-requests">
      <div className="flex items-center justify-between gap-3">
        <p className="text-xs text-content-secondary max-w-2xl">
          {t('users.requests.intro', {
            defaultValue:
              'People who signed in with Google (or another sign-in provider) for the first time. They cannot open anything until you approve them and choose a role.',
          })}
        </p>
        <div className="flex items-center gap-1 bg-surface-secondary rounded-lg p-0.5 shrink-0">
          {(['pending', 'rejected'] as const).map((s) => (
            <button
              key={s}
              onClick={() => setState(s)}
              className={
                'px-3 py-1.5 text-xs font-medium rounded-md transition-colors ' +
                (state === s ? 'bg-surface-primary shadow-sm' : 'hover:bg-surface-primary/50')
              }
            >
              {s === 'pending'
                ? t('users.requests.waiting', { defaultValue: 'Waiting' })
                : t('users.requests.refused', { defaultValue: 'Rejected' })}
            </button>
          ))}
        </div>
      </div>

      <Card className="overflow-hidden">
        {isLoading ? (
          <div className="px-4 py-8 text-center text-sm text-content-tertiary">
            {t('common.loading', { defaultValue: 'Loading...' })}
          </div>
        ) : requests.length === 0 ? (
          <div className="px-4 py-10 text-center text-sm text-content-tertiary">
            <Inbox size={22} className="mx-auto mb-2 opacity-60" />
            {state === 'pending'
              ? t('users.requests.none', { defaultValue: 'No requests are waiting.' })
              : t('users.requests.none_rejected', { defaultValue: 'No rejected requests.' })}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-border bg-surface-secondary/50 text-xs font-semibold text-content-secondary uppercase tracking-wider">
                  <th className="text-left px-4 py-2.5">{t('users.requests.person', { defaultValue: 'Person' })}</th>
                  <th className="text-left px-4 py-2.5">{t('users.requests.via', { defaultValue: 'Signed in with' })}</th>
                  <th className="text-left px-4 py-2.5">{t('users.requests.asked', { defaultValue: 'Asked' })}</th>
                  <th className="text-left px-4 py-2.5">{t('users.requests.role', { defaultValue: 'Role to give' })}</th>
                  <th className="px-4 py-2.5" />
                </tr>
              </thead>
              <tbody>
                {requests.map((r) => (
                  <tr key={r.id} className="border-b border-border-light last:border-0" data-testid="access-request-row">
                    <td className="px-4 py-3">
                      <div className="font-medium text-content-primary">{r.full_name || r.email}</div>
                      <div className="text-xs text-content-tertiary">{r.email}</div>
                    </td>
                    <td className="px-4 py-3">
                      <Badge variant="neutral">{r.provider || 'SSO'}</Badge>
                    </td>
                    <td className="px-4 py-3 text-xs text-content-secondary whitespace-nowrap">
                      <Clock size={12} className="inline mr-1 -mt-0.5" />
                      {when(r.requested_at, i18n.language)}
                    </td>
                    <td className="px-4 py-3">
                      <select
                        aria-label={t('users.requests.role', { defaultValue: 'Role to give' })}
                        className="h-8 rounded-md border border-border bg-surface-primary px-2 text-xs"
                        value={roles[r.id] ?? ''}
                        onChange={(e) => setRoles((m) => ({ ...m, [r.id]: e.target.value as UserRole }))}
                      >
                        {/* No role is pre-chosen: a silent "viewer" let a person in who then could not
                            run anything ("Missing permission"). The administrator picks, then approves. */}
                        <option value="" disabled>
                          {t('users.requests.pick_role', { defaultValue: 'Choose a role...' })}
                        </option>
                        {ROLES.map((role) => (
                          <option key={role} value={role}>
                            {t(`users.roles.${role}`, { defaultValue: role })}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex items-center justify-end gap-2">
                        <Button
                          variant="primary"
                          size="sm"
                          icon={<Check size={14} />}
                          disabled={busy || !roles[r.id]}
                          onClick={() => approveMut.mutate(r)}
                        >
                          {t('users.requests.approve', { defaultValue: 'Approve' })}
                        </Button>
                        {state === 'pending' && (
                          <Button
                            variant="secondary"
                            size="sm"
                            icon={<X size={14} />}
                            disabled={busy}
                            onClick={() => rejectMut.mutate(r)}
                          >
                            {t('users.requests.reject', { defaultValue: 'Reject' })}
                          </Button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}
