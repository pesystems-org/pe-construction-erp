// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
import { useState, useEffect, useRef, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate, useParams } from 'react-router-dom';
import { ChevronDown, X, FileSpreadsheet, FilePlus2, Upload, FileUp } from 'lucide-react';
import { Button, Input } from '@/shared/ui';
import { useToastStore } from '@/stores/useToastStore';
import { useAuthStore } from '@/stores/useAuthStore';
import { useProjectContextStore } from '@/stores/useProjectContextStore';
import { fetchProjectList } from '@/shared/lib/projectList';
import { boqApi } from './api';

interface Project {
  id: string;
  name: string;
}

interface CreateBOQModalProps {
  open: boolean;
  onClose: () => void;
  defaultProjectId?: string;
}

type StartMode = 'empty' | 'import';

/**
 * Accepted import containers in the New BOQ window, grouped by the standard /
 * country they come from. Everything here is dispatched to the backend
 * `/import/auto/` endpoint, which sniffs the file and routes it to the matching
 * native parser (GAEB / FIEBDC-3 / Excel) or, for drawings and scans, to the
 * AI takeoff path. The `accept` string is derived from this list so the two can
 * never drift.
 */
const IMPORT_STANDARDS: { region: string; standard: string; exts: string[] }[] = [
  { region: 'Germany / Austria / Switzerland', standard: 'GAEB DA XML 3.3 (X81 / X83 / X84 / X86)', exts: ['.x81', '.x83', '.x84', '.x86', '.xml'] },
  { region: 'Spain / Latin America', standard: 'FIEBDC-3 (BC3)', exts: ['.bc3'] },
  { region: 'United Kingdom / United States / universal', standard: 'Excel or CSV (NRM / MasterFormat / custom columns)', exts: ['.xlsx', '.csv'] },
  { region: 'Drawings and scans (AI takeoff)', standard: 'PDF, IFC, DWG, RVT, DGN, images', exts: ['.pdf', '.ifc', '.dwg', '.rvt', '.dgn', '.jpg', '.jpeg', '.png', '.tiff'] },
];

const IMPORT_ACCEPT = Array.from(new Set(IMPORT_STANDARDS.flatMap((s) => s.exts))).join(',');

// ── Post-import text lint ────────────────────────────────────────────────
// After a file import, the backend scans positions for keyboard-script
// pollution and unit-spelling collisions (GET /boqs/{id}/text-lint/). The
// modal then shows a per-class "select if yes" step: fixable classes carry
// before→after proposals, flag-only classes are listed for manual review.
// Originals are preserved server-side under metadata.text_normalization.

interface LintExample {
  position_id: string | null;
  ordinal: string | null;
  before: string;
  after: string | null;
}

interface LintClass {
  count: number;
  fixable: boolean;
  examples: LintExample[];
}

interface LintReport {
  boq_id: string;
  position_count: number;
  classes: Record<string, LintClass>;
  total_fixable: number;
  total_flags: number;
}

const LINT_CLASS_LABELS: Record<string, string> = {
  mixed_script: 'Latin letters inside Cyrillic words',
  duplicate_word: 'Repeated words',
  dangling_punct: 'Dangling punctuation',
  unit_variant: 'Inconsistent unit spellings',
  unclosed_quote: 'Unclosed quotation marks',
  unclosed_bracket: 'Unclosed brackets',
  unknown_unit: 'Unrecognized units',
};

