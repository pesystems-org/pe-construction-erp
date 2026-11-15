// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * `audit_report` scaffold (AIHUB_DESIGN §4 tools 8-11): the deterministic
 * audit output — per-check counts plus a findings list where every finding
 * carries its line reference and the literal span it fired on.
 */
import {
  asRecord,
  displayValue,
  CardShell,
  CardTitle,
  SectionTitle,
  KVRow,
  KVBox,
  EvidenceList,
} from './hubShared';

interface AuditFinding {
  ordinal?: string;
  line?: string;
  check?: string;
  rule?: string;
  message?: string;
  finding?: string;
  span?: string;
  evidence?: string;
  severity?: string;
}

interface AuditReport {
  boq_id?: string;
  checked?: number;
  findings?: AuditFinding[];
  counts?: Record<string, number>;
}

function findingText(f: AuditFinding): string {
  return f.message ?? f.finding ?? f.check ?? f.rule ?? 'намиска';
}

function findingRef(f: AuditFinding): string {
  return f.ordinal ?? f.line ?? '';
}

export default function AuditReportRenderer({ data }: { data: unknown }) {
  const report = asRecord(data) as AuditReport;
  const findings = Array.isArray(report.findings) ? report.findings : [];
  const counts = asRecord(report.counts);

  if (findings.length === 0 && Object.keys(counts).length === 0 && report.checked == null) {
    return (
      <CardShell>
        <div style={{ padding: 24, color: 'var(--chat-text-tertiary)', textAlign: 'center' }}>
          Няма данни от одита
        </div>
      </CardShell>
    );
  }

  return (
    <CardShell>
      <CardTitle>Одит на КСС</CardTitle>

      <KVBox>
        {report.checked != null && <KVRow label="Проверени редове" value={report.checked} mono />}
        <KVRow label="Намиски" value={findings.length} mono />
        {Object.entries(counts).map(([k, v]) => (
          <KVRow key={k} label={k.replace(/_/g, ' ')} value={displayValue(v)} mono />
        ))}
      </KVBox>

      {findings.length > 0 && (
        <>
          <SectionTitle>Намиски ({findings.length})</SectionTitle>
          <EvidenceList
            items={findings.map((f) => {
              const ref = findingRef(f);
              const literal = f.span ?? f.evidence;
              return (
                <span key={`${ref}-${findingText(f)}-${literal ?? ''}`}>
                  {ref ? <strong>{ref}</strong> : null}
                  {ref ? ' — ' : ''}
                  {findingText(f)}
                  {literal ? ` — „${literal}“` : ''}
                </span>
              );
            })}
          />
        </>
      )}
    </CardShell>
  );
}
