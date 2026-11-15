// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// KccImportPage — universal КСС upload front-door.
//
// Unlike the legacy column-mapping importer, this flow needs no mapping:
// kcc_universal understands every tender layout (multi-row headers, section
// trees, material splits, blank offers). The user drops a workbook, names a
// catalog (defaults to the tender id from the filename convention
// NNNN__name.xls), and every extracted row lands as catalog evidence —
// corpus admission stays a separate promotion, never an upload side-effect.
import { useState, useCallback, useRef, type DragEvent, type ChangeEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Upload, FileSpreadsheet, CheckCircle2, AlertTriangle } from 'lucide-react';
import { Breadcrumb, Button, Card } from '@/shared/ui';
import { PageHeader } from '@/shared/ui/PageHeader';
import { useAuthStore } from '@/stores/useAuthStore';

interface KccImportSummary {
  catalog_id: string;
  catalog_name: string;
  tender_id: string | null;
  file: string;
  items_extracted: number;
  items_inserted: number;
  duplicates_skipped: number;
  priced_items: number;
  currency: string | null;
  analyses: number;
  analysis_resources: number;
}

interface ImportOutcome {
  file: string;
  ok: boolean;
  summary?: KccImportSummary;
  error?: string;
}

function authHeaders(): Record<string, string> {
  const token = useAuthStore.getState().accessToken;
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  return headers;
}

