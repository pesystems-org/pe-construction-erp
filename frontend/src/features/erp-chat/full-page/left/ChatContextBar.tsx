// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Chat context bar — what the assistant will see as the working scope.
 *
 * Shows the active project (from the site-wide context) and lets the
 * operator pin a specific КСС bill so bill-scoped tools default to it.
 * The picked boq_id travels with every message in client_context.boq_id.
 */
import { useEffect, useState } from 'react';
import { useProjectContextStore } from '@/stores/useProjectContextStore';
import { boqApi } from '@/features/boq/api';
import { FolderOpen, FileSpreadsheet } from 'lucide-react';
import ChatHubMenu from './ChatHubMenu';
import HubMenu from '../../HubMenu';
import type { HubCommand } from '../../types';

interface BoqOption {
  id: string;
  name: string;
}

interface ChatContextBarProps {
  onSuggestion?: (text: string) => void;
  /** AI HUB menu pick — the BG label is the message, the command the payload. */
  onCommand?: (message: string, command: HubCommand) => void;
}

export default function ChatContextBar({ onSuggestion, onCommand }: ChatContextBarProps) {
  const activeProjectId = useProjectContextStore((s) => s.activeProjectId);
  const activeProjectName = useProjectContextStore((s) => s.activeProjectName);
  const activeBOQId = useProjectContextStore((s) => s.activeBOQId);
  const setActiveBOQ = useProjectContextStore((s) => s.setActiveBOQ);
  const [boqs, setBoqs] = useState<BoqOption[]>([]);

  useEffect(() => {
    let cancelled = false;
    if (!activeProjectId) {
      setBoqs([]);
      return;
    }
    boqApi
      .list(activeProjectId)
      .then((rows) => {
        if (cancelled) return;
        setBoqs((rows || []).map((b: { id: string; name?: string }) => ({ id: b.id, name: b.name || 'КСС' })));
      })
      .catch(() => {
        if (!cancelled) setBoqs([]);
      });
    return () => {
      cancelled = true;
    };
  }, [activeProjectId]);

  if (!activeProjectId) {
    return (
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          padding: '6px 12px',
          fontSize: 11.5,
          fontFamily: 'var(--chat-font-body)',
          color: 'var(--chat-text-tertiary)',
          borderTop: '1px solid var(--chat-border-subtle)',
          background: 'var(--chat-surface-1)',
        }}
      >
        <span style={{ flex: 1, textAlign: 'center' }}>
          No project selected — pick one from the app header to scope the assistant
        </span>
        <HubMenu boqId={activeBOQId} onCommand={(m, c) => onCommand?.(m, c)} />
        <ChatHubMenu onSuggestion={onSuggestion} />
      </div>
    );
  }

  return (
    <div
      style={{
        display: 'flex',
        alignItems: 'center',
        gap: 8,
        padding: '6px 12px',
        borderTop: '1px solid var(--chat-border-subtle)',
        background: 'var(--chat-surface-1)',
      }}
    >
      <span
        title={activeProjectName}
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 5,
          padding: '3px 10px',
          fontSize: 11.5,
          fontFamily: 'var(--chat-font-body)',
          color: 'var(--chat-text-secondary)',
          background: 'var(--chat-surface-2)',
          border: '1px solid var(--chat-border-subtle)',
          borderRadius: 12,
          maxWidth: '45%',
          overflow: 'hidden',
          textOverflow: 'ellipsis',
          whiteSpace: 'nowrap',
        }}
      >
        <FolderOpen size={12} strokeWidth={1.9} />
        {activeProjectName || 'Project'}
      </span>
      <span
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 5,
          fontSize: 11.5,
          fontFamily: 'var(--chat-font-body)',
          color: 'var(--chat-text-tertiary)',
          flex: 1,
        }}
      >
        <FileSpreadsheet size={12} strokeWidth={1.9} />
        <select
          value={activeBOQId ?? ''}
          onChange={(e) => setActiveBOQ(e.target.value || null)}
          style={{
            flex: 1,
            maxWidth: '100%',
            fontSize: 11.5,
            fontFamily: 'var(--chat-font-body)',
            color: 'var(--chat-text-primary)',
            background: 'var(--chat-surface-2)',
            border: '1px solid var(--chat-border-subtle)',
            borderRadius: 8,
            padding: '3px 6px',
            cursor: 'pointer',
            outline: 'none',
          }}
        >
          <option value="">{boqs.length ? 'КСС: all bills' : 'КСС: none found'}</option>
          {boqs.map((b) => (
            <option key={b.id} value={b.id}>
              КСС: {b.name}
            </option>
          ))}
        </select>
      </span>
      <HubMenu boqId={activeBOQId} onCommand={(m, c) => onCommand?.(m, c)} />
      <ChatHubMenu onSuggestion={onSuggestion} />
    </div>
  );
}
