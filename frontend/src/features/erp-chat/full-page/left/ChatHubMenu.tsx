// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Chat Hub — the assistant's capabilities under one dropdown.
 *
 * Everything that used to fill the right panel's empty state (how it
 * works, tool categories with clickable examples, cross-links to the
 * other AI surfaces) now lives in this menu so the chat area stays a
 * dedicated conversation hub. Clicking an example sends it; clicking
 * outside or pressing Escape closes the menu.
 */
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Sparkles } from 'lucide-react';
import DataPanelEmpty from '../right/DataPanelEmpty';

interface ChatHubMenuProps {
  onSuggestion?: (text: string) => void;
}

export default function ChatHubMenu({ onSuggestion }: ChatHubMenuProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  return (
    <div ref={rootRef} style={{ position: 'relative', flexShrink: 0 }}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="true"
        title={t('chat.hub_title', { defaultValue: 'Assistant hub — tools, examples, AI surfaces' })}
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
          cursor: 'pointer',
          whiteSpace: 'nowrap',
        }}
      >
        <Sparkles size={13} strokeWidth={1.9} />
        {t('chat.hub_button', { defaultValue: 'Hub' })}
      </button>

      {open && (
        <div
          role="menu"
          style={{
            position: 'absolute',
            bottom: 'calc(100% + 8px)',
            right: 0,
            width: 'min(780px, 92vw)',
            maxHeight: '72vh',
            overflowY: 'auto',
            zIndex: 80,
            background: 'var(--chat-bg)',
            border: '1px solid var(--chat-border)',
            borderRadius: 'var(--chat-radius)',
            boxShadow: '0 12px 40px rgba(0,0,0,0.35)',
          }}
        >
          <DataPanelEmpty
            onSuggestion={(text) => {
              setOpen(false);
              onSuggestion?.(text);
            }}
          />
        </div>
      )}
    </div>
  );
}