export function KccImportPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [files, setFiles] = useState<File[]>([]);
  const [catalogName, setCatalogName] = useState('');
  const [dragOver, setDragOver] = useState(false);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<ImportOutcome[]>([]);
  const abortRef = useRef<AbortController | null>(null);

  const reset = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setFiles([]);
    setCatalogName('');
    setError(null);
    setResults([]);
    setProgress(0);
    setBusy(false);
  }, []);

  const pick = useCallback((incoming: FileList | File[] | null | undefined) => {
    if (!incoming?.length) return;
    const accepted: File[] = [];
    let badType = false;
    for (const f of Array.from(incoming)) {
      if (!/\.(xlsx?|xlsm)$/i.test(f.name)) { badType = true; continue; }
      accepted.push(f);
    }
    setError(badType
      ? t('kcc_import.bad_type', { defaultValue: 'Excel workbooks only (.xls/.xlsx) — skipped' })
      : null);
    if (!accepted.length) return;
    setResults([]);
    setFiles(prev => {
      const seen = new Set(prev.map(p => `${p.name}:${p.size}`));
      return [...prev, ...accepted.filter(f => !seen.has(`${f.name}:${f.size}`))];
    });
  }, [t]);

  const onDrop = useCallback((e: DragEvent) => {
    e.preventDefault();
    setDragOver(false);
    pick(e.dataTransfer.files);
  }, [pick]);

  const onInput = useCallback((e: ChangeEvent<HTMLInputElement>) => {
    pick(e.target.files);
  }, [pick]);

  const submit = useCallback(async () => {
    if (!files.length) return;
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setBusy(true);
    setError(null);
    setResults([]);
    setProgress(0);
    const out: ImportOutcome[] = [];
    try {
      for (const f of files) {
        if (ctrl.signal.aborted) break;
        setProgress(out.length + 1);
        try {
          const fd = new FormData();
          fd.append('file', f);
          if (catalogName.trim()) fd.append('catalog_name', catalogName.trim());
          const res = await fetch('/api/v1/costs/import/kcc/', {
            method: 'POST',
            headers: authHeaders(),
            body: fd,
            signal: ctrl.signal,
          });
          const body = await res.json().catch(() => null);
          if (!res.ok) {
            throw new Error(body?.detail ?? `Import failed (${res.status})`);
          }
          out.push({ file: f.name, ok: true, summary: body as KccImportSummary });
        } catch (e) {
          if (e instanceof DOMException && e.name === 'AbortError') break;
          out.push({ file: f.name, ok: false, error: e instanceof Error ? e.message : String(e) });
        }
        setResults([...out]);
      }
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
      setBusy(false);
      setProgress(0);
    }
  }, [files, catalogName]);

  return (
    <div className="space-y-5 animate-fade-in">
      <Breadcrumb items={[{ label: t('costs.title') }, { label: t('kcc_import.title', { defaultValue: 'КСС Import' }) }]} />
      <PageHeader
        srTitle={t('kcc_import.title', { defaultValue: 'КСС Import' })}
        subtitle={t('kcc_import.subtitle', {
          defaultValue: 'Universal tender-bill parser — drop any КСС workbook; every extracted row lands in a tender catalog as evidence.',
        })}
      />

      <Card className="p-5 space-y-4">
        <div
          onDrop={onDrop}
          onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
          onDragLeave={() => setDragOver(false)}
          className={`rounded-lg border-2 border-dashed p-8 text-center transition-colors ${
            dragOver ? 'border-oe-blue bg-oe-blue-subtle/20' : 'border-border-light'
          }`}
        >
          <Upload className="mx-auto mb-3 text-content-tertiary" size={28} />
          {files.length ? (
            <div className="space-y-2">
              {files.map((f, i) => (
                <div key={`${f.name}:${f.size}`} className="flex items-center justify-center gap-2 text-sm text-content-primary">
                  <FileSpreadsheet size={16} className="text-oe-blue" />
                  <span className="font-medium">{f.name}</span>
                  <span className="text-content-tertiary">({(f.size / 1024).toFixed(0)} KB)</span>
                  {!busy && (
                    <button
                      type="button"
                      onClick={() => setFiles(prev => prev.filter((_, j) => j !== i))}
                      className="text-content-tertiary hover:text-content-primary px-1"
                      title={t('kcc_import.clear', { defaultValue: 'Изчисти файла' })}
                    >
                      ×
                    </button>
                  )}
                </div>
              ))}
              <p className="text-xs text-content-tertiary">
                {t('kcc_import.add_more_hint', { defaultValue: 'Drop more workbooks to add them, or' })}{' '}
                <label className="text-oe-blue-text cursor-pointer underline">
                  {t('kcc_import.browse', { defaultValue: 'browse' })}
                  <input type="file" multiple accept=".xls,.xlsx,.xlsm" className="hidden" onChange={onInput} />
                </label>
              </p>
            </div>
          ) : (
            <p className="text-sm text-content-secondary">
              {t('kcc_import.drop', { defaultValue: 'Drop КСС workbooks here, or' })}{' '}
              <label className="text-oe-blue-text cursor-pointer underline">
                {t('kcc_import.browse', { defaultValue: 'browse' })}
                <input type="file" multiple accept=".xls,.xlsx,.xlsm" className="hidden" onChange={onInput} />
              </label>
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-end gap-3">
          <div className="flex-1 min-w-[220px]">
            <label className="block text-xs font-medium text-content-secondary mb-1">
              {t('kcc_import.catalog', { defaultValue: 'Catalog (tender ID)' })}
            </label>
            <input
              value={catalogName}
              onChange={(e) => setCatalogName(e.target.value)}
              placeholder={t('kcc_import.catalog_ph', { defaultValue: 'Auto: KCC <tender-id> from filename' })}
              className="w-full rounded-md border border-border-light bg-surface px-3 py-2 text-sm"
            />
          </div>
          <Button onClick={submit} disabled={!files.length || busy}>
            {busy
              ? t('kcc_import.importing_n', { defaultValue: 'Importing… ({{done}}/{{total}})', done: Math.min(progress, files.length), total: files.length })
              : t('kcc_import.go', { defaultValue: 'Import' })}
          </Button>
          {(busy || files.length > 0 || results.length > 0 || error) && (
            <Button variant="secondary" onClick={reset}>
              {t('kcc_import.cancel', { defaultValue: 'Cancel' })}
            </Button>
          )}
        </div>

        {error && (
          <div className="flex items-center gap-2 rounded-md bg-red-500/10 border border-red-500/30 px-3 py-2 text-sm text-red-600">
            <AlertTriangle size={15} /> {error}
          </div>
        )}

        {results.map((r) => r.ok && r.summary ? (
          <div key={r.file} className="rounded-md bg-emerald-500/10 border border-emerald-500/30 p-4 space-y-2">
            <div className="flex items-center gap-2 text-sm font-medium text-emerald-700">
              <CheckCircle2 size={15} />
              {t('kcc_import.done', { defaultValue: 'Imported into' })} <b>{r.summary.catalog_name}</b>
              {r.summary.tender_id && <span className="text-content-tertiary">(tender {r.summary.tender_id})</span>}
              <span className="text-2xs text-content-tertiary font-normal">· {r.file}</span>
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-sm">
              <div><span className="text-content-tertiary block text-2xs">Items</span><b>{r.summary.items_inserted}</b></div>
              <div><span className="text-content-tertiary block text-2xs">Priced</span><b>{r.summary.priced_items}</b></div>
              <div><span className="text-content-tertiary block text-2xs">Duplicates skipped</span><b>{r.summary.duplicates_skipped}</b></div>
              <div><span className="text-content-tertiary block text-2xs">Currency</span><b>{r.summary.currency ?? '—'}</b></div>
            </div>
            {(r.summary.analyses > 0) && (
              <div className="text-2xs text-content-secondary">
                {r.summary.analyses} analysis blocks · {r.summary.analysis_resources} resource rows
              </div>
            )}
          </div>
        ) : (
          <div key={r.file} className="flex items-center gap-2 rounded-md bg-red-500/10 border border-red-500/30 px-3 py-2 text-sm text-red-600">
            <AlertTriangle size={15} /> <span className="font-medium">{r.file}:</span> {r.error}
          </div>
        ))}

        {results.some(r => r.ok) && (
          <Button variant="secondary" onClick={() => navigate('/costs/radar')}>
            {t('kcc_import.to_radar', { defaultValue: 'Open market radar' })}
          </Button>
        )}
      </Card>
    </div>
  );
}

export default KccImportPage;
