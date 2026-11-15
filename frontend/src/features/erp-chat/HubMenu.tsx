// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * AI HUB menu — the three hub modes under one dropdown, shared by the dock
 * (FloatingChatPanel composer) and the /chat page (ChatContextBar).
 *
 * Modeled on ChatHubMenu: outside-click and Escape close it. A pick does not
 * send free text — it calls ``onCommand`` with the Bulgarian label that lands
 * in the transcript and the structured ``hub_command`` the stream request
 * carries (AIHUB_DESIGN §6), so the backend runs a deterministic workflow
 * lane instead of improvising one.
 *
 * The menu is live, not static: items that cannot run right now are greyed
 * out with the reason (no bill pinned → every bill-scoped mode is off; every
 * leaf line priced → the pricing modes have nothing to do). The unpriced
 * count comes from the bill's own classification endpoint — exact integers,
 * never a rounded percentage — and re-reads every time the menu opens, so a
 * rate committed mid-session is seen on the next open.
 *
 * Sub-flows collect parameters only: "ЕОП ▸ Въведи номер на търг" and the
 * audit branch's "ЕОП търг ли е?" ask their question inside the menu, then
 * fire the lane that owns the answer — the routing lives in the backend
 * lanes, never in this component. The last tender id is remembered between
 * sessions (localStorage) so a re-run is one keypress.
 */
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, Coins, Command, Gavel, ShieldCheck } from 'lucide-react';
import { boqApi } from '@/features/boq/api';
import type { HubCommand, HubCommandMode } from './types';

const LAST_TENDER_KEY = 'aihub.lastTenderId';

function readLastTenderId(): string {
  try {
    return window.localStorage.getItem(LAST_TENDER_KEY) ?? '';
  } catch {
    return ''; // storage unavailable (private mode) — the prompt just opens empty
  }
}

function writeLastTenderId(id: string): void {
  try {
    window.localStorage.setItem(LAST_TENDER_KEY, id);
  } catch {
    /* storage unavailable — remembering is a convenience, never a gate */
  }
}

interface HubMenuItem {
  /** Bulgarian label — shown in the menu AND sent as the transcript message. */
  label: string;
  mode: HubCommandMode;
  /** The lane needs a bill: ``params.boq_id`` or the pinned ``client_context.boq_id``. */
  needsBoq?: boolean;
  /** The lane is pointless once every leaf line carries a rate. */
  needsUnpriced?: boolean;
  /** Pick opens an inline tender-id prompt instead of firing. */
  asksTenderId?: boolean;
  /** Pick asks "ЕОП търг ли е?" — Не fires the local lane, Да collects the tender id for the full one. */
  asksEopBid?: boolean;
  /** Pick opens an optional line-target input (ordinal digits or free text). */
  asksTarget?: boolean;
}

interface HubMenuGroup {
  id: string;
  label: string;
  icon: typeof Coins;
  items: HubMenuItem[];
}

const MENU: HubMenuGroup[] = [
  {
    id: 'pricing',
    label: 'Ценообразяване',
    icon: Coins,
    items: [
      { label: 'Автоматично прилагане', mode: 'pricing.auto_apply', needsBoq: true, needsUnpriced: true },
      { label: 'Предложи (карти по ред)', mode: 'pricing.suggest', needsBoq: true, needsUnpriced: true },
      { label: 'Проучи кандидатите', mode: 'pricing.investigate', asksTarget: true },
    ],
  },
  {
    id: 'eop',
    label: 'ЕОП',
    icon: Gavel,
    items: [
      { label: 'Въведи номер на търг', mode: 'eop.load', asksTenderId: true },
      { label: 'Оцени офертите', mode: 'eop.eval_offers', asksTenderId: true },
    ],
  },
  {
    id: 'audit',
    label: 'Одит',
    icon: ShieldCheck,
    items: [{ label: 'Одит на КСС', mode: 'audit.boq', needsBoq: true, asksEopBid: true }],
  },
];

