// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Renderer for the backend `action_proposal_batch` tool result
 * (`handle_propose_pricing_for_lines`): the chat's pricing lane writes N
 * pending proposal cards per turn, grouped under one batch_id.
 *
 * Before this component, the shape fell through to GenericTableRenderer,
 * whose array-only model rendered the empty state ("No data to display")
 * while the proposals sat pending in the actions tray - measured live:
 * 49 cards in the DB, zero on the screen.
 */
import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { applyChatAction, applyChatActionsBatch } from '../../../actions/api';

interface BatchProposal {
  action_id?: string;
  position_id?: string;
  ordinal?: string;
  unit_rate?: number;
  currency?: string;
  voters?: number;
  lone_twin?: boolean;
  requires_attention?: boolean;
}

interface BatchData {
  boq_name?: string;
  batch_id?: string;
  created?: number;
  skipped?: number;
  proposals?: BatchProposal[];
  skipped_lines?: { ordinal?: string; position_id?: string; reason?: string }[];
  requires_attention_ordinals?: string[];
  note?: string;
}

export default function ActionProposalBatchRenderer({ data }: { data: unknown }) {
  const queryClient = useQueryClient();
  const d = (data ?? {}) as BatchData;
  const proposals = Array.isArray(d.proposals) ? d.proposals : [];
  const [busy, setBusy] = useState<string | null>(null);
  const [applied, setApplied] = useState<Record<string, string>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});

  if (!proposals.length) {
    return (
      <div style={{ padding: 24, color: 'var(--chat-text-tertiary)', textAlign: 'center' }}>
        No data to display
      </div>
    );
  }
  const remaining = proposals.filter((p) => p.action_id && !applied[p.action_id]);

  async function applyOne(p: BatchProposal) {
    if (!p.action_id || busy) return;
    setBusy(p.action_id);
    try {
      const res = await applyChatAction(p.action_id);
      setApplied((m) => ({ ...m, [p.action_id as string]: res.status }));
      queryClient.invalidateQueries({ queryKey: ['erp-chat-actions'] });
      queryClient.invalidateQueries();
    } catch (e) {
      setErrors((m) => ({ ...m, [p.action_id as string]: (e as Error).message || 'apply failed' }));
    } finally {
      setBusy(null);
    }
  }

  async function applyAll() {
    const ids = remaining.map((p) => p.action_id).filter((x): x is string => Boolean(x));
    if (!ids.length || busy) return;
    setBusy('__batch__');
    try {
      const res = await applyChatActionsBatch(ids);
      const ok: Record<string, string> = {};
      for (const a of res.items) ok[a.id] = a.status;
      setApplied((m) => ({ ...m, ...ok }));
      for (const err of res.errors) {
        setErrors((m) => ({ ...m, [err.id]: err.message || err.code }));
      }
      queryClient.invalidateQueries();
    } catch (e) {
      setErrors((m) => ({ ...m, __batch__: (e as Error).message || 'batch apply failed' }));
    } finally {
      setBusy(null);
    }
  }

  return (
    <div style={{ padding: 12, fontFamily: 'var(--chat-font-body)' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8 }}>
        <strong>{d.boq_name || 'BOQ'}</strong>
        <span style={{ color: 'var(--chat-text-tertiary)', fontSize: 12 }}>
          {d.created} proposals{d.skipped ? ` · ${d.skipped} skipped` : ''}
        </span>
        <button
          onClick={applyAll}
          disabled={busy !== null || !remaining.length}
          style={{ marginLeft: 'auto' }}
        >
          {busy === '__batch__' ? 'Applying…' : `Apply all (${remaining.length})`}
        </button>
      </div>
      {d.note && (
        <div style={{ fontSize: 12, color: 'var(--chat-text-tertiary)', marginBottom: 8 }}>{d.note}</div>
      )}
      {errors.__batch__ && (
        <div style={{ fontSize: 12, color: 'var(--chat-danger, #b3261e)', marginBottom: 8 }}>{errors.__batch__}</div>
      )}
      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
        <thead>
          <tr style={{ textAlign: 'left', color: 'var(--chat-text-tertiary)' }}>
            <th style={{ padding: '4px 6px' }}>Line</th>
            <th style={{ padding: '4px 6px' }}>Rate</th>
            <th style={{ padding: '4px 6px' }}>Voters</th>
            <th style={{ padding: '4px 6px' }}></th>
            <th style={{ padding: '4px 6px' }}></th>
          </tr>
        </thead>
        <tbody>
          {proposals.map((p, i) => {
            const id = p.action_id || '';
            const st = applied[id];
            const err = errors[id];
            return (
              <tr key={id || i} style={{ borderTop: '1px solid var(--chat-border, #e5e5e5)' }}>
                <td style={{ padding: '4px 6px' }}>{p.ordinal ?? ''}</td>
                <td style={{ padding: '4px 6px' }}>
                  {p.unit_rate != null ? `${p.unit_rate} ${p.currency || ''}`.trim() : ''}
                </td>
                <td style={{ padding: '4px 6px' }}>
                  {p.voters}
                  {p.lone_twin ? ' (twin)' : ''}
                  {p.requires_attention ? ' ⚠' : ''}
                </td>
                <td style={{ padding: '4px 6px', fontSize: 12 }}>
                  {st ? <span>{st}</span> : err ? <span style={{ color: 'var(--chat-danger, #b3261e)' }}>{err}</span> : ''}
                </td>
                <td style={{ padding: '4px 6px', textAlign: 'right' }}>
                  {id && !st && (
                    <button onClick={() => applyOne(p)} disabled={busy !== null}>
                      {busy === id ? 'Applying…' : 'Apply'}
                    </button>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
