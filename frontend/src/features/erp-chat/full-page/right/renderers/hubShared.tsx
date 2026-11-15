// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Shared building blocks for the AI HUB card renderers (AIHUB_DESIGN §4-7):
 * a card shell, a key-value row, a section title and a literal-evidence list.
 * Same visual language as the existing renderers (chat tokens, mono labels).
 */
import type { ReactNode } from 'react';
import { getNumberLocale } from '@/stores/usePreferencesStore';

/** Coerce unknown tool data into a plain record (never throws). */
export function asRecord(data: unknown): Record<string, unknown> {
  return data && typeof data === 'object' && !Array.isArray(data)
    ? (data as Record<string, unknown>)
    : {};
}

/** Scalar-or-dash for display. Objects render as JSON, nullish as '-'. */
export function displayValue(v: unknown): string {
  if (v == null || v === '') return '-';
  if (typeof v === 'number') return v.toLocaleString(getNumberLocale());
  if (typeof v === 'boolean') return v ? 'да' : 'не';
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
}

/**
 * Provenance text for tool payloads that may arrive as a string OR as a
 * provenance dict. Two emitted shapes:
 *  - price_evidence._provenance: {origin_ref, source_kind, context, tender_id,
 *    source_label, bidder, buyer, tender_title, tender_number, tender_url,
 *    offer_id, bid_total, date} — display law (backend): tender id + date,
 *    bidder when resolved.
 *  - pricing-cards offer provenance: {offers, n_offers, newest_price_as_of,
 *    oldest_price_as_of}.
 * Anything else degrades to JSON — an object must NEVER reach a React child.
 */
export function provText(p: unknown): string {
  if (p == null || p === '') return '';
  if (typeof p === 'string') return p;
  if (typeof p !== 'object') return String(p);
  const d = p as Record<string, unknown>;
  if ('n_offers' in d || 'offers' in d) {
    const parts = [
      d.n_offers != null ? `${d.n_offers} оферти` : null,
      d.newest_price_as_of ? String(d.newest_price_as_of) : null,
    ].filter(Boolean);
    if (parts.length) return parts.join(' · ');
  }
  const parts = [
    d.bidder || d.buyer ? String(d.bidder ?? d.buyer) : null,
    d.source_label || d.tender_id || d.origin_ref
      ? `тендер ${String(d.source_label ?? d.tender_id ?? d.origin_ref)}`
      : null,
    d.date ? String(d.date) : null,
  ].filter(Boolean);
  return parts.length ? parts.join(' · ') : JSON.stringify(d);
}

export function CardShell({ children }: { children: ReactNode }) {
  return (
    <div style={{ overflow: 'auto', height: '100%', padding: 16, fontFamily: 'var(--chat-font-body)' }}>
      {children}
    </div>
  );
}

export function CardTitle({ children }: { children: ReactNode }) {
  return (
    <div
      style={{
        fontSize: 15,
        fontWeight: 700,
        color: 'var(--chat-text-primary)',
        marginBottom: 12,
        fontFamily: 'var(--chat-font-body)',
      }}
    >
      {children}
    </div>
  );
}

/** Uppercase mono section label (same idiom as ProjectSummaryRenderer). */
export function SectionTitle({ children }: { children: ReactNode }) {
  return (
    <div
      style={{
        fontSize: 11,
        fontFamily: 'var(--chat-font-mono)',
        color: 'var(--chat-text-tertiary)',
        textTransform: 'uppercase',
        letterSpacing: '0.03em',
        margin: '14px 0 6px',
      }}
    >
      {children}
    </div>
  );
}

/** Label/value row with the bottom rule, like BOQItemCreatedRenderer's rows. */
export function KVRow({ label, value, mono }: { label: string; value: ReactNode; mono?: boolean }) {
  return (
    <div
      style={{
        display: 'flex',
        justifyContent: 'space-between',
        gap: 12,
        padding: '6px 0',
        borderBottom: '1px solid var(--chat-border-subtle)',
        fontSize: 12.5,
        fontFamily: 'var(--chat-font-body)',
      }}
    >
      <span style={{ color: 'var(--chat-text-tertiary)', flexShrink: 0 }}>{label}</span>
      <span
        style={{
          textAlign: 'right',
          color: 'var(--chat-text-primary)',
          fontFamily: mono ? 'var(--chat-font-mono)' : undefined,
          fontVariantNumeric: 'tabular-nums',
          wordBreak: 'break-word',
        }}
      >
        {value}
      </span>
    </div>
  );
}

/** Bordered box wrapping a section's KV rows. */
export function KVBox({ children }: { children: ReactNode }) {
  return (
    <div
      style={{
        background: 'var(--chat-surface-1)',
        border: '1px solid var(--chat-border-subtle)',
        borderRadius: 'var(--chat-radius)',
        padding: '4px 12px',
      }}
    >
      {children}
    </div>
  );
}

/**
 * Literal evidence lines (quoted spans, gate reasons, findings) — the
 * doctrine's "every veto carries literal evidence" made visible.
 */
export function EvidenceList({ items }: { items: ReactNode[] }) {
  if (items.length === 0) return null;
  return (
    <ul
      style={{
        margin: '6px 0 0',
        padding: '0 0 0 14px',
        fontSize: 12,
        fontFamily: 'var(--chat-font-mono)',
        color: 'var(--chat-text-secondary)',
        lineHeight: 1.6,
      }}
    >
      {items.map((item, i) => (
        <li key={i}>{item}</li>
      ))}
    </ul>
  );
}
