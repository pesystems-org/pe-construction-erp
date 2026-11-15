// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * `match_trace` scaffold (AIHUB_DESIGN §5): the deterministic gate trace of
 * `explain_price_match` — position, pool counts, per-candidate gate results
 * with literal evidence, the median rule and the verdict.
 */
import { useState } from 'react';
import {
  asRecord,
  displayValue,
  provText,
  CardShell,
  CardTitle,
  SectionTitle,
  KVRow,
  KVBox,
  EvidenceList,
} from './hubShared';
import { getNumberLocale } from '@/stores/usePreferencesStore';

interface GateResult {
  gate?: string;
  result?: string;
  evidence?: string;
}

interface TraceCandidate {
  item_id?: string;
  code?: string;
  rate?: number | string;
  unit?: string;
  price_as_of?: string;
  /** Wire shape: string OR the price_evidence._provenance dict. */
  provenance?: string | Record<string, unknown>;
  score?: number;
  gates?: GateResult[];
  voter?: boolean;
}

interface MatchTrace {
  position?: {
    id?: string;
    ordinal?: string;
    description_raw?: string;
    description_normalized?: string;
    unit?: string;
    unit_family?: string;
  };
  signature?: Record<string, unknown>;
  pool?: { screened?: number; recalled?: number; voters?: number; vetoed?: number };
  candidates?: TraceCandidate[];
  median?: {
    rule?: string;
    dropped_min?: number;
    dropped_max?: number;
    voters?: unknown[];
    picked_item?: string;
    value?: number;
  };
  verdict?: string;
  pool_health?: string;
}

function fmtRate(v: number | string | undefined): string {
  if (v == null || v === '') return '-';
  const n = typeof v === 'number' ? v : Number(v);
  if (Number.isNaN(n)) return String(v);
  return n.toLocaleString(getNumberLocale(), {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

const gateColor = (result?: string): string =>
  result === 'veto' ? 'var(--chat-tool-error, #dc2626)' : 'var(--chat-tool-done, #16a34a)';

function CandidateRow({ c }: { c: TraceCandidate }) {
  const [open, setOpen] = useState(false);
  const gates = Array.isArray(c.gates) ? c.gates : [];
  return (
    <div style={{ borderTop: '1px solid var(--chat-border-subtle)', padding: '6px 0' }}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          width: '100%',
          background: 'none',
          border: 'none',
          padding: 0,
          cursor: 'pointer',
          fontSize: 12,
          fontFamily: 'var(--chat-font-body)',
          color: 'var(--chat-text-primary)',
          textAlign: 'left',
        }}
      >
        <span
          aria-hidden
          title={c.voter ? 'voter' : 'not a voter'}
          style={{ color: c.voter ? 'var(--chat-tool-done, #16a34a)' : 'var(--chat-text-tertiary)' }}
        >
          {c.voter ? '✓' : '✗'}
        </span>
        <span style={{ fontFamily: 'var(--chat-font-mono)', flexShrink: 0 }}>{c.code ?? c.item_id ?? '-'}</span>
        <span style={{ fontFamily: 'var(--chat-font-mono)', fontVariantNumeric: 'tabular-nums' }}>
          {fmtRate(c.rate)} {c.unit ?? ''}
        </span>
        <span style={{ flex: 1, color: 'var(--chat-text-tertiary)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {provText(c.provenance)}
        </span>
        <span style={{ color: 'var(--chat-text-tertiary)' }}>{open ? '▾' : '▸'}</span>
      </button>
      {open && gates.length > 0 && (
        <EvidenceList
          items={gates.map((g) => (
            <span key={g.gate}>
              <span style={{ color: gateColor(g.result) }}>{g.result ?? '?'}</span>
              {' '}
              {g.gate}
              {g.evidence ? ` — ${g.evidence}` : ''}
            </span>
          ))}
        />
      )}
    </div>
  );
}

export default function MatchTraceRenderer({ data }: { data: unknown }) {
  const trace = asRecord(data) as MatchTrace;
  const pos = trace.position ?? {};
  const pool = trace.pool ?? {};
  const candidates = Array.isArray(trace.candidates) ? trace.candidates : [];
  const median = trace.median ?? {};

  if (!pos.ordinal && !pos.description_raw && candidates.length === 0) {
    return (
      <CardShell>
        <div style={{ padding: 24, color: 'var(--chat-text-tertiary)', textAlign: 'center' }}>
          Няма данни за трасето
        </div>
      </CardShell>
    );
  }

  return (
    <CardShell>
      <CardTitle>
        Съвпадение — {pos.ordinal ? `${pos.ordinal} ` : ''}
        {pos.description_raw ?? pos.description_normalized ?? ''}
      </CardTitle>

      <KVBox>
        <KVRow label="Мярка" value={displayValue(pos.unit)} />
        <KVRow label="Пул" value={`скрийн: ${pool.screened ?? '-'} · повикани: ${pool.recalled ?? '-'} · гласували: ${pool.voters ?? '-'} · отхвърлени: ${pool.vetoed ?? '-'}`} mono />
        <KVRow label="Вердикт" value={displayValue(trace.verdict)} />
        <KVRow label="Здраве на пула" value={displayValue(trace.pool_health)} />
      </KVBox>

      {candidates.length > 0 && (
        <>
          <SectionTitle>Кандидати ({candidates.length})</SectionTitle>
          <KVBox>
            {candidates.map((c, i) => (
              <CandidateRow key={c.item_id ?? c.code ?? i} c={c} />
            ))}
          </KVBox>
        </>
      )}

      {median.value != null && (
        <>
          <SectionTitle>Медиана</SectionTitle>
          <KVBox>
            <KVRow label="Стойност" value={fmtRate(median.value)} mono />
            {median.rule && <KVRow label="Правило" value={median.rule} />}
            {median.picked_item && <KVRow label="Избран ред" value={median.picked_item} mono />}
            {(median.dropped_min != null || median.dropped_max != null) && (
              <KVRow
                label="Отпаднали"
                value={`min: ${fmtRate(median.dropped_min)} · max: ${fmtRate(median.dropped_max)}`}
                mono
              />
            )}
          </KVBox>
        </>
      )}
    </CardShell>
  );
}