/** The sub-view the menu is showing instead of the item list. */
type SubView =
  /** "ЕОП търг ли е?" — the audit branch question. */
  | { kind: 'eopBid' }
  /** Tender-id input; ``mode`` is the lane that consumes the id. */
  | { kind: 'tender'; mode: HubCommandMode; title: string }
  /** investigate target input — ordinal digits, free text, or empty. */
  | { kind: 'target' };

interface HubMenuProps {
  /** Fires the pick: the BG label becomes the chat message, the command the payload. */
  onCommand: (message: string, command: HubCommand) => void;
  disabled?: boolean;
  /** The pinned/active bill (``useProjectContextStore.activeBOQId``) — the same
   *  ``client_context.boq_id`` the stream request carries; what the bill-scoped
   *  lanes will run against. */
  boqId?: string | null;
}

export default function HubMenu({ onCommand, disabled, boqId }: HubMenuProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [openGroup, setOpenGroup] = useState<string | null>(null);
  const [sub, setSub] = useState<SubView | null>(null);
  const [inputValue, setInputValue] = useState('');
  /** Exact unpriced-leaf count for the pinned bill; null = unknown. */
  const [unpriced, setUnpriced] = useState<number | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  // Reopening starts from the top level, not a stale sub-state.
  useEffect(() => {
    if (!open) {
      setOpenGroup(null);
      setSub(null);
      setInputValue('');
    }
  }, [open]);

  // Live bill state, re-read every open: the exact count of leaf lines with
  // no rate (total_positions - positions_with_rates — the same "no rate"
  // definition the pricing lanes enumerate). A failed read leaves the count
  // unknown and everything enabled — the lane itself then answers honestly.
  useEffect(() => {
    let cancelled = false;
    setUnpriced(null);
    if (!open || !boqId) return;
    boqApi
      .getClassification(boqId)
      .then((res) => {
        if (cancelled) return;
        const m = res?.metrics;
        if (m) setUnpriced(Math.max(0, m.total_positions - m.positions_with_rates));
      })
      .catch(() => {
        /* unknown is not zero — items stay enabled and the lane reports */
      });
    return () => {
      cancelled = true;
    };
  }, [boqId, open]);

  const blockReason = (item: HubMenuItem): string | null => {
    if (item.needsBoq && !boqId) {
      return t('chat.hubmenu_needs_boq', { defaultValue: 'Първо маркирай КСС от контекстната лента' });
    }
    if (item.needsUnpriced && unpriced === 0) {
      return t('chat.hubmenu_all_priced', { defaultValue: 'Всички редове са оценени' });
    }
    return null;
  };

  const fire = (label: string, command: HubCommand) => {
    setOpen(false);
    onCommand(label, command);
  };

  const pick = (item: HubMenuItem) => {
    if (blockReason(item)) return;
    if (item.asksEopBid) {
      setSub({ kind: 'eopBid' });
      return;
    }
    if (item.asksTenderId) {
      setInputValue(readLastTenderId());
      setSub({ kind: 'tender', mode: item.mode, title: item.label });
      return;
    }
    if (item.asksTarget) {
      setInputValue('');
      setSub({ kind: 'target' });
      return;
    }
    fire(item.label, { mode: item.mode, params: {} });
  };

  // 'ЕОП търг ли е?' — Не means local checks only; Да collects the tender id
  // for the full chain (dossier → card → readiness → package → ZIP).
  const answerEopBid = (isEop: boolean) => {
    if (!isEop) {
      fire('Одит на КСС', { mode: 'audit.boq', params: {} });
      return;
    }
    setInputValue(readLastTenderId());
    setSub({ kind: 'tender', mode: 'audit.eop', title: 'Пълен одит по търг' });
  };

  const submitTender = (target: Extract<SubView, { kind: 'tender' }>) => {
    const id = inputValue.replace(/\D/g, '');
    if (!id) return;
    writeLastTenderId(id);
    fire(`${target.title}: ${id}`, { mode: target.mode, params: { tender_id: id } });
  };

  // Investigate target: digits name a line ordinal (resolved against the
  // pinned bill), anything else is a free-text corpus query, and empty means
  // the first unpriced line — which needs a pinned bill to exist at all.
  const targetTrim = inputValue.trim();
  const submitTarget = () => {
    const params: Record<string, unknown> =
      targetTrim === '' ? {} : /^\d+$/.test(targetTrim) && boqId ? { ordinal: targetTrim } : { query: targetTrim };
    fire(targetTrim ? `Проучи кандидатите: ${targetTrim}` : 'Проучи кандидатите', {
      mode: 'pricing.investigate',
      params,
    });
  };
  const canSubmitTarget = targetTrim !== '' || !!boqId;

  const inputKeyDown = (e: React.KeyboardEvent, submit: () => void, canSubmit: boolean) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      if (canSubmit) submit();
    } else if (e.key === 'Escape') {
      // The dock's Escape contract: consume it here so the panel (and this
      // menu) stay open; just back out of the prompt.
      e.preventDefault();
      e.stopPropagation();
      setSub(null);
      setInputValue('');
    }
  };

  const groupButton: React.CSSProperties = {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    width: '100%',
    padding: '7px 12px',
    fontSize: 12.5,
    fontWeight: 600,
    fontFamily: 'var(--chat-font-body)',
    color: 'var(--chat-text-primary)',
    background: 'transparent',
    border: 'none',
    cursor: 'pointer',
    textAlign: 'left',
  };
  const itemButton: React.CSSProperties = {
    display: 'block',
    width: '100%',
    padding: '6px 12px 6px 32px',
    fontSize: 12,
    fontFamily: 'var(--chat-font-body)',
    color: 'var(--chat-text-secondary)',
    background: 'transparent',
    border: 'none',
    cursor: 'pointer',
    textAlign: 'left',
    whiteSpace: 'nowrap',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
  };
  const promptTitle: React.CSSProperties = {
    fontSize: 11.5,
    fontFamily: 'var(--chat-font-body)',
    color: 'var(--chat-text-secondary)',
    marginBottom: 6,
  };
  const promptInput: React.CSSProperties = {
    flex: 1,
    minWidth: 0,
    padding: '5px 8px',
    fontSize: 12,
    fontFamily: 'var(--chat-font-mono)',
    color: 'var(--chat-text-primary)',
    background: 'var(--chat-surface-2)',
    border: '1px solid var(--chat-border)',
    borderRadius: 8,
    outline: 'none',
  };
  const promptSubmit = (enabled: boolean): React.CSSProperties => ({
    padding: '5px 12px',
    fontSize: 12,
    fontWeight: 600,
    fontFamily: 'var(--chat-font-body)',
    color: '#fff',
    background: 'var(--chat-accent)',
    border: 'none',
    borderRadius: 8,
    cursor: enabled ? 'pointer' : 'default',
    opacity: enabled ? 1 : 0.5,
  });

  const unpricedBadge = unpriced !== null && (
    <span
      data-testid="hubmenu-unpriced-badge"
      style={{
        marginLeft: 'auto',
        paddingLeft: 8,
        fontSize: 10.5,
        fontWeight: 500,
        color: 'var(--chat-text-tertiary)',
        whiteSpace: 'nowrap',
      }}
    >
      {unpriced > 0
        ? t('chat.hubmenu_unpriced_n', { defaultValue: '{{n}} без цена', n: unpriced })
        : t('chat.hubmenu_all_priced_badge', { defaultValue: 'всички оценени' })}
    </span>
  );

  return (
    <div ref={rootRef} style={{ position: 'relative', flexShrink: 0 }}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        disabled={disabled}
        aria-expanded={open}
        aria-haspopup="true"
        data-testid="hubmenu-button"
        title={t('chat.hubmenu_title', { defaultValue: 'AI Hub — pricing, EOP dossier, BOQ audit' })}
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 6,
          padding: '4px 12px',
          fontSize: 11.5,
          fontWeight: 600,
          fontFamily: 'var(--chat-font-body)',
          color: open ? '#fff' : 'var(--chat-accent)',
          background: open ? 'var(--chat-accent)' : 'var(--chat-surface-2)',
          border: '1px solid var(--chat-border-subtle)',
          borderRadius: 12,
          cursor: disabled ? 'not-allowed' : 'pointer',
          opacity: disabled ? 0.5 : 1,
          whiteSpace: 'nowrap',
        }}
      >
        <Command size={13} strokeWidth={1.9} />
        {t('chat.hubmenu_button', { defaultValue: 'AI Hub' })}
      </button>

      {open && (
        <div
          role="menu"
          data-testid="hubmenu-menu"
          style={{
            position: 'absolute',
            bottom: 'calc(100% + 8px)',
            right: 0,
            width: 'min(280px, 80vw)',
            maxHeight: '60vh',
            overflowY: 'auto',
            zIndex: 80,
            background: 'var(--chat-bg)',
            border: '1px solid var(--chat-border)',
            borderRadius: 'var(--chat-radius)',
            boxShadow: '0 12px 40px rgba(0,0,0,0.35)',
            padding: '4px 0',
          }}
        >
          {sub?.kind === 'eopBid' ? (
            /* "ЕОП търг ли е?" — the audit branch. Не runs the local checks;
               Да collects the tender id and runs the full audit.eop chain. */
            <div style={{ padding: '10px 12px' }}>
              <div style={promptTitle}>{t('chat.hubmenu_eop_bid_q', { defaultValue: 'ЕОП търг ли е?' })}</div>
              <div style={{ display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  data-testid="hubmenu-eopbid-no"
                  onClick={() => answerEopBid(false)}
                  style={{
                    flex: 1,
                    padding: '5px 8px',
                    fontSize: 12,
                    fontWeight: 600,
                    fontFamily: 'var(--chat-font-body)',
                    color: 'var(--chat-text-primary)',
                    background: 'var(--chat-surface-2)',
                    border: '1px solid var(--chat-border)',
                    borderRadius: 8,
                    cursor: 'pointer',
                  }}
                >
                  {t('chat.hubmenu_eopbid_no', { defaultValue: 'Не — локални проверки' })}
                </button>
                <button
                  type="button"
                  data-testid="hubmenu-eopbid-yes"
                  onClick={() => answerEopBid(true)}
                  style={{
                    flex: 1,
                    padding: '5px 8px',
                    fontSize: 12,
                    fontWeight: 600,
                    fontFamily: 'var(--chat-font-body)',
                    color: '#fff',
                    background: 'var(--chat-accent)',
                    border: 'none',
                    borderRadius: 8,
                    cursor: 'pointer',
                  }}
                >
                  {t('chat.hubmenu_eopbid_yes', { defaultValue: 'Да — пълен одит' })}
                </button>
              </div>
            </div>
          ) : sub?.kind === 'tender' ? (
            /* Inline tender-id prompt — replaces the item list until the id
               is submitted or Escape backs out to the menu. */
            <div style={{ padding: '10px 12px' }}>
              <div style={promptTitle}>{sub.title}</div>
              <div style={{ display: 'flex', gap: 6 }}>
                <input
                  autoFocus
                  data-testid="hubmenu-input"
                  value={inputValue}
                  onChange={(e) => setInputValue(e.target.value)}
                  onKeyDown={(e) => inputKeyDown(e, () => submitTender(sub), !!inputValue.replace(/\D/g, ''))}
                  inputMode="numeric"
                  placeholder={t('chat.hubmenu_tender_id', { defaultValue: '№ на търг (ЦАИС ЕОП)' })}
                  style={promptInput}
                />
                <button
                  type="button"
                  data-testid="hubmenu-submit"
                  onClick={() => submitTender(sub)}
                  disabled={!inputValue.replace(/\D/g, '')}
                  style={promptSubmit(!!inputValue.replace(/\D/g, ''))}
                >
                  {t('chat.hubmenu_go', { defaultValue: 'OK' })}
                </button>
              </div>
            </div>
          ) : sub?.kind === 'target' ? (
            /* investigate target: line ordinal, free text, or empty for the
               first unpriced line of the pinned bill. */
            <div style={{ padding: '10px 12px' }}>
              <div style={promptTitle}>
                {boqId
                  ? t('chat.hubmenu_target_hint', {
                      defaultValue: '№ на позиция или текст — празно = първият неоценен ред',
                    })
                  : t('chat.hubmenu_target_hint_noboq', {
                      defaultValue: 'Текст за търсене в корпуса (задължително без маркирано КСС)',
                    })}
              </div>
              <div style={{ display: 'flex', gap: 6 }}>
                <input
                  autoFocus
                  data-testid="hubmenu-input"
                  value={inputValue}
                  onChange={(e) => setInputValue(e.target.value)}
                  onKeyDown={(e) => inputKeyDown(e, submitTarget, canSubmitTarget)}
                  placeholder={t('chat.hubmenu_target_ph', { defaultValue: 'поз. № или текст' })}
                  style={promptInput}
                />
                <button
                  type="button"
                  data-testid="hubmenu-submit"
                  onClick={submitTarget}
                  disabled={!canSubmitTarget}
                  style={promptSubmit(canSubmitTarget)}
                >
                  {t('chat.hubmenu_go', { defaultValue: 'OK' })}
                </button>
              </div>
            </div>
          ) : (
            MENU.map((group) => {
              const Icon = group.icon;
              const expanded = openGroup === group.id;
              return (
                <div key={group.id}>
                  <button
                    type="button"
                    data-testid={`hubmenu-group-${group.id}`}
                    style={groupButton}
                    onClick={() => setOpenGroup(expanded ? null : group.id)}
                    aria-expanded={expanded}
                  >
                    <Icon size={13} strokeWidth={1.9} style={{ color: 'var(--chat-accent)', flexShrink: 0 }} />
                    <span style={{ flex: 1 }}>{group.label}</span>
                    {group.id === 'pricing' && unpricedBadge}
                    <ChevronRight
                      size={12}
                      strokeWidth={2}
                      style={{
                        color: 'var(--chat-text-tertiary)',
                        transform: expanded ? 'rotate(90deg)' : 'none',
                        transition: 'transform 0.12s',
                      }}
                    />
                  </button>
                  {expanded &&
                    group.items.map((item) => {
                      const reason = blockReason(item);
                      return (
                        <button
                          key={item.mode}
                          type="button"
                          role="menuitem"
                          data-testid={`hubmenu-item-${item.mode}`}
                          aria-disabled={reason ? true : undefined}
                          title={reason ?? item.label}
                          style={{
                            ...itemButton,
                            color: reason ? 'var(--chat-text-tertiary)' : itemButton.color,
                            cursor: reason ? 'not-allowed' : itemButton.cursor,
                            opacity: reason ? 0.6 : 1,
                          }}
                          onClick={() => pick(item)}
                          onMouseEnter={(e) => {
                            if (reason) return;
                            (e.currentTarget as HTMLButtonElement).style.color = 'var(--chat-text-primary)';
                            (e.currentTarget as HTMLButtonElement).style.background = 'var(--chat-surface-2)';
                          }}
                          onMouseLeave={(e) => {
                            (e.currentTarget as HTMLButtonElement).style.color = reason
                              ? 'var(--chat-text-tertiary)'
                              : 'var(--chat-text-secondary)';
                            (e.currentTarget as HTMLButtonElement).style.background = 'transparent';
                          }}
                        >
                          {item.label}
                        </button>
                      );
                    })}
                </div>
              );
            })
          )}
        </div>
      )}
    </div>
  );
}
