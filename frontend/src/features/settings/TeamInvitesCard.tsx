// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Invite people into this account (team accounts, 2026-11-27).
 *
 * Account admins enter an email and a role; the server answers with a one-time
 * link the admin copies and sends (email delivery is optional on this
 * platform, so the link is always shown). Open invites can be revoked.
 *
 * API: GET/POST /v1/accounts/invites, DELETE /v1/accounts/invites/{id}.
 */
import { useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Check, Copy, Link2, Trash2, UserPlus } from 'lucide-react';
import { Badge, Button, Card, CardContent, CardHeader, Input } from '@/shared/ui';
import { apiDelete, apiGet, apiPost, ApiError } from '@/shared/lib/api';
import { useToastStore } from '@/stores/useToastStore';

type InviteRole = 'admin' | 'manager' | 'editor' | 'viewer';

interface Invite {
  id: string;
  email: string;
  role: InviteRole;
  state: string;
  expires_at: string | null;
  created_at: string | null;
}

interface InviteCreated extends Invite {
  token: string;
}

const ROLES: InviteRole[] = ['viewer', 'editor', 'manager', 'admin'];

function inviteLink(token: string): string {
  return `${window.location.origin}/invite/${token}`;
}

export function TeamInvitesCard() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const addToast = useToastStore((s) => s.addToast);
  const [email, setEmail] = useState('');
  const [role, setRole] = useState<InviteRole>('editor');
  const [created, setCreated] = useState<InviteCreated | null>(null);
  const [copied, setCopied] = useState(false);

  const invitesQuery = useQuery({
    queryKey: ['account-invites'],
    queryFn: () => apiGet<Invite[]>('/v1/accounts/invites'),
    retry: false,
  });

  const createMutation = useMutation({
    mutationFn: (body: { email: string; role: InviteRole }) =>
      apiPost<InviteCreated, { email: string; role: InviteRole }>('/v1/accounts/invites', body),
    onSuccess: (data) => {
      setCreated(data);
      setCopied(false);
      setEmail('');
      void queryClient.invalidateQueries({ queryKey: ['account-invites'] });
    },
    onError: (error: Error) => {
      const message = error instanceof ApiError && error.status === 409
        ? t('team.invite_exists', { defaultValue: 'This email already has an account on this platform.' })
        : error.message;
      addToast({ type: 'error', title: t('toasts.error', { defaultValue: 'Error' }), message });
    },
  });

  const revokeMutation = useMutation({
    mutationFn: (id: string) => apiDelete(`/v1/accounts/invites/${id}`),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['account-invites'] }),
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!email.trim()) return;
    createMutation.mutate({ email: email.trim(), role });
  };

  const copy = async (token: string) => {
    try {
      await navigator.clipboard.writeText(inviteLink(token));
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  const invites = invitesQuery.data ?? [];

  return (
    <Card>
      <CardHeader
        title={t('team.invite_title', { defaultValue: 'Invite people' })}
        subtitle={t('team.invite_subtitle', {
          defaultValue: 'They join this account with the role you choose. Send them the link.',
        })}
        action={<UserPlus size={20} className="text-oe-blue" aria-hidden="true" />}
      />
      <CardContent>
        <form className="flex flex-col gap-3 sm:flex-row sm:items-end" onSubmit={onSubmit} data-testid="invite-form">
          <div className="flex-1">
            <Input
              label={t('team.invite_email', { defaultValue: 'Email' })}
              type="email"
              name="invite_email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          </div>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-xs font-medium text-content-secondary">
              {t('team.invite_role', { defaultValue: 'Role' })}
            </span>
            <select
              name="invite_role"
              className="h-9 rounded-lg border border-border-light bg-surface-elevated px-3 text-sm text-content-primary"
              value={role}
              onChange={(e) => setRole(e.target.value as InviteRole)}
            >
              {ROLES.map((r) => (
                <option key={r} value={r}>
                  {t(`users.role_${r}`, { defaultValue: r })}
                </option>
              ))}
            </select>
          </label>
          <Button type="submit" variant="primary" loading={createMutation.isPending} icon={<UserPlus size={14} />}>
            {t('team.invite_send', { defaultValue: 'Create invite' })}
          </Button>
        </form>

        {created && (
          <div className="mt-4 rounded-lg border border-oe-blue/30 bg-oe-blue/[0.05] px-4 py-3" data-testid="invite-created">
            <p className="text-sm text-content-primary">
              {t('team.invite_created', {
                defaultValue: 'Invite for {{email}} created. This link is shown only now - copy it and send it to them:',
                email: created.email,
              })}
            </p>
            <div className="mt-2 flex items-center gap-2">
              <code className="min-w-0 flex-1 truncate rounded bg-surface-elevated px-2 py-1 text-xs" data-testid="invite-link">
                {inviteLink(created.token)}
              </code>
              <Button
                variant="secondary"
                size="sm"
                icon={copied ? <Check size={14} /> : <Copy size={14} />}
                onClick={() => void copy(created.token)}
              >
                {copied ? t('team.copied', { defaultValue: 'Copied' }) : t('team.copy', { defaultValue: 'Copy' })}
              </Button>
            </div>
          </div>
        )}

        <div className="mt-5">
          <h3 className="text-xs font-medium uppercase tracking-wide text-content-tertiary">
            {t('team.invites_open', { defaultValue: 'Open invites' })}
          </h3>
          {invites.length === 0 ? (
            <p className="mt-2 text-sm text-content-secondary">
              {t('team.invites_none', { defaultValue: 'No open invites.' })}
            </p>
          ) : (
            <ul className="mt-2 divide-y divide-border-light rounded-xl border border-border-light" data-testid="invite-list">
              {invites.map((inv) => (
                <li key={inv.id} className="flex items-center gap-3 px-4 py-2.5">
                  <Link2 size={14} className="text-content-tertiary" />
                  <span className="min-w-0 flex-1 truncate text-sm text-content-primary">{inv.email}</span>
                  <Badge variant="neutral" size="sm">{inv.role}</Badge>
                  <Badge variant={inv.state === 'pending' ? 'blue' : 'neutral'} size="sm">{inv.state}</Badge>
                  <Button
                    variant="ghost"
                    size="sm"
                    icon={<Trash2 size={14} />}
                    aria-label={t('team.invite_revoke', { defaultValue: 'Revoke' })}
                    onClick={() => revokeMutation.mutate(inv.id)}
                  >
                    {t('team.invite_revoke', { defaultValue: 'Revoke' })}
                  </Button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </CardContent>
    </Card>
  );
}
