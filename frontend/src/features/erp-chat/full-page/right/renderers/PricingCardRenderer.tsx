// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * `pricing_card` scaffold (AIHUB_DESIGN §4 tool 4, `pricing_cards_for_lines`):
 * informational per-line pricing evidence — ordinal, description, unit,
 * quantity, median, voter count, provenance and a veto summary. No commit
 * path: evidence only.
 */
import { asRecord, displayValue, provText, CardShell, CardTitle, KVRow, KVBox, EvidenceList } from './hubShared';
import { getNumberLocale } from '@/stores/usePreferencesStore';

interface PricingLine {
  position_id?: string;
  ordinal?: string;
  description?: string;
  unit?: string;
  quantity?: number;
  median?: number;
  voters?: number;
  /** Wire shape: string OR the offer-provenance dict {offers, n_offers, ...}. */
  provenance?: string | Record<string, unknown>;
  verdict?: string;
  /** Wire shape: list of strings OR the dict {conflicted_out, leaks, verdict}. */
  veto_summary?: string[] | Record<string, unknown>;
  vetoes?: string[];
}

/** veto_summary arrives as a string list OR as {conflicted_out, leaks, verdict}. */
function vetoLines(line: PricingLine): string[] {
  const vs = line.veto_summary;
  if (Array.isArray(vs)) return vs.map((v) => String(v));
  if (vs && typeof vs === 'object') {
    const d = vs as Record<string, unknown>;
    const lines = [
      d.conflicted_out != null ? `конфликтни: ${d.conflicted_out}` : null,
      d.leaks != null ? `изтичания: ${d.leaks}` : null,
      d.verdict != null ? `вердикт: ${d.verdict}` : null,
    ].filter((x): x is string => Boolean(x));
    if (lines.length) return lines;
  }
  return (line.vetoes ?? []).map((v) => String(v));
}

function fmtNum(v: number | undefined): string {
  if (v == null) return '-';
  return v.toLocaleString(getNumberLocale(), {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

function PricingLineCard({ line }: { line: PricingLine }) {
  const vetoItems = vetoLines(line);
  return (
    <div style={{ marginBottom: 14 }}>
      <div
        style={{
          fontSize: 12.5,
          fontWeight: 600,
          color: 'var(--chat-text-primary)',
          marginBottom: 6,
        }}
      >
        {line.ordinal ? `${line.ordinal} — ` : ''}
        {line.description ?? '-'}
      </div>
      <KVBox>
        <KVRow label="Мярка" value={displayValue(line.unit)} />
        <KVRow label="Количество" value={fmtNum(line.quantity)} mono />
        <KVRow label="Медиана" value={fmtNum(line.median)} mono />
        <KVRow label="Гласували" value={line.voters ?? '-'} mono />
        {line.provenance ? <KVRow label="Произход" value={provText(line.provenance)} /> : null}
        {line.verdict && <KVRow label="Оценка" value={line.verdict} />}
      </KVBox>
      {vetoItems.length > 0 && <EvidenceList items={vetoItems} />}
    </div>
  );
}

export default function PricingCardRenderer({ data }: { data: unknown }) {
  const rec = asRecord(data);
  // pricing_cards_for_lines emits {cards: [...]}; keep lines/[data] fallbacks.
  const rawLines = Array.isArray(rec.lines)
    ? rec.lines
    : Array.isArray(rec.cards)
      ? rec.cards
      : Array.isArray(data)
        ? data
        : [data];
  const lines = rawLines.filter(
    (l): l is Record<string, unknown> => !!l && typeof l === 'object',
  ) as PricingLine[];

  if (lines.length === 0) {
    return (
      <CardShell>
        <div style={{ padding: 24, color: 'var(--chat-text-tertiary)', textAlign: 'center' }}>
          Няма данни за ценообразяване
        </div>
      </CardShell>
    );
  }

  return (
    <CardShell>
      <CardTitle>Ценообразяване — карти по ред ({lines.length})</CardTitle>
      {lines.map((line, i) => (
        <PricingLineCard key={line.position_id ?? i} line={line} />
      ))}
    </CardShell>
  );
}
