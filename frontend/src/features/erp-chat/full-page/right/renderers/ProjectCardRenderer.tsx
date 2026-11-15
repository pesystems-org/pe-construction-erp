// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * `project_card` scaffold (AIHUB_DESIGN §7): the EOP tender card —
 * ИДЕНТИТЕТ · ФИНАНСИ · СРОК · ЦЕНООБРАЗУВАЩИ ТАВАНИ · ОЦЕНКА · ИТР · ПУСО ·
 * КСС РАМКА · ДОСИЕ · КАПАНИ. Sections are rendered from whatever the tool
 * returned; fields it could not establish come through as the literal
 * "не е установено" and render muted — never guessed.
 */
import {
  asRecord,
  displayValue,
  CardShell,
  CardTitle,
  SectionTitle,
  KVRow,
  KVBox,
} from './hubShared';

/** Section order from the spec; unknown extra sections append after it. */
const SECTION_ORDER = [
  'ИДЕНТИТЕТ',
  'ФИНАНСИ',
  'СРОК',
  'ЦЕНООБРАЗУВАЩИ ТАВАНИ',
  'ОЦЕНКА',
  'ИТР',
  'ПУСО',
  'КСС РАМКА',
  'ДОСИЕ',
  'КАПАНИ',
];

const UNKNOWN = 'не е установено';

function isUnknown(v: unknown): boolean {
  return v == null || v === '' || String(v).trim().toLowerCase() === UNKNOWN;
}

/** Field key → readable label: "buyer_eik" → "buyer eik". */
function fieldLabel(key: string): string {
  return key.replace(/_/g, ' ');
}

function UnknownValue() {
  return (
    <span style={{ color: 'var(--chat-text-tertiary)', fontStyle: 'italic' }}>{UNKNOWN}</span>
  );
}

export default function ProjectCardRenderer({ data }: { data: unknown }) {
  const card = asRecord(data);
  const name = card.name ?? card.име ?? card.title;
  const tenderId = card.tender_id ?? card.тендер;
  const sections = asRecord(card.sections);

  // Ordered section names: the spec's ten first, then any extra the tool sent.
  const sectionNames = [
    ...SECTION_ORDER.filter((s) => s in sections),
    ...Object.keys(sections).filter((s) => !SECTION_ORDER.includes(s)),
  ];

  // Flat fallback: no `sections` bag — render top-level scalar fields as one block.
  const flatFields = Object.entries(card).filter(
    ([k, v]) =>
      k !== 'sections' &&
      typeof v !== 'object' &&
      k !== 'name' &&
      k !== 'име' &&
      k !== 'title',
  );

  if (sectionNames.length === 0 && flatFields.length === 0) {
    return (
      <CardShell>
        <div style={{ padding: 24, color: 'var(--chat-text-tertiary)', textAlign: 'center' }}>
          Няма данни за карта на обекта
        </div>
      </CardShell>
    );
  }

  return (
    <CardShell>
      <CardTitle>
        {typeof name === 'string' && name ? name : 'Карта на обект'}
        {tenderId != null && (
          <span
            style={{
              marginLeft: 8,
              fontSize: 12,
              fontFamily: 'var(--chat-font-mono)',
              fontWeight: 500,
              color: 'var(--chat-text-tertiary)',
            }}
          >
            T{displayValue(tenderId)}
          </span>
        )}
      </CardTitle>

      {sectionNames.map((section) => {
        const fields = asRecord(sections[section]);
        const entries = Object.entries(fields);
        if (entries.length === 0) return null;
        return (
          <div key={section}>
            <SectionTitle>{section}</SectionTitle>
            <KVBox>
              {entries.map(([key, value]) => (
                <KVRow
                  key={key}
                  label={fieldLabel(key)}
                  value={isUnknown(value) ? <UnknownValue /> : displayValue(value)}
                />
              ))}
            </KVBox>
          </div>
        );
      })}

      {sectionNames.length === 0 && flatFields.length > 0 && (
        <KVBox>
          {flatFields.map(([key, value]) => (
            <KVRow
              key={key}
              label={fieldLabel(key)}
              value={isUnknown(value) ? <UnknownValue /> : displayValue(value)}
            />
          ))}
        </KVBox>
      )}
    </CardShell>
  );
}
