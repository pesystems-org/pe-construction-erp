// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Accept a team invitation: /invite/:token (team accounts, 2026-11-27).
 *
 * Public page. Reads what the link is for (account, email, role), asks for a
 * name and a password, and on accept the server creates the user inside the
 * inviting account and signs them in (refresh token as httpOnly cookie).
 */
import { useEffect, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { Building2, Mail, ShieldCheck } from 'lucide-react';
import { Button, Input, Logo } from '@/shared/ui';
import { COOKIE_AUTH_HEADERS, useAuthStore } from '@/stores/useAuthStore';
import { AuthBackground } from './AuthBackground';

interface InviteInfo {
  email: string;
  role: string;
  account_name: string;
  invited_by: string;
  expires_at: string | null;
}

function detailOf(body: unknown): string | null {
  if (body && typeof body === 'object' && 'detail' in body) {
    const d = (body as { detail: unknown }).detail;
    if (typeof d === 'string') return d;
    if (Array.isArray(d) && d[0] && typeof d[0] === 'object' && 'msg' in d[0]) return String((d[0] as { msg: unknown }).msg);
  }
  return null;
}

export function AcceptInvitePage() {
  const { t } = useTranslation();
  const { token = '' } = useParams<{ token: string }>();
  const navigate = useNavigate();
  const setTokens = useAuthStore((s) => s.setTokens);

  const [info, setInfo] = useState<InviteInfo | null>(null);
  const [loadError, setLoadError] = useState('');
  const [fullName, setFullName] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    fetch(`/api/v1/accounts/invites/lookup?token=${encodeURIComponent(token)}`)
      .then(async (res) => {
        const body = await res.json().catch(() => null);
        if (cancelled) return;
        if (!res.ok) {
          setLoadError(detailOf(body) || t('invite.invalid', { defaultValue: 'This invitation link is not valid.' }));
          return;
        }
        setInfo(body as InviteInfo);
      })
      .catch(() => {
        if (!cancelled) setLoadError(t('auth.server_error', { defaultValue: 'Unable to connect to server. Please try again.' }));
      });
    return () => {
      cancelled = true;
    };
  }, [token, t]);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError('');
    if (password !== confirm) {
      setError(t('invite.password_mismatch', { defaultValue: 'The two passwords do not match.' }));
      return;
    }
    setBusy(true);
    try {
      const res = await fetch('/api/v1/accounts/invites/accept', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', ...COOKIE_AUTH_HEADERS },
        body: JSON.stringify({ token, full_name: fullName, password, remember: true }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        setError(detailOf(body) || t('invite.accept_failed', { defaultValue: 'The invitation could not be accepted.' }));
        return;
      }
      setTokens((body as { access_token: string }).access_token, '', true, info?.email);
      void useAuthStore.getState().syncRoleFromServer();
      navigate('/', { replace: true });
    } catch {
      setError(t('auth.server_error', { defaultValue: 'Unable to connect to server. Please try again.' }));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="relative flex min-h-screen items-center justify-center bg-surface-secondary p-4 overflow-hidden">
      <AuthBackground />
      <div className="relative z-10 w-full max-w-[420px]">
        <div className="mb-8 text-center">
          <Logo size="xl" className="mx-auto shadow-xl" />
        </div>
        <div className="glass-strong rounded-2xl p-7 shadow-lg" data-testid="accept-invite">
          <h1 className="text-lg font-semibold text-content-primary">
            {t('invite.title', { defaultValue: 'Join your team' })}
          </h1>
          {loadError ? (
            <div className="mt-4 space-y-4">
              <p className="text-sm text-semantic-error" role="alert">{loadError}</p>
              <Link to="/login" className="text-sm font-medium text-oe-blue hover:underline">
                {t('invite.to_login', { defaultValue: 'Go to sign in' })}
              </Link>
            </div>
          ) : !info ? (
            <p className="mt-4 text-sm text-content-secondary">{t('common.loading', { defaultValue: 'Loading…' })}</p>
          ) : (
            <form className="mt-4 space-y-4" onSubmit={onSubmit}>
              <div className="space-y-1.5 rounded-lg border border-border-light bg-surface-secondary/40 px-4 py-3 text-sm">
                <div className="flex items-center gap-2 text-content-primary">
                  <Building2 size={14} className="text-oe-blue" />
                  <span className="font-medium" data-testid="invite-account">{info.account_name}</span>
                </div>
                <div className="flex items-center gap-2 text-content-secondary">
                  <Mail size={13} />
                  <span data-testid="invite-email">{info.email}</span>
                </div>
                <div className="flex items-center gap-2 text-content-secondary">
                  <ShieldCheck size={13} />
                  <span>
                    {t('invite.role_line', { defaultValue: 'Role: {{role}}', role: info.role })}
                    {info.invited_by
                      ? ` · ${t('invite.invited_by', { defaultValue: 'invited by {{name}}', name: info.invited_by })}`
                      : ''}
                  </span>
                </div>
              </div>
              <Input
                label={t('invite.full_name', { defaultValue: 'Your name' })}
                name="full_name"
                autoComplete="name"
                required
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
              />
              <Input
                label={t('invite.password', { defaultValue: 'Choose a password' })}
                name="password"
                type="password"
                autoComplete="new-password"
                hint={t('invite.password_hint', { defaultValue: 'At least 8 characters with letters and a number.' })}
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
              <Input
                label={t('invite.password_confirm', { defaultValue: 'Repeat the password' })}
                name="password_confirm"
                type="password"
                autoComplete="new-password"
                required
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
              />
              {error && (
                <p className="text-sm text-semantic-error" role="alert">
                  {error}
                </p>
              )}
              <Button type="submit" variant="primary" loading={busy} className="w-full">
                {t('invite.accept', { defaultValue: 'Accept and join' })}
              </Button>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
