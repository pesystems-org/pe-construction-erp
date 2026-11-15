// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * `eop_dossier_view` scaffold (AIHUB_DESIGN §4 tool 6, `eop_dossier_status`):
 * the on-disk tender dossier manifest — files, formats, bytes, per-file
 * status/errors and extracted-text counts.
 */
import {
  asRecord,
  CardShell,
  CardTitle,
  SectionTitle,
  KVRow,
  KVBox,
  EvidenceList,
} from './hubShared';
import { getNumberLocale } from '@/stores/usePreferencesStore';

interface DossierFile {
  name?: string;
  file?: string;
  path?: string;
  format?: string;
  bytes?: number;
  size?: number;
  status?: string;
  state?: string;
  error?: string;
  extracted_chars?: number;
  text_chars?: number;
}

interface DossierManifest {
  tender_id?: string;
  dir?: string;
  files?: DossierFile[];
  files_count?: number;
  total_bytes?: number;
}

function fileName(f: DossierFile): string {
  return f.name ?? f.file ?? f.path ?? '-';
}

function fileBytes(f: DossierFile): number | undefined {
  return f.bytes ?? f.size;
}

function fileChars(f: DossierFile): number | undefined {
  return f.extracted_chars ?? f.text_chars;
}

function fmtBytes(n: number | undefined): string {
  if (n == null) return '-';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toLocaleString(getNumberLocale(), { maximumFractionDigits: 1 })} KB`;
  return `${(n / (1024 * 1024)).toLocaleString(getNumberLocale(), { maximumFractionDigits: 1 })} MB`;
}

const statusColor = (status?: string): string => {
  if (!status) return 'var(--chat-text-tertiary)';
  const s = status.toLowerCase();
  if (s === 'error' || s === 'failed') return 'var(--chat-tool-error, #dc2626)';
  if (s === 'ok' || s === 'done' || s === 'extracted') return 'var(--chat-tool-done, #16a34a)';
  return 'var(--chat-text-secondary)';
};

export default function EopDossierViewRenderer({ data }: { data: unknown }) {
  const manifest = asRecord(data) as DossierManifest;
  const files = Array.isArray(manifest.files) ? manifest.files : [];
  const errors = files.filter((f) => f.error).map((f) => `${fileName(f)}: ${f.error}`);

  if (!manifest.tender_id && files.length === 0) {
    return (
      <CardShell>
        <div style={{ padding: 24, color: 'var(--chat-text-tertiary)', textAlign: 'center' }}>
          Няма данни за досието
        </div>
      </CardShell>
    );
  }

  const totalBytes = manifest.total_bytes ?? files.reduce((s, f) => s + (fileBytes(f) ?? 0), 0);

  return (
    <CardShell>
      <CardTitle>
        Досие {manifest.tender_id ? `T${manifest.tender_id}` : 'ЕОП'}
      </CardTitle>

      <KVBox>
        <KVRow label="Файлове" value={manifest.files_count ?? files.length} mono />
        <KVRow label="Общо" value={fmtBytes(totalBytes)} mono />
        {manifest.dir && <KVRow label="Папка" value={manifest.dir} mono />}
      </KVBox>

      {files.length > 0 && (
        <>
          <SectionTitle>Файлове ({files.length})</SectionTitle>
          <KVBox>
            {files.map((f, i) => (
              <KVRow
                key={fileName(f) + i}
                label={fileName(f)}
                value={
                  <span>
                    <span style={{ color: 'var(--chat-text-tertiary)' }}>
                      {(f.format ?? '').toUpperCase() || '-'} · {fmtBytes(fileBytes(f))}
                      {fileChars(f) != null
                        ? ` · ${fileChars(f)!.toLocaleString(getNumberLocale())} символа`
                        : ''}
                    </span>
                    {f.status ?? f.state ? (
                      <span style={{ marginLeft: 8, color: statusColor(f.status ?? f.state) }}>
                        {f.status ?? f.state}
                      </span>
                    ) : null}
                  </span>
                }
              />
            ))}
          </KVBox>
        </>
      )}

      {errors.length > 0 && (
        <>
          <SectionTitle>Грешки ({errors.length})</SectionTitle>
          <EvidenceList items={errors} />
        </>
      )}
    </CardShell>
  );
}