export function CreateBOQModal({ open, onClose, defaultProjectId }: CreateBOQModalProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const addToast = useToastStore((s) => s.addToast);

  // A caller that names no project gets the one in the top-bar switcher, the
  // project the reader is working in, rather than an empty picker.
  const activeProjectId = useProjectContextStore((s) => s.activeProjectId);
  const initialProjectId = defaultProjectId || activeProjectId || '';
  const [selectedProjectId, setSelectedProjectId] = useState(initialProjectId);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [eopTenderId, setEopTenderId] = useState('');
  const [eopIntel, setEopIntel] = useState<import('./api').EopTenderIntelligenceResponse | null>(null);
  const [loadingEop, setLoadingEop] = useState(false);
  const [startMode, setStartMode] = useState<StartMode>('empty');
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [touched, setTouched] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [lintEnabled, setLintEnabled] = useState(true);
  const [lintReport, setLintReport] = useState<LintReport | null>(null);
  const [lintBoqId, setLintBoqId] = useState<string | null>(null);
  const [lintSelected, setLintSelected] = useState<Record<string, boolean>>({});
  const [lintExpanded, setLintExpanded] = useState<Record<string, boolean>>({});
  const [lintApplying, setLintApplying] = useState(false);

  const { data: projects } = useQuery({
    queryKey: ['projects'],
    queryFn: () => fetchProjectList<Project[]>(),
    staleTime: 5 * 60_000,
  });

  // Sync default project when modal opens or defaultProjectId changes
  useEffect(() => {
    if (open) {
      setSelectedProjectId(initialProjectId);
      setName('');
      setDescription('');
      setEopTenderId('');
      setEopIntel(null);
      setLoadingEop(false);
      setStartMode('empty');
      setFile(null);
      setBusy(false);
      setError(null);
      setTouched(false);
      setLintEnabled(true);
      setLintReport(null);
      setLintBoqId(null);
      setLintSelected({});
      setLintExpanded({});
      setLintApplying(false);
    }
  }, [open, initialProjectId]);

  const stripExt = (filename: string): string => filename.replace(/\.[^./\\]+$/, '');

  // When importing, a missing name defaults to the file name so the user
  // does not have to type one just to get going.
  const effectiveName =
    name.trim() || (startMode === 'import' && file ? stripExt(file.name) : '');

  const projectError =
    touched && !selectedProjectId
      ? t('validation.required', { defaultValue: 'This field is required' })
      : undefined;
  const nameError =
    touched && !effectiveName
      ? t('validation.required', { defaultValue: 'This field is required' })
      : undefined;
  // An Excel 97-2003 workbook is read by no importer. Refuse it here, before
  // an empty BOQ is created and the upload is refused by the server in English.
  const isLegacyXls = startMode === 'import' && !!file && file.name.toLowerCase().endsWith('.xls');
  const fileError =
    touched && startMode === 'import' && !file
      ? t('boq.import_needs_file', { defaultValue: 'Choose a file to import, or switch to an empty BOQ.' })
      : isLegacyXls
        ? t('boq.import_preview.legacy_xls', {
            defaultValue:
              'This is an Excel 97-2003 workbook (.xls). Open it in Excel or LibreOffice, save it as an Excel workbook (.xlsx) and upload that file.',
          })
        : undefined;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setError(null);
    setTouched(true);

    if (!selectedProjectId || !effectiveName) return;
    if (startMode === 'import' && !file) return;
    if (isLegacyXls) return;

    setBusy(true);
    let lintTakeover = false;
    try {
      const boq = await boqApi.create({
        project_id: selectedProjectId,
        name: effectiveName,
        description,
      });

      if (startMode === 'import' && file) {
        addToast({
          type: 'info',
          title: t('boq.import_started', { defaultValue: 'Importing {{name}}…', name: file.name }),
          message: t('boq.import_started_hint', {
            defaultValue: 'Large files (PDF / CAD / 1000+ rows) may take up to 60 seconds.',
          }),
        });

        const token = useAuthStore.getState().accessToken;
        const form = new FormData();
        form.append('file', file);

        // The auto dispatcher sniffs the file and routes it to the native
        // GAEB / FIEBDC-3 / Excel parser, or to the AI path for drawings, so
        // every supported country standard lands on a real parser rather than
        // a generic guess. 5-minute ceiling so a hung upload cannot freeze
        // the UI (a 10k-row KCC can legitimately take minutes to import).
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 300_000);
        try {
          const res = await fetch(`/api/v1/boq/boqs/${boq.id}/import/auto/`, {
            method: 'POST',
            headers: token ? { Authorization: `Bearer ${token}` } : {},
            body: form,
            signal: controller.signal,
          });
          clearTimeout(timeoutId);
          if (!res.ok) {
            const body = (await res.json().catch(() => ({}))) as { detail?: unknown };
            throw new Error(typeof body.detail === 'string' ? body.detail : t('boq.import_failed', { defaultValue: 'Import failed' }));
          }
          const result = (await res.json()) as {
            imported: number;
            skipped?: number;
            total_items?: number;
            errors?: unknown[];
            source_format?: string;
            format_id?: string;
            currency?: string;
          };
          const denominator = result.total_items ?? result.imported + (result.skipped ?? 0);
          const fmtLabel = result.source_format ? ` (${result.source_format}${result.currency ? `, ${result.currency}` : ''})` : '';
          const errCount = Array.isArray(result.errors) ? result.errors.length : 0;
          addToast({
            type: result.imported > 0 ? 'success' : 'warning',
            title: t('boq.import_done', {
              defaultValue: 'Imported {{n}} of {{total}} positions{{label}}',
              n: result.imported,
              total: denominator,
              label: fmtLabel,
            }),
            message: errCount > 0 ? t('boq.import_errors', { defaultValue: '{{n}} row(s) could not be read', n: errCount }) : undefined,
          });

          // Post-import text lint: scan the fresh positions and, when
          // anything is found, hand the modal to the lint step instead of
          // navigating away. Advisory by design — a lint failure never
          // blocks the import that already succeeded.
          if (lintEnabled && result.imported > 0) {
            try {
              const lintRes = await fetch(`/api/v1/boq/boqs/${boq.id}/text-lint/`, {
                headers: token ? { Authorization: `Bearer ${token}` } : {},
              });
              if (lintRes.ok) {
                const report = (await lintRes.json()) as LintReport;
                if (report.total_fixable + report.total_flags > 0) {
                  const sel: Record<string, boolean> = {};
                  for (const [kind, cls] of Object.entries(report.classes)) {
                    if (cls.fixable && cls.count > 0) sel[kind] = true;
                  }
                  setLintReport(report);
                  setLintBoqId(boq.id);
                  setLintSelected(sel);
                  lintTakeover = true;
                }
              }
            } catch {
              // lint is advisory; never block an import that succeeded
            }
          }
        } catch (importErr) {
          clearTimeout(timeoutId);
          const isTimeout = importErr instanceof DOMException && importErr.name === 'AbortError';
          // The BOQ was created; only the import failed. Surface that clearly
          // and still navigate into the (empty) BOQ so the user can retry.
          addToast({
            type: 'error',
            title: t('boq.import_failed', { defaultValue: 'Import failed' }),
            message: isTimeout
              ? t('boq.import_timeout', { defaultValue: 'Server did not respond within 5 minutes. Try a smaller file.' })
              : importErr instanceof Error ? importErr.message : String(importErr),
          });
        }
      } else {
        addToast({ type: 'success', title: t('toasts.boq_created', { defaultValue: 'Bill of Quantities created successfully' }) });
      }

      queryClient.invalidateQueries({ queryKey: ['boqs', selectedProjectId] });
      queryClient.invalidateQueries({ queryKey: ['all-boqs'] });
      if (lintTakeover) return; // lint step takes over the modal below
      onClose();
      const eopParam = eopTenderId.trim() ? `?eopTenderId=${encodeURIComponent(eopTenderId.trim())}` : '';
      navigate(`/boq/${boq.id}${eopParam}`);
    } catch (createErr) {
      setError(createErr instanceof Error ? createErr.message : t('toasts.boq_create_failed', { defaultValue: 'Failed to create Bill of Quantities' }));
    } finally {
      setBusy(false);
    }
  };

  // Leave the lint step: the BOQ already exists, so skipping or applying
  // both land inside it rather than discarding the import.
  const finishLint = () => {
    const id = lintBoqId;
    setLintReport(null);
    setLintBoqId(null);
    setLintSelected({});
    setLintExpanded({});
    onClose();
    if (id) navigate(`/boq/${id}`);
  };

  const applyLint = async () => {
    if (!lintBoqId) return finishLint();
    setLintApplying(true);
    try {
      const token = useAuthStore.getState().accessToken;
      const classes = Object.entries(lintSelected)
        .filter(([, v]) => v)
        .map(([k]) => k);
      const res = await fetch(`/api/v1/boq/boqs/${lintBoqId}/text-lint/apply/`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify({ classes }),
      });
      if (res.ok) {
        const r = (await res.json()) as { changed_positions: number };
        addToast({
          type: 'success',
          title: t('boq.textlint.applied', {
            defaultValue: 'Normalized {{n}} position(s)',
            n: r.changed_positions,
          }),
        });
      } else {
        addToast({
          type: 'warning',
          title: t('boq.textlint.apply_failed', { defaultValue: 'Text normalization failed' }),
        });
      }
    } catch {
      addToast({
        type: 'warning',
        title: t('boq.textlint.apply_failed', { defaultValue: 'Text normalization failed' }),
      });
    } finally {
      setLintApplying(false);
      finishLint();
    }
  };

  if (!open) return null;

  const submitLabel =
    startMode === 'import'
      ? t('boq.create_and_import', { defaultValue: 'Create and import' })
      : t('boq.create_boq', { defaultValue: 'Create BOQ' });

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center">
      {/* Backdrop */}
      <div className="absolute inset-0 bg-black/70 backdrop-blur-lg animate-fade-in" onClick={busy ? undefined : onClose} />

      {/* Modal */}
      <div className="relative w-full max-w-lg mx-4 rounded-2xl bg-surface-elevated border border-border-light shadow-2xl animate-fade-in max-h-[90vh] overflow-y-auto">
        {/* Header */}
        <div className="flex items-center justify-between px-6 pt-6 pb-4">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-accent-primary/10">
              <FileSpreadsheet size={20} className="text-accent-primary" />
            </div>
            <div>
              <h2 className="text-lg font-semibold text-content-primary">
                {t('projects.new_boq', { defaultValue: 'New BOQ' })}
              </h2>
              <p className="text-xs text-content-tertiary">
                {t('boq.create_subtitle', { defaultValue: 'Create a new bill of quantities' })}
              </p>
            </div>
          </div>
          <button
            onClick={onClose}
            disabled={busy}
            aria-label={t('common.close', { defaultValue: 'Close' })}
            className="flex h-8 w-8 items-center justify-center rounded-lg text-content-tertiary hover:text-content-primary hover:bg-surface-secondary transition-colors disabled:opacity-50"
          >
            <X size={18} />
          </button>
        </div>

        {/* Body — after a successful import the lint step replaces the form */}
        {lintReport ? (
          <div className="px-6 pb-6 space-y-4">
            <div>
              <h3 className="text-sm font-semibold text-content-primary">
                {t('boq.textlint.title', {
                  defaultValue: 'Text check — {{n}} positions scanned',
                  n: lintReport.position_count,
                })}
              </h3>
              <p className="mt-0.5 text-xs text-content-tertiary">
                {t('boq.textlint.hint', {
                  defaultValue:
                    '{{f}} fixable and {{w}} manual issue(s) found. Select which classes to apply — the original text is kept in position metadata.',
                  f: lintReport.total_fixable,
                  w: lintReport.total_flags,
                })}
              </p>
            </div>

            <div className="max-h-[42vh] space-y-2 overflow-y-auto pr-1">
              {Object.entries(lintReport.classes)
                .filter(([, cls]) => cls.count > 0)
                .map(([kind, cls]) => (
                  <div key={kind} className="overflow-hidden rounded-lg border border-border-light">
                    <div className="flex items-center gap-2 px-3 py-2">
                      {cls.fixable ? (
                        <input
                          type="checkbox"
                          checked={Boolean(lintSelected[kind])}
                          onChange={(e) =>
                            setLintSelected((s) => ({ ...s, [kind]: e.target.checked }))
                          }
                          className="h-4 w-4 rounded border-border accent-oe-blue"
                          aria-label={LINT_CLASS_LABELS[kind] ?? kind}
                        />
                      ) : (
                        <span
                          className="flex h-4 w-4 items-center justify-center rounded-sm bg-semantic-warning/20 text-[10px] font-bold text-semantic-warning"
                          title={t('boq.textlint.manual_only', {
                            defaultValue: 'Manual review — not auto-fixed',
                          })}
                        >
                          !
                        </span>
                      )}
                      <button
                        type="button"
                        onClick={() =>
                          setLintExpanded((s) => ({ ...s, [kind]: !s[kind] }))
                        }
                        className="flex flex-1 items-center justify-between text-left text-sm text-content-primary"
                      >
                        <span>{LINT_CLASS_LABELS[kind] ?? kind}</span>
                        <span className="flex items-center gap-1.5 text-xs text-content-tertiary">
                          ×{cls.count}
                          <ChevronDown
                            size={14}
                            className={`transition-transform ${lintExpanded[kind] ? 'rotate-180' : ''}`}
                          />
                        </span>
                      </button>
                    </div>
                    {lintExpanded[kind] && (
                      <div className="max-h-48 space-y-1.5 overflow-y-auto border-t border-border-light bg-surface-secondary/40 px-3 py-2">
                        {cls.examples.map((ex, i) => (
                          <div key={i} className="text-xs leading-snug">
                            <span className="mr-1.5 text-content-tertiary">#{ex.ordinal}</span>
                            <span className={ex.after ? 'text-semantic-error/80 line-through' : 'text-content-primary'}>
                              {ex.before}
                            </span>
                            {ex.after && (
                              <>
                                {' → '}
                                <span className="text-semantic-success">{ex.after}</span>
                              </>
                            )}
                          </div>
                        ))}
                        {!cls.fixable && (
                          <p className="pt-0.5 text-[11px] italic text-content-tertiary">
                            {t('boq.textlint.manual_note', {
                              defaultValue: 'Ambiguous placement — fix manually inside the BOQ.',
                            })}
                          </p>
                        )}
                      </div>
                    )}
                  </div>
                ))}
            </div>

            <div className="flex items-center justify-end gap-3 pt-1">
              <Button variant="secondary" type="button" onClick={finishLint} disabled={lintApplying}>
                {t('boq.textlint.skip', { defaultValue: 'Skip' })}
              </Button>
              <Button
                variant="primary"
                type="button"
                onClick={applyLint}
                loading={lintApplying}
                disabled={!Object.values(lintSelected).some(Boolean)}
              >
                {t('boq.textlint.apply', { defaultValue: 'Apply selected' })}
              </Button>
            </div>
          </div>
        ) : (
        <form onSubmit={handleSubmit} className="px-6 pb-6 space-y-4">
          {/* Project selector */}
          <div>
            <label className="text-sm font-medium text-content-primary block mb-1.5">
              {t('common.project')}
              <span aria-hidden="true" className="ml-1 text-semantic-error">*</span>
            </label>
            <div className="relative">
              <select
                value={selectedProjectId}
                onChange={(e) => setSelectedProjectId(e.target.value)}
                className={`w-full h-10 appearance-none rounded-lg border px-3 pr-9 text-sm text-content-primary bg-surface-primary focus:outline-none focus:ring-2 focus:border-transparent transition-all duration-fast ease-oe ${
                  projectError
                    ? 'border-semantic-error focus:ring-semantic-error/30'
                    : 'border-border focus:ring-oe-blue hover:border-content-tertiary'
                }`}
                required aria-required="true"
                aria-invalid={Boolean(projectError)}
              >
                <option value="" disabled>
                  {t('boq.select_project', { defaultValue: 'Select Project' })}
                </option>
                {projects?.map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
              <ChevronDown size={14} className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-content-tertiary" />
            </div>
            {projectError && (
              <p className="mt-1 text-xs text-semantic-error" role="alert">{projectError}</p>
            )}
          </div>

          {/* Start mode: empty vs import */}
          <div>
            <label className="text-sm font-medium text-content-primary block mb-1.5">
              {t('boq.start_from', { defaultValue: 'Start from' })}
            </label>
            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                onClick={() => setStartMode('empty')}
                className={`flex items-center gap-2 rounded-lg border px-3 py-2.5 text-sm transition-colors ${
                  startMode === 'empty'
                    ? 'border-oe-blue bg-oe-blue/5 text-content-primary'
                    : 'border-border text-content-secondary hover:border-content-tertiary'
                }`}
                aria-pressed={startMode === 'empty'}
              >
                <FilePlus2 size={16} className={startMode === 'empty' ? 'text-oe-blue' : 'text-content-tertiary'} />
                {t('boq.start_empty', { defaultValue: 'Empty BOQ' })}
              </button>
              <button
                type="button"
                onClick={() => setStartMode('import')}
                className={`flex items-center gap-2 rounded-lg border px-3 py-2.5 text-sm transition-colors ${
                  startMode === 'import'
                    ? 'border-oe-blue bg-oe-blue/5 text-content-primary'
                    : 'border-border text-content-secondary hover:border-content-tertiary'
                }`}
                aria-pressed={startMode === 'import'}
                data-testid="create-boq-import-mode"
              >
                <Upload size={16} className={startMode === 'import' ? 'text-oe-blue' : 'text-content-tertiary'} />
                {t('boq.start_import', { defaultValue: 'Import a file' })}
              </button>
            </div>
          </div>

          {/* Import file picker + supported standards */}
          {startMode === 'import' && (
            <div className="space-y-3">
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                className={`flex w-full items-center gap-3 rounded-lg border border-dashed px-3 py-3 text-left text-sm transition-colors ${
                  fileError
                    ? 'border-semantic-error'
                    : 'border-border hover:border-oe-blue hover:bg-oe-blue/5'
                }`}
                data-testid="create-boq-file-picker"
              >
                <FileUp size={18} className="shrink-0 text-content-tertiary" />
                {file ? (
                  <span className="truncate text-content-primary">{file.name}</span>
                ) : (
                  <span className="text-content-tertiary">
                    {t('boq.import_choose_file', { defaultValue: 'Choose a file to import' })}
                  </span>
                )}
              </button>
              {fileError && (
                <p className="text-xs text-semantic-error" role="alert">{fileError}</p>
              )}
              <input
                ref={fileInputRef}
                type="file"
                accept={IMPORT_ACCEPT}
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0] ?? null;
                  setFile(f);
                  if (f && !name.trim()) setName(stripExt(f.name));
                  e.target.value = '';
                }}
                aria-label={t('boq.import_choose_file', { defaultValue: 'Choose a file to import' })}
              />

              <div className="rounded-lg bg-surface-secondary/60 px-3 py-2.5">
                <p className="text-xs font-medium text-content-secondary mb-1.5">
                  {t('boq.import_supported', { defaultValue: 'Supported standards' })}
                </p>
                <ul className="space-y-1">
                  {IMPORT_STANDARDS.map((s) => (
                    <li key={s.standard} className="flex flex-col text-xs leading-tight">
                      <span className="text-content-primary">{s.standard}</span>
                      <span className="text-content-tertiary">{s.region}</span>
                    </li>
                  ))}
                </ul>
              </div>

              <label className="flex cursor-pointer items-center gap-2 text-xs text-content-secondary">
                <input
                  type="checkbox"
                  checked={lintEnabled}
                  onChange={(e) => setLintEnabled(e.target.checked)}
                  className="h-3.5 w-3.5 rounded border-border accent-oe-blue"
                />
                {t('boq.textlint.enable', {
                  defaultValue: 'Check imported text for script and unit issues',
                })}
              </label>
            </div>
          )}

          {/* Name */}
          <Input
            label={t('boq.name_label', { defaultValue: 'BOQ Name' })}
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={t('boq.name_placeholder', {
              defaultValue: 'e.g. Main Building - Structural Works',
            })}
            required={startMode === 'empty'}
            aria-required={startMode === 'empty'}
            error={nameError}
            autoFocus
          />

          {/* EOP Tender ID (optional) — pulls tender docs & win/lose rules */}
          <div>
            <label className="text-sm font-medium text-content-primary block mb-1.5">
              ЕОП Тръжен ID / Поръчка (по избор)
            </label>
            <div className="flex items-center gap-2">
              <input
                type="text"
                data-testid="create-boq-eop-tender-id"
                value={eopTenderId}
                onChange={(e) => setEopTenderId(e.target.value)}
                placeholder="напр. T610421 или 610421 (за автоматично извличане на условията по ЗОП)"
                className="flex-1 h-10 rounded-lg border border-border px-3 text-sm text-content-primary placeholder:text-content-tertiary bg-surface-primary focus:outline-none focus:ring-2 focus:ring-oe-blue"
              />
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={loadingEop || !eopTenderId.trim()}
                onClick={async () => {
                  const tid = eopTenderId.trim();
                  if (!tid) return;
                  setLoadingEop(true);
                  try {
                    const intel = await boqApi.inspectEopTender(tid);
                    setEopIntel(intel);
                    if (!name.trim() && intel.project_title) {
                      setName(intel.project_title.slice(0, 80));
                    }
                    if (!description.trim()) {
                      setDescription(
                        `ЕОП ${intel.tender_id} · Таван: ${intel.budget_cap_no_vat_eur ?? '—'} € · ДРТ ${intel.pricing_ceilings.max_drt_pct}% / ДРМ ${intel.pricing_ceilings.max_drm_pct}% / ДСР ${intel.pricing_ceilings.max_dsr_pct}% / Печалба ${intel.pricing_ceilings.max_profit_pct}% · Срок: до ${intel.schedule_constraints.max_calendar_days} дни`,
                      );
                    }
                  } catch {
                    setEopIntel(null);
                  } finally {
                    setLoadingEop(false);
                  }
                }}
              >
                {loadingEop ? 'Четене…' : 'Извлечи от ЕОП'}
              </Button>
            </div>
            {eopIntel && (
              <div className="mt-2 rounded-lg border border-oe-blue/30 bg-oe-blue/5 p-2.5 text-xs text-content-secondary space-y-1">
                <div className="font-semibold text-content-primary">
                  {eopIntel.tender_id}: {eopIntel.project_title}
                </div>
                <div>
                  Прогнозна ст-ст: <strong>{eopIntel.budget_cap_no_vat_eur?.toLocaleString()} €</strong> (+{eopIntel.contingency_pct}% непредвидени) · Показатели: <strong>{eopIntel.pricing_ceilings.labor_rate_eur} €/чч | {eopIntel.pricing_ceilings.max_drt_pct}% | {eopIntel.pricing_ceilings.max_drm_pct}% | {eopIntel.pricing_ceilings.max_dsr_pct}% | {eopIntel.pricing_ceilings.max_profit_pct}%</strong> · Срок: <strong>{eopIntel.schedule_constraints.recommended_calendar_days} дни</strong> ({eopIntel.documents_count} док.)
                </div>
              </div>
            )}
          </div>

          {/* Description */}
          <div>
            <label className="text-sm font-medium text-content-primary block mb-1.5">
              {t('common.description')}
            </label>
            <textarea
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder={t('boq.scope_placeholder', { defaultValue: 'Scope of this BOQ...' })}
              rows={2}
              className="w-full rounded-lg border border-border px-3 py-2.5 text-sm text-content-primary placeholder:text-content-tertiary bg-surface-primary focus:outline-none focus:ring-2 focus:ring-oe-blue focus:border-transparent transition-all duration-fast ease-oe hover:border-content-tertiary resize-none"
            />
          </div>

          {/* Error */}
          {error && (
            <div className="rounded-lg bg-semantic-error-bg px-3 py-2 text-sm text-semantic-error">
              {error}
            </div>
          )}

          {/* Actions */}
          <div className="flex items-center justify-end gap-3 pt-2">
            <Button variant="secondary" type="button" onClick={onClose} disabled={busy}>
              {t('common.cancel')}
            </Button>
            <Button variant="primary" type="submit" loading={busy}>
              {submitLabel}
            </Button>
          </div>
        </form>
        )}
      </div>
    </div>
  );
}

// Route compat — redirects to /boq and opens modal
export function CreateBOQPage() {
  const navigate = useNavigate();
  const { projectId } = useParams<{ projectId: string }>();

  useEffect(() => {
    navigate('/boq', { state: { openCreateModal: true, projectId }, replace: true });
  }, [navigate, projectId]);

  return null;
}
