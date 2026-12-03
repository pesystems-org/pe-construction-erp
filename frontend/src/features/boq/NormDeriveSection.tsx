// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Derive a position's resource split from the УСН norm library.
 *
 * This is the interactive half of "Анализ на цената": when a position has
 * no resource split, the backend can propose one - match the description
 * onto an oe_norm_task шифър, explode its recipe, and price what the
 * res->corpus map already resolved. Everything here is evidence-first:
 * norm candidates are shown scored and the operator picks one, unpriced
 * resources arrive with a null rate and their candidate shortlist, and a
 * rate the operator types is sent back and learned as an operator pick in
 * oe_norm_res_map so the same resource prices itself next time.
 *
 * Apply writes `metadata.resources` through the ordinary position-update
 * path - after it lands, the drawer above this section renders the split
 * as though it had always been there, which is the point.
 */
import {
  useEffect,
  useMemo,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  BookOpen,
  Check,
  Loader2,
  Pencil,
  Plus,
  Search,
  Trash2,
  X,
} from 'lucide-react';
import {
  boqApi,
  precedentDivergenceDetail,
  type PrecedentDivergenceDetail,
  type NormBook,
  type NormCandidate,
  type NormComponent,
  type NormDetail,
  type NormParams,
  type NormRecipeRow,
  type NormResourceRef,
} from './api';
import { getErrorMessage } from '@/shared/lib/api';
import { formatSourceLabel } from '@/shared/lib/formatters';
import { formatCurrency, toNum } from '@/shared/lib/money';
import { formatValue } from '@/shared/lib/numberFormat';

const KIND_DOT_CLASSES: Record<string, string> = {
  material: 'bg-blue-500',
  labor: 'bg-amber-500',
  machinery: 'bg-teal-500',
  equipment: 'bg-violet-500',
  subcontractor: 'bg-pink-500',
  service: 'bg-indigo-500',
  transport: 'bg-cyan-600',
  overhead: 'bg-orange-500',
  profit: 'bg-emerald-600',
  other: 'bg-gray-500',
};

const KIND_LABEL_KEYS: Record<string, string> = {
  labor: 'price_breakdown.kind.labor',
  material: 'price_breakdown.kind.material',
  machinery: 'price_breakdown.kind.machinery',
  service: 'boq.kind.services',
  transport: 'boq.kind.transport',
  overhead: 'boq.kind.overhead',
  profit: 'boq.kind.profit',
  other: 'price_breakdown.kind.other',
};

const LADDER_KINDS = new Set(['overhead', 'profit']);

function rateKey(c: NormComponent): string {
  return `${c.kod}|${c.group_id}`;
}

function normOptionLabel(c: NormCandidate, searched?: boolean): string {
  return (
    `${searched ? '🔎 ' : ''}` +
    `${c.picked ? '⌖ ' : ''}` +
    `${c.authority ? '★КСС ' : c.authority_family ? 'КСС~ ' : ''}` +
    `${c.jifwr} — ${c.name} [${c.unit}]` +
    `${c.score != null ? ` (${Math.round(c.score * 100)}%)` : ''}` +
    `${c.resolved_by_analysis ? ' ⚓анализ' : ''}` +
    `${c.unit_compatible ? '' : ' ⚠ мярка'}` +
    `${c.op_mismatch ? ' ⚠ вид работа' : ''}` +
    `${(c.spec_conflicts ?? []).length ? ' ⚠ спец' : ''}` +
    `${c.supply_missing ? ' ⚠ без доставка' : ''}` +
    `${c.machinery_missing ? ' ⚠ без механизация' : ''}` +
    `${c.suspect_recipe ? ' ⚠ норма' : ''}` +
    `${c.empty_recipe ? ' ⚠ без норма' : ''}` +
    `${c.also_jifwrs?.length ? ` (+${c.also_jifwrs.length} клона)` : ''}` +
    `${c.book_anchored ? ' ◉' : ''}` +
    `${c.book_name ? ` · ${c.book_name}` : ''}`
  );
}

/** Variant lists can run to 20+ rows (скеле families, мостове/колони
 *  tails) - the picker shows the most line-relevant head of the list and
 *  the search box reaches the rest. The backend already orders tails by
 *  how much of each the line names. */
const _MAX_VARIANTS_SHOWN = 8;

/** A variant inside a family: its qualifier tail is the distinguishing
 *  evidence ('със скоба'), not the shared head. */
function variantOptionLabel(v: NormCandidate): string {
  return (
    `${v.picked ? '⌖ ' : ''}` +
    `${v.authority ? '★КСС ' : ''}` +
    `${v.jifwr} — ${v.qualifier ?? v.name}` +
    `${v.score != null ? ` (${Math.round(v.score * 100)}%)` : ''}` +
    `${v.unit_compatible ? '' : ' ⚠ мярка'}` +
    `${v.empty_recipe ? ' ⚠ без норма' : ''}` +
    `${v.also_jifwrs?.length ? ` (+${v.also_jifwrs.length} клона)` : ''}` +
    `${v.suspect_recipe ? ` ⚠ норма${v.suspect_detail ? `: ${v.suspect_detail}` : ''}` : ''}`
  );
}

/** Norm picker over the WHOLE library: the scored candidates stay the
 *  default options, and a search box queries norm-analysis/search for
 *  operator-typed text or шифър prefixes - hits merge into the same
 *  dropdown marked 🔎. A browsed pick lands in `extra` so it keeps
 *  rendering as the selected option after the search box clears. */
function NormSelect({
  positionId,
  value,
  candidates,
  onPick,
  placeholder,
  onNewNorm,
  onEditNorm,
  onPickPrecedent,
  onBrowseHub,
}: {
  positionId: string;
  value: string;
  candidates: NormCandidate[];
  onPick: (jifwr: string) => void;
  placeholder: string;
  /** Norm authoring hub hooks - '＋' opens the create form, '✎' edits
   *  the picked norm. */
  onNewNorm?: () => void;
  onEditNorm?: (jifwr: string) => void;
  /** Анализи surfaced by the same search - picking one applies the
   *  observed recipe directly (the canon path, gated server-side). */
  onPickPrecedent?: (precedentId: string) => void;
  onBrowseHub?: () => void;
}) {
  const { t } = useTranslation();
  const [q, setQ] = useState('');
  const [debounced, setDebounced] = useState('');
  const [extra, setExtra] = useState<NormCandidate[]>([]);
  useEffect(() => {
    const h = setTimeout(() => setDebounced(q.trim()), 250);
    return () => clearTimeout(h);
  }, [q]);
  // The library search is ALWAYS whole-library: the book dropdown
  // scopes the browse list, never the search box.
  const search = useQuery({
    queryKey: ['boq-norm-search', positionId, debounced],
    queryFn: () => boqApi.searchNorms(positionId, debounced),
    enabled: debounced.length >= 2,
    staleTime: 60_000,
  });
  const hits = debounced.length >= 2 ? (search.data?.results ?? []) : [];
  const precHits = debounced.length >= 2 ? (search.data?.precedents ?? []) : [];
  const seen = new Set<string>();
  const options: { c: NormCandidate; searched: boolean }[] = [];
  for (const c of [...extra, ...candidates]) {
    if (!seen.has(c.jifwr)) {
      seen.add(c.jifwr);
      options.push({ c, searched: false });
    }
  }
  for (const c of hits) {
    if (!seen.has(c.jifwr)) {
      seen.add(c.jifwr);
      options.push({ c, searched: true });
    }
  }
  // A variant family with no qualifier named in the line is a question
  // the scorer cannot answer - but only once the family itself is
  // chosen: an irrelevant family parked mid-list used to dump its whole
  // variant tail ('как е захваната?' for мостов кофраж on a знаци
  // line). The optgroup 'уточни' tag stays as the passive hint.
  const qualifierAsk = options.find(
    (o) =>
      o.c.needs_qualifier &&
      (o.c.variants ?? []).some((v) => v.jifwr === value)
  )?.c;
  return (
    <div className="space-y-1">
      <div className="relative">
        <Search
          size={12}
          className="absolute left-2 top-1/2 -translate-y-1/2 text-content-tertiary pointer-events-none"
        />
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder={t('boq.norm_search_ph', {
            defaultValue: 'Търси шифър или норма в библиотеката…',
          })}
          className="w-full text-xs rounded-md border border-border-light bg-surface-elevated pl-6 pr-2 py-1 text-content-primary placeholder:text-content-tertiary"
        />
        {debounced.length >= 2 && search.isFetching && (
          <Loader2
            size={12}
            className="absolute right-2 top-1/2 -translate-y-1/2 animate-spin text-content-tertiary"
          />
        )}
      </div>
      {/* An active query must ANSWER visibly - results buried inside the
          closed select below read as 'search does nothing'. The select
          stays as the browse/pick face; this list is the search answer. */}
      {debounced.length >= 2 && (
        <div className="max-h-60 overflow-y-auto rounded-md border border-border-light bg-surface-elevated divide-y divide-border-light">
          {search.isFetching && hits.length === 0 ? (
            <div className="px-2 py-1.5 text-sm text-content-tertiary flex items-center gap-1.5">
              <Loader2 size={11} className="animate-spin" />
              {t('boq.norm_searching', { defaultValue: 'Търсене…' })}
            </div>
          ) : hits.length === 0 && precHits.length === 0 ? (
            <div className="px-2 py-1.5 text-sm italic text-content-tertiary">
              {t('boq.norm_search_none', {
                defaultValue: 'Нищо в библиотеката или анализите',
              })}
            </div>
          ) : (
            <>
              {hits.map((c) =>
                c.variants?.length ? (
                  c.variants.slice(0, _MAX_VARIANTS_SHOWN).map((v) => (
                    <button
                      key={v.jifwr}
                      type="button"
                      onClick={() => {
                        setExtra((xs) => [
                          c,
                          ...xs.filter((x) => x.jifwr !== c.jifwr),
                        ]);
                        setQ('');
                        setDebounced('');
                        onPick(v.jifwr);
                      }}
                      className="block w-full px-2 py-1 text-left text-sm text-content-primary hover:bg-surface-secondary"
                    >
                      {variantOptionLabel(v)}
                    </button>
                  ))
                ) : (
                  <button
                    key={c.jifwr}
                    type="button"
                    onClick={() => {
                      setExtra((xs) => [
                        c,
                        ...xs.filter((x) => x.jifwr !== c.jifwr),
                      ]);
                      setQ('');
                      setDebounced('');
                      onPick(c.jifwr);
                    }}
                    className="block w-full px-2 py-1 text-left text-sm text-content-primary hover:bg-surface-secondary"
                  >
                    {normOptionLabel(c, true)}
                  </button>
                ),
              )}
              {onPickPrecedent &&
                precHits.map((p) => (
                  <button
                    key={`prec:${p.id}`}
                    type="button"
                    onClick={() => {
                      setQ('');
                      setDebounced('');
                      onPickPrecedent(p.id);
                    }}
                    className="block w-full px-2 py-1 text-left text-sm text-content-primary hover:bg-surface-secondary"
                  >
                    {`🏛 ${p.name} [${p.unit}]` +
                      `${p.observed_rate ? ` · ${p.observed_rate}` : ''}` +
                      `${p.instance_count > 1 ? ` ×${p.instance_count}` : ''}` +
                      `${p.recipe_complete ? '' : ' ⚠ непълна'}` +
                      `${p.unit_compatible ? '' : ' ⚠ мярка'}` +
                      `${(p.spec_conflicts ?? []).length ? ' ⚠ спец' : ''}` +
                      `${p.supply_missing ? ' ⚠ без доставка' : ''}` +
                      `${p.machinery_missing ? ' ⚠ без механизация' : ''}`}
                  </button>
                ))}
            </>
          )}
        </div>
      )}
      <div className="flex items-center gap-1">
        <select
          value={value}
          onChange={(e) => {
            const j = e.target.value;
            // Precedent options ride the same dropdown under a prec:
            // prefix - the pick applies the observed recipe, not a шифър.
            if (j.startsWith('prec:')) {
              setQ('');
              setDebounced('');
              onPickPrecedent?.(j.slice(5));
              return;
            }
            const hit = hits.find(
              (h) =>
                h.jifwr === j ||
                (h.variants ?? []).some((v) => v.jifwr === j)
            );
            if (hit) {
              setExtra((xs) => [hit, ...xs.filter((x) => x.jifwr !== j)]);
              setQ('');
              setDebounced('');
            }
            onPick(j);
          }}
          className="flex-1 min-w-0 text-xs rounded-md border border-border-light bg-surface-elevated px-2 py-1.5 text-content-primary"
        >
          <option value="">{placeholder}</option>
          {options.map(({ c, searched }) =>
            c.variants?.length ? (
              <optgroup
                key={`fam:${c.jifwr}`}
                label={
                  `${c.family_head ?? c.name} — ` +
                  t('boq.norm_variants', {
                    defaultValue: '{{n}} варианта',
                    n: c.variants.length,
                  }) +
                  `${c.needs_qualifier ? ' · уточни' : ''}`
                }
              >
                {c.variants.slice(0, _MAX_VARIANTS_SHOWN).map((v) => (
                  <option key={v.jifwr} value={v.jifwr}>
                    {variantOptionLabel(v)}
                  </option>
                ))}
              </optgroup>
            ) : (
              <option key={c.jifwr} value={c.jifwr}>
                {normOptionLabel(c, searched)}
              </option>
            )
          )}
          {onPickPrecedent && precHits.length > 0 && (
            <optgroup
              label={t('boq.norm_search_analyses', {
                defaultValue: 'Анализи от оферти',
              })}
            >
              {precHits.map((p) => (
                <option key={`prec:${p.id}`} value={`prec:${p.id}`}>
                  {`🏛 ${p.name} [${p.unit}]` +
                    `${p.observed_rate ? ` · ${p.observed_rate}` : ''}` +
                    `${p.instance_count > 1 ? ` ×${p.instance_count}` : ''}` +
                    `${p.recipe_complete ? '' : ' ⚠ непълна'}` +
                    `${p.unit_compatible ? '' : ' ⚠ мярка'}` +
                    `${(p.spec_conflicts ?? []).length ? ' ⚠ спец' : ''}` +
                    `${p.supply_missing ? ' ⚠ без доставка' : ''}` +
                    `${p.machinery_missing ? ' ⚠ без механизация' : ''}`}
                </option>
              ))}
            </optgroup>
          )}
        </select>
        {onNewNorm && (
          <button
            type="button"
            title={t('boq.norm_new_btn', {
              defaultValue: 'Нова норма в библиотеката',
            })}
            onClick={onNewNorm}
            className="shrink-0 text-content-tertiary hover:text-oe-blue border border-border-light rounded px-1.5 py-1.5"
          >
            <Plus size={12} />
          </button>
        )}
        {onEditNorm && value && (
          <button
            type="button"
            title={t('boq.norm_edit_btn', {
              defaultValue: 'Редактирай избраната норма',
            })}
            onClick={() => onEditNorm(value)}
            className="shrink-0 text-content-tertiary hover:text-oe-blue border border-border-light rounded px-1.5 py-1.5"
          >
            <Pencil size={12} />
          </button>
        )}
        {onBrowseHub && (
          <button
            type="button"
            title={t('boq.norm_hub_btn', {
              defaultValue: 'Библиотека — книги, норми, анализи',
            })}
            onClick={onBrowseHub}
            className="shrink-0 text-content-tertiary hover:text-oe-blue border border-border-light rounded px-1.5 py-1.5"
          >
            <BookOpen size={12} />
          </button>
        )}
      </div>
      {qualifierAsk && (
        <div className="text-sm text-warning">
          {t('boq.norm_qualifier_q', {
            defaultValue: 'Как е захваната? Избери вариант',
          })}
          :{' '}
          {(qualifierAsk.variants ?? [])
            .slice(0, _MAX_VARIANTS_SHOWN)
            .map((v) => v.qualifier)
            .filter(Boolean)
            .join(' · ')}
          {(qualifierAsk.variants?.length ?? 0) > _MAX_VARIANTS_SHOWN
            ? ' …'
            : ''}
        </div>
      )}
    </div>
  );
}

/* ---- Norm library hub -------------------------------------------------
 * The browsable register: books on the left, the whole УСН library on
 * the right - free-text search over all 67k norms plus the observed
 * анализи, or a book listing paged 40 at a time. A row expands to its
 * recipe (resources + quantities from the catalog card) and applies
 * straight onto the line. Prices are never decided here - the recipe is
 * what carries, rates resolve downstream.
 */

function NormRecipePreview({
  jifwr,
  onApply,
  applying,
}: {
  jifwr: string;
  onApply: (jifwr: string) => void;
  applying: boolean;
}) {
  const { t } = useTranslation();
  const detail = useQuery({
    queryKey: ['boq-norm-detail', jifwr],
    queryFn: () => boqApi.getNorm(jifwr),
    staleTime: 60_000,
  });
  if (detail.isPending) {
    return (
      <div className="flex items-center gap-1.5 px-2 py-2 text-sm text-content-tertiary">
        <Loader2 size={11} className="animate-spin" />
        {t('boq.norm_loading', { defaultValue: 'Зареждане на нормата…' })}
      </div>
    );
  }
  if (detail.isError || !detail.data) {
    return (
      <div className="px-2 py-2 text-sm text-danger">
        {detail.error ? getErrorMessage(detail.error) : '—'}
      </div>
    );
  }
  const d = detail.data;
  return (
    <div className="px-2 py-1.5 space-y-1">
      <div className="text-xs text-content-tertiary">
        {`книга ${d.book_id}`}
        {d.edited ? ' · редактирана' : ''}
      </div>
      {d.resources.length === 0 ? (
        <div className="text-sm italic text-content-tertiary">
          {t('boq.norm_recipe_empty', {
            defaultValue: 'без състав — нормата е само регистрационен ред',
          })}
        </div>
      ) : (
        <table className="w-full text-sm">
          <tbody>
            {d.resources.map((r) => (
              <tr key={`${r.kod}|${r.group_id}|${r.ordinal}`}>
                <td className="py-0.5 pr-2 text-content-tertiary whitespace-nowrap">
                  {r.kod}
                </td>
                <td className="py-0.5 pr-2 text-content-primary">
                  {r.res_name}
                </td>
                <td className="py-0.5 text-right whitespace-nowrap text-content-secondary tabular-nums">
                  {r.qty}
                  {r.koef !== 1 ? ` ×${r.koef}` : ''} {r.res_unit}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="pt-1 flex justify-end">
        <button
          type="button"
          disabled={applying}
          onClick={() => onApply(jifwr)}
          className="text-sm rounded bg-oe-blue text-white px-2.5 py-1 disabled:opacity-50"
        >
          {t('boq.norm_hub_apply', { defaultValue: 'Приложи към позицията' })}
        </button>
      </div>
    </div>
  );
}

function NormHubDialog({
  open,
  positionId,
  lineDesc,
  lineUnit,
  books,
  onPickNorm,
  onPickPrecedent,
  onClose,
}: {
  open: boolean;
  positionId: string;
  lineDesc: string;
  lineUnit: string;
  books: NormBook[];
  /** Pick = apply this шифър to the line (same flow as the dropdown). */
  onPickNorm: (jifwr: string) => void;
  /** Pick = apply this observed analysis recipe directly. */
  onPickPrecedent: (precedentId: string) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const PAGE = 40;
  const [bookId, setBookId] = useState<number | null>(null);
  const [q, setQ] = useState('');
  const [debounced, setDebounced] = useState('');
  const [page, setPage] = useState(0);
  const [expanded, setExpanded] = useState<string | null>(null);
  // Drag-resize: either side edge pulls the centered dialog wider or
  // narrower (width grows/shrinks symmetrically, so the delta doubles to
  // track the pointer), and the books-column divider stretches the
  // truncated book names. Pointer capture on the handle itself keeps the
  // stream alive when the cursor overshoots the thin strip - the old
  // document-mousemove path dropped the drag the moment a drag left the
  // handle.
  const [width, setWidth] = useState<number | null>(null);
  const [bookW, setBookW] = useState(224);
  const startDrag = (
    e: ReactPointerEvent<HTMLElement>,
    kind: 'modal-l' | 'modal-r' | 'books',
  ) => {
    e.preventDefault();
    const el = e.currentTarget as HTMLElement;
    try {
      el.setPointerCapture(e.pointerId);
    } catch {
      /* capture is a best-effort nicety */
    }
    const dialog = el.closest('[data-norm-hub]');
    const start = {
      x: e.clientX,
      modalW: dialog instanceof HTMLElement ? dialog.offsetWidth : 0,
      bookW,
    };
    const onMove = (ev: PointerEvent) => {
      if (kind === 'books') {
        setBookW(
          Math.min(560, Math.max(160, start.bookW + (ev.clientX - start.x))),
        );
        return;
      }
      const delta =
        kind === 'modal-l' ? start.x - ev.clientX : ev.clientX - start.x;
      const next = Math.min(
        window.innerWidth * 0.98,
        Math.max(680, start.modalW + 2 * delta),
      );
      setWidth(next);
    };
    const onUp = () => {
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      el.removeEventListener('pointercancel', onUp);
    };
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
  };
  useEffect(() => {
    const h = setTimeout(() => setDebounced(q.trim()), 250);
    return () => clearTimeout(h);
  }, [q]);
  useEffect(() => {
    if (open) {
      // Библиотека opens already answering the line: the search field is
      // seeded with the KCC work clause - the ', вкл. всички свързани
      // разходи' wrap-up tail is boilerplate the strict-AND search would
      // only ever fail on. (debounced is set directly - the 250ms
      // debounce effect would trim to the same value anyway, so this
      // fires one fetch, not two).
      const seed = (lineDesc
        .split(/[,;.]\s*(?:вкл\.?|включително|всички\s+свързани)/i)[0] ?? '')
        .trim();
      setQ(seed || lineDesc);
      setDebounced((seed || lineDesc).trim());
      setPage(0);
      setExpanded(null);
      return;
    }
    setQ('');
    setDebounced('');
    setPage(0);
    setExpanded(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const searching = debounced.length >= 2;
  const browse = useQuery({
    queryKey: ['boq-norm-browse', positionId, bookId, page],
    queryFn: () =>
      boqApi.browseNorms(positionId, {
        books: bookId != null ? [bookId] : undefined,
        limit: PAGE,
        offset: page * PAGE,
      }),
    enabled: open && bookId != null && !searching,
    staleTime: 60_000,
  });
  const search = useQuery({
    queryKey: ['boq-norm-hubsearch', positionId, debounced],
    queryFn: () => boqApi.browseNorms(positionId, { q: debounced, limit: PAGE }),
    enabled: open && searching,
    staleTime: 60_000,
  });

  if (!open) return null;
  const norms = searching
    ? (search.data?.results ?? [])
    : (browse.data?.results ?? []);
  const precs = searching ? (search.data?.precedents ?? []) : [];
  const loading = searching ? search.isFetching : browse.isFetching;
  const hasMore = !searching && norms.length === PAGE;

  return createPortal(
    <div className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4">
      <div
        data-norm-hub
        style={width != null ? { width } : undefined}
        className="relative w-[92vw] min-w-[680px] max-w-[98vw] max-h-[85vh] flex flex-col rounded-lg border border-border bg-surface-primary shadow-xl overflow-hidden"
      >
        <div
          onPointerDown={(e) => startDrag(e, 'modal-l')}
          title={t('boq.norm_hub_resize', { defaultValue: 'Влачи за ширина' })}
          className="absolute inset-y-0 left-0 z-20 w-2 cursor-ew-resize touch-none hover:bg-oe-blue/25 active:bg-oe-blue/40"
        />
        <div
          onPointerDown={(e) => startDrag(e, 'modal-r')}
          title={t('boq.norm_hub_resize', { defaultValue: 'Влачи за ширина' })}
          className="absolute inset-y-0 right-0 z-20 w-2 cursor-ew-resize touch-none hover:bg-oe-blue/25 active:bg-oe-blue/40"
        />
        <div className="flex items-start gap-2 px-4 py-3 border-b border-border-light">
          <div className="flex-1 min-w-0">
            <div className="text-sm font-semibold text-content-primary">
              {t('boq.norm_hub_title', {
                defaultValue: 'Библиотека — норми и анализи',
              })}
            </div>
            <div className="text-sm text-content-tertiary truncate">
              {lineDesc}
              {lineUnit ? ` [${lineUnit}]` : ''}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-content-tertiary hover:text-content-primary"
          >
            <X size={16} />
          </button>
        </div>

        <div className="flex flex-1 min-h-0">
          {/* Books - the УСН/ТНС/РЦЗ catalog tree */}
          <div
            style={{ width: bookW }}
            className="shrink-0 border-r border-border-light overflow-y-auto py-1"
          >
            <div className="px-3 pb-1 text-xs uppercase tracking-wide text-content-tertiary">
              {t('boq.norm_hub_books', { defaultValue: 'Книги' })}
            </div>
            {books.map((b) => (
              <button
                key={b.book_id}
                type="button"
                onClick={() => {
                  setBookId(b.book_id);
                  setPage(0);
                  setExpanded(null);
                  setQ('');
                  setDebounced('');
                }}
                className={`block w-full px-3 py-1 text-left text-sm truncate ${
                  bookId === b.book_id && !searching
                    ? 'bg-surface-elevated text-content-primary font-medium'
                    : 'text-content-secondary hover:bg-surface-elevated'
                }`}
                title={b.name}
              >
                {b.name}
              </button>
            ))}
          </div>

          {/* Books/results splitter — drag to read full book names. */}
          <div
            onPointerDown={(e) => startDrag(e, 'books')}
            className="w-1.5 shrink-0 cursor-col-resize touch-none hover:bg-oe-blue/25 active:bg-oe-blue/40"
          />

          {/* Results */}
          <div className="flex-1 min-w-0 flex flex-col">
            <div className="px-3 pt-2 pb-1">
              <div className="relative">
                <Search
                  size={12}
                  className="absolute left-2 top-1/2 -translate-y-1/2 text-content-tertiary pointer-events-none"
                />
                <input
                  value={q}
                  onChange={(e) => {
                    setQ(e.target.value);
                    setExpanded(null);
                  }}
                  placeholder={t('boq.norm_hub_search_ph', {
                    defaultValue:
                      'Търси навсякъде — шифър, норма, анализ от оферта…',
                  })}
                  className="w-full text-xs rounded-md border border-border-light bg-surface-elevated pl-6 pr-2 py-1.5 text-content-primary placeholder:text-content-tertiary"
                />
                {loading && (
                  <Loader2
                    size={12}
                    className="absolute right-2 top-1/2 -translate-y-1/2 animate-spin text-content-tertiary"
                  />
                )}
              </div>
            </div>
            <div className="flex-1 overflow-y-auto px-3 pb-2">
              {!searching && bookId == null && (
                <div className="py-6 text-center text-sm text-content-tertiary italic">
                  {t('boq.norm_hub_pick_book', {
                    defaultValue: 'Избери книга или напиши за търсене',
                  })}
                </div>
              )}
              {!loading && !searching && bookId != null && norms.length === 0 && (
                <div className="py-6 text-center text-sm text-content-tertiary italic">
                  {t('boq.norm_hub_empty', { defaultValue: 'Книгата е празна' })}
                </div>
              )}
              {!loading && searching && norms.length === 0 && precs.length === 0 && (
                <div className="py-6 text-center text-sm text-content-tertiary italic">
                  {t('boq.norm_search_none', {
                    defaultValue: 'Нищо в библиотеката или анализите',
                  })}
                </div>
              )}
              {norms.map((c) => {
                const isOpen = expanded === c.jifwr;
                return (
                  <div
                    key={c.jifwr}
                    className="border-b border-border-light"
                  >
                    <button
                      type="button"
                      onClick={() => setExpanded(isOpen ? null : c.jifwr)}
                      className="flex w-full items-baseline gap-2 py-1.5 text-left text-sm"
                    >
                      <span className="shrink-0 font-medium text-oe-blue tabular-nums">
                        {c.jifwr}
                      </span>
                      <span
                        className="flex-1 min-w-0 truncate text-content-primary"
                        title={`${c.jifwr} — ${c.name} [${c.unit ?? ''}]`}
                      >
                        {c.name}
                      </span>
                      <span className="shrink-0 text-content-tertiary">
                        {c.unit}
                        {c.score != null ? ` · ${Math.round(c.score * 100)}%` : ''}
                        {c.unit_compatible ? '' : ' · ⚠ мярка'}
                      </span>
                    </button>
                    {isOpen && (
                      <div className="pb-1">
                        <NormRecipePreview
                          jifwr={c.jifwr}
                          applying={false}
                          onApply={(j) => {
                            onPickNorm(j);
                            onClose();
                          }}
                        />
                      </div>
                    )}
                  </div>
                );
              })}
              {precs.map((p) => (
                <div
                  key={`prec:${p.id}`}
                  className="flex items-baseline gap-2 py-1.5 border-b border-border-light"
                >
                  <span
                    className="flex-1 min-w-0 truncate text-sm text-content-primary"
                    title={`${p.name} [${p.unit ?? ''}]${p.observed_rate ? ` · ${p.observed_rate}` : ''}`}
                  >
                    {`🏛 ${p.name} [${p.unit}]` +
                      `${p.observed_rate ? ` · ${p.observed_rate}` : ''}` +
                      `${p.instance_count > 1 ? ` ×${p.instance_count}` : ''}` +
                      `${p.recipe_complete ? '' : ' ⚠ непълна'}` +
                      `${p.unit_compatible ? '' : ' ⚠ мярка'}` +
                      `${(p.spec_conflicts ?? []).length ? ' ⚠ спец' : ''}` +
                      `${p.supply_missing ? ' ⚠ без доставка' : ''}` +
                      `${p.machinery_missing ? ' ⚠ без механизация' : ''}`}
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      onPickPrecedent(p.id);
                      onClose();
                    }}
                    className="shrink-0 text-sm rounded bg-oe-blue text-white px-2 py-0.5"
                  >
                    {t('boq.norm_hub_apply', {
                      defaultValue: 'Приложи към позицията',
                    })}
                  </button>
                </div>
              ))}
            </div>
            {!searching && bookId != null && (
              <div className="flex items-center gap-2 px-3 py-1.5 border-t border-border-light">
                <button
                  type="button"
                  disabled={page === 0}
                  onClick={() => {
                    setPage((p) => Math.max(0, p - 1));
                    setExpanded(null);
                  }}
                  className="text-sm rounded border border-border-light px-2 py-0.5 text-content-secondary disabled:opacity-40"
                >
                  ←
                </button>
                <span className="text-xs text-content-tertiary tabular-nums">
                  {page + 1}
                </span>
                <button
                  type="button"
                  disabled={!hasMore}
                  onClick={() => {
                    setPage((p) => p + 1);
                    setExpanded(null);
                  }}
                  className="text-sm rounded border border-border-light px-2 py-0.5 text-content-secondary disabled:opacity-40"
                >
                  →
                </button>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}

/* ---- Norm authoring hub ----------------------------------------------
 * 'Нова норма' / 'редактирай' modal: the operator writes a real
 * oe_norm_task + recipe rows; the hub allocates the book's next шифър
 * itself (codes are never free-typed), the row lands recallable by the
 * scorer immediately, and origin='operator' makes it survive library
 * reloads. Library norms are editable but not deletable - they are
 * source evidence.
 */

type RecipeDraftRow = {
  key: number;
  mode: 'pick' | 'custom';
  pick: NormResourceRef | null;
  pickQ: string;
  customName: string;
  customUnit: string;
  customGroup: number;
  qty: string;
  koef: string;
};

const RES_GROUP_LABELS: Record<number, string> = {
  0: 'Труд',
  1: 'Материали',
  2: 'Механизация',
};

let _draftKey = 1;

function emptyDraftRow(): RecipeDraftRow {
  return {
    key: _draftKey++,
    mode: 'pick',
    pick: null,
    pickQ: '',
    customName: '',
    customUnit: '',
    customGroup: 1,
    qty: '',
    koef: '1',
  };
}

/** Debounced oe_norm_res picker for one recipe row. The picked chip's
 *  ✎ opens the shared card's fields (name/unit/price) - an edit lands
 *  on the resource itself, so every norm using it sees it at once. */
function ResourcePickInput({
  row,
  onChange,
}: {
  row: RecipeDraftRow;
  onChange: (r: RecipeDraftRow) => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [debounced, setDebounced] = useState('');
  const [editCard, setEditCard] = useState(false);
  const [cardName, setCardName] = useState('');
  const [cardUnit, setCardUnit] = useState('');
  const [cardPrice, setCardPrice] = useState('');
  const [cardErr, setCardErr] = useState<string | null>(null);
  useEffect(() => {
    const h = setTimeout(() => setDebounced(row.pickQ.trim()), 250);
    return () => clearTimeout(h);
  }, [row.pickQ]);
  const search = useQuery({
    queryKey: ['boq-norm-res', debounced],
    queryFn: () => boqApi.searchNormResources(debounced),
    enabled: debounced.length >= 2,
    staleTime: 60_000,
  });
  const cardMutation = useMutation({
    mutationFn: () => {
      const p = row.pick!;
      const priceTrim = cardPrice.trim();
      return boqApi.updateNormResource(p.kod, p.group_id, {
        name: cardName.trim() || undefined,
        unit: cardUnit.trim() || undefined,
        ...(priceTrim === ''
          ? { clear_price: p.price != null }
          : { price: parseFloat(priceTrim) || 0, price_currency: 'EUR' }),
      });
    },
    onSuccess: (d) => {
      queryClient.invalidateQueries({ queryKey: ['boq-norm-analysis'] });
      queryClient.invalidateQueries({ queryKey: ['boq-norm-res'] });
      queryClient.invalidateQueries({ queryKey: ['boq-norm-detail'] });
      onChange({
        ...row,
        pick: {
          ...row.pick!,
          name: d.name,
          unit: d.unit,
          price: d.price,
          price_currency: d.price_currency,
        },
      });
      setEditCard(false);
    },
    onError: (e) => setCardErr(getErrorMessage(e)),
  });
  const hits = debounced.length >= 2 ? (search.data?.resources ?? []) : [];
  if (row.pick) {
    return (
      <div className="space-y-1">
        <div className="flex items-center gap-1 text-xs">
          <span className="inline-block w-2 h-2 rounded-full bg-teal-500" />
          <span className="flex-1 truncate" title={row.pick.name}>
            <b>{row.pick.kod}</b> {row.pick.name} [{row.pick.unit}]
            {row.pick.price != null && (
              <span className="text-content-tertiary">
                {' · '}{row.pick.price} {row.pick.price_currency ?? 'EUR'}
              </span>
            )}
          </span>
          <button
            type="button"
            title={t('boq.norm_res_edit', {
              defaultValue: 'редактирай ресурса (обща карта)',
            })}
            onClick={() => {
              setCardName(row.pick!.name);
              setCardUnit(row.pick!.unit);
              setCardPrice(row.pick!.price != null ? String(row.pick!.price) : '');
              setCardErr(null);
              setEditCard((v) => !v);
            }}
            className="text-content-tertiary hover:text-oe-blue"
          >
            <Pencil size={11} />
          </button>
          <button
            type="button"
            className="text-content-tertiary hover:text-danger"
            onClick={() => onChange({ ...row, pick: null, pickQ: '' })}
          >
            <X size={12} />
          </button>
        </div>
        {editCard && (
          <div className="rounded border border-border-light bg-surface-elevated p-1.5 space-y-1">
            <input
              value={cardName}
              onChange={(e) => setCardName(e.target.value)}
              placeholder="име на ресурса"
              className="w-full text-xs rounded border border-border-light bg-surface-primary px-2 py-1"
            />
            <div className="flex gap-1">
              <input
                value={cardUnit}
                onChange={(e) => setCardUnit(e.target.value)}
                placeholder="мярка"
                className="w-16 text-xs rounded border border-border-light bg-surface-primary px-1.5 py-1"
              />
              <input
                value={cardPrice}
                onChange={(e) => setCardPrice(e.target.value)}
                placeholder="ед. цена (празно = махни)"
                className="flex-1 text-xs rounded border border-border-light bg-surface-primary px-2 py-1 text-right"
              />
              <button
                type="button"
                disabled={cardMutation.isPending || !cardName.trim()}
                onClick={() => cardMutation.mutate()}
                className="text-sm rounded bg-oe-blue text-white px-2 py-1 disabled:opacity-50"
              >
                {cardMutation.isPending
                  ? '…'
                  : t('common.save', { defaultValue: 'Запази' })}
              </button>
            </div>
            <div className="text-xs text-content-tertiary">
              {t('boq.norm_res_shared_note', {
                defaultValue:
                  'Картата е обща - промяната важи за всички норми, които я ползват.',
              })}
            </div>
            {cardErr && <div className="text-sm text-danger">{cardErr}</div>}
          </div>
        )}
      </div>
    );
  }
  return (
    <div className="relative">
      <input
        value={row.pickQ}
        onChange={(e) => onChange({ ...row, pickQ: e.target.value })}
        placeholder="ресурс — име или код…"
        className="w-full text-xs rounded border border-border-light bg-surface-elevated px-2 py-1"
      />
      {hits.length > 0 && (
        <div className="absolute z-20 left-0 right-0 top-full mt-0.5 max-h-48 overflow-y-auto rounded border border-border bg-surface-primary shadow-lg">
          {hits.map((h) => (
            <button
              type="button"
              key={`${h.kod}|${h.group_id}`}
              className="w-full text-left text-xs px-2 py-1 hover:bg-surface-elevated"
              onClick={() => onChange({ ...row, pick: h })}
            >
              <span className="text-content-tertiary">
                {RES_GROUP_LABELS[h.group_id] ?? h.kind} ·
              </span>{' '}
              <b>{h.kod}</b> {h.name} [{h.unit}]
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function NormEditorModal({
  open,
  lineDesc,
  lineUnit,
  books,
  editJifwr,
  defaultBookId,
  onClose,
  onSaved,
  onDeleted,
}: {
  open: boolean;
  lineDesc: string;
  lineUnit: string;
  books: NormBook[];
  /** Edit mode when set; create mode otherwise. */
  editJifwr?: string;
  defaultBookId?: number;
  onClose: () => void;
  onSaved: (d: NormDetail) => void;
  onDeleted: (jifwr: string) => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const editing = !!editJifwr;
  const [bookId, setBookId] = useState<number>(defaultBookId ?? 0);
  const [name, setName] = useState('');
  const [unit, setUnit] = useState('');
  const [rows, setRows] = useState<RecipeDraftRow[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [confirmDel, setConfirmDel] = useState(false);
  const [hydrated, setHydrated] = useState(false);

  const detail = useQuery({
    queryKey: ['boq-norm-detail', editJifwr],
    queryFn: () => boqApi.getNorm(editJifwr!),
    enabled: open && editing,
  });

  // Hydrate drafts once per open (create seeds from the line; edit seeds
  // from the stored norm).
  useEffect(() => {
    if (!open) {
      setHydrated(false);
      setErr(null);
      setConfirmDel(false);
      return;
    }
    if (hydrated) return;
    if (!editing) {
      setBookId(defaultBookId ?? books[0]?.book_id ?? 0);
      setName(lineDesc);
      setUnit(lineUnit);
      setRows([emptyDraftRow()]);
      setHydrated(true);
    } else if (detail.data) {
      setBookId(detail.data.book_id);
      setName(detail.data.name);
      setUnit(detail.data.unit);
      setRows(
        detail.data.resources.map((r) => ({
          key: _draftKey++,
          mode: 'pick' as const,
          pick: {
            kod: r.kod ?? '',
            group_id: r.group_id ?? 0,
            kind: r.kind ?? '',
            name: r.res_name ?? '',
            unit: r.res_unit ?? '',
            price: r.res_price ?? null,
            price_currency: r.res_price_currency ?? null,
          },
          pickQ: '',
          customName: '',
          customUnit: '',
          customGroup: 1,
          qty: String(r.qty ?? ''),
          koef: String(r.koef ?? '1'),
        })),
      );
      setHydrated(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, hydrated, editing, detail.data]);

  const saveMutation = useMutation({
    mutationFn: () => {
      const resources: NormRecipeRow[] = rows
        .filter((r) => r.mode === 'pick' ? r.pick : r.customName.trim())
        .map((r) =>
          r.mode === 'pick'
            ? {
                kod: r.pick!.kod,
                group_id: r.pick!.group_id,
                qty: parseFloat(r.qty) || 0,
                koef: parseFloat(r.koef) || 1,
              }
            : {
                custom: {
                  name: r.customName.trim(),
                  unit: r.customUnit.trim(),
                  group_id: r.customGroup,
                },
                qty: parseFloat(r.qty) || 0,
                koef: parseFloat(r.koef) || 1,
              },
        );
      return editing
        ? boqApi.updateNorm(editJifwr!, { name, unit, resources })
        : boqApi.createNorm({ book_id: bookId, name, unit, resources });
    },
    onSuccess: (d) => {
      queryClient.invalidateQueries({ queryKey: ['boq-norm-analysis'] });
      queryClient.invalidateQueries({ queryKey: ['boq-norm-search'] });
      queryClient.invalidateQueries({ queryKey: ['boq-norm-detail'] });
      onSaved(d);
    },
    onError: (e) => setErr(getErrorMessage(e)),
  });

  const deleteMutation = useMutation({
    mutationFn: () => boqApi.deleteNorm(editJifwr!),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['boq-norm-analysis'] });
      queryClient.invalidateQueries({ queryKey: ['boq-norm-search'] });
      if (editJifwr) onDeleted(editJifwr);
    },
    onError: (e) => setErr(getErrorMessage(e)),
  });

  if (!open) return null;
  const operatorNorm = detail.data?.origin === 'operator';
  return createPortal(
    <div className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4">
      <div className="w-full max-w-2xl max-h-[85vh] overflow-y-auto rounded-lg border border-border bg-surface-primary shadow-xl">
        <div className="flex items-start gap-2 px-4 py-3 border-b border-border-light">
          <div className="flex-1 min-w-0">
            <div className="text-sm font-semibold text-content-primary">
              {editing
                ? t('boq.norm_edit_title', {
                    defaultValue: 'Редакция на норма {{j}}',
                    j: editJifwr,
                  })
                : t('boq.norm_new_title', { defaultValue: 'Нова норма' })}
            </div>
            <div className="text-sm text-content-tertiary truncate">
              {lineDesc}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-content-tertiary hover:text-content-primary"
          >
            <X size={16} />
          </button>
        </div>

        <div className="px-4 py-3 space-y-3">
          {/* Edit mode: the form must never render blank while the norm
              detail is in flight - an unhydrated empty form looks like
              data loss. */}
          {editing && !hydrated && !detail.isError ? (
            <div className="flex items-center justify-center gap-2 py-8 text-xs text-content-tertiary">
              <Loader2 size={14} className="animate-spin" />
              {t('boq.norm_loading', { defaultValue: 'Зареждане на нормата…' })}
            </div>
          ) : editing && detail.isError ? (
            <div className="py-4 text-xs text-danger">
              {getErrorMessage(detail.error)}
            </div>
          ) : (
          <>
          <div className="grid grid-cols-[1fr_7rem] gap-2">
            <div>
              <label className="text-xs uppercase tracking-wide text-content-tertiary">
                {t('boq.norm_book', { defaultValue: 'Книга' })}
              </label>
              <select
                value={bookId}
                disabled={editing}
                onChange={(e) => setBookId(Number(e.target.value))}
                className="w-full text-xs rounded border border-border-light bg-surface-elevated px-2 py-1.5 text-content-primary disabled:opacity-60"
              >
                {books.map((b) => (
                  <option key={b.book_id} value={b.book_id}>
                    {b.name}
                  </option>
                ))}
              </select>
              {!editing && (
                <div className="text-xs text-content-tertiary mt-0.5">
                  {t('boq.norm_jifwr_auto', {
                    defaultValue:
                      'Шифърът се заделя автоматично - следващият номер в книгата.',
                  })}
                </div>
              )}
            </div>
            <div>
              <label className="text-xs uppercase tracking-wide text-content-tertiary">
                {t('boq.norm_unit', { defaultValue: 'Мярка' })}
              </label>
              <input
                value={unit}
                onChange={(e) => setUnit(e.target.value)}
                className="w-full text-xs rounded border border-border-light bg-surface-elevated px-2 py-1.5 text-content-primary"
              />
            </div>
          </div>

          <div>
            <label className="text-xs uppercase tracking-wide text-content-tertiary">
              {t('boq.norm_name', { defaultValue: 'Наименование' })}
            </label>
            <textarea
              value={name}
              onChange={(e) => setName(e.target.value)}
              rows={2}
              className="w-full text-xs rounded border border-border-light bg-surface-elevated px-2 py-1.5 text-content-primary"
            />
          </div>

          <div>
            <div className="flex items-center justify-between mb-1">
              <label className="text-xs uppercase tracking-wide text-content-tertiary">
                {t('boq.norm_recipe', {
                  defaultValue: 'Разходни норми',
                })}
              </label>
              <button
                type="button"
                onClick={() => setRows((rs) => [...rs, emptyDraftRow()])}
                className="text-sm text-oe-blue flex items-center gap-0.5"
              >
                <Plus size={11} />
                {t('boq.norm_add_row', { defaultValue: 'ред' })}
              </button>
            </div>
            <div className="space-y-1.5">
              {rows.map((r) => (
                <div
                  key={r.key}
                  className="grid grid-cols-[1fr_4.5rem_4.5rem_1.4rem] gap-1.5 items-start"
                >
                  {r.mode === 'pick' ? (
                    <ResourcePickInput
                      row={r}
                      onChange={(nr) =>
                        setRows((rs) =>
                          rs.map((x) => (x.key === r.key ? nr : x)),
                        )
                      }
                    />
                  ) : (
                    <div className="flex gap-1">
                      <select
                        value={r.customGroup}
                        onChange={(e) =>
                          setRows((rs) =>
                            rs.map((x) =>
                              x.key === r.key
                                ? { ...x, customGroup: Number(e.target.value) }
                                : x,
                            ),
                          )
                        }
                        className="text-xs rounded border border-border-light bg-surface-elevated px-1 py-1"
                        title="вид ресурс"
                      >
                        {Object.entries(RES_GROUP_LABELS).map(([g, l]) => (
                          <option key={g} value={g}>
                            {l}
                          </option>
                        ))}
                      </select>
                      <input
                        value={r.customName}
                        onChange={(e) =>
                          setRows((rs) =>
                            rs.map((x) =>
                              x.key === r.key
                                ? { ...x, customName: e.target.value }
                                : x,
                            ),
                          )
                        }
                        placeholder="нов ресурс — име"
                        className="flex-1 text-xs rounded border border-border-light bg-surface-elevated px-2 py-1"
                      />
                      <input
                        value={r.customUnit}
                        onChange={(e) =>
                          setRows((rs) =>
                            rs.map((x) =>
                              x.key === r.key
                                ? { ...x, customUnit: e.target.value }
                                : x,
                            ),
                          )
                        }
                        placeholder="мярка"
                        className="w-14 text-xs rounded border border-border-light bg-surface-elevated px-1 py-1"
                      />
                    </div>
                  )}
                  <input
                    value={r.qty}
                    onChange={(e) =>
                      setRows((rs) =>
                        rs.map((x) =>
                          x.key === r.key ? { ...x, qty: e.target.value } : x,
                        ),
                      )
                    }
                    placeholder="кол-во"
                    className="text-xs rounded border border-border-light bg-surface-elevated px-2 py-1 text-right"
                  />
                  <input
                    value={r.koef}
                    onChange={(e) =>
                      setRows((rs) =>
                        rs.map((x) =>
                          x.key === r.key ? { ...x, koef: e.target.value } : x,
                        ),
                      )
                    }
                    placeholder="коеф."
                    className="text-xs rounded border border-border-light bg-surface-elevated px-2 py-1 text-right"
                  />
                  <div className="flex items-center gap-0.5">
                    <button
                      type="button"
                      title={t('boq.norm_row_remove', {
                        defaultValue: 'махни реда',
                      })}
                      onClick={() =>
                        setRows((rs) => rs.filter((x) => x.key !== r.key))
                      }
                      className="text-content-tertiary hover:text-danger"
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                  <div className="col-span-4 -mt-1 pl-0.5">
                    <button
                      type="button"
                      onClick={() =>
                        setRows((rs) =>
                          rs.map((x) =>
                            x.key === r.key
                              ? {
                                  ...x,
                                  mode:
                                    x.mode === 'pick' ? 'custom' : 'pick',
                                  // pick→custom carries the resource's
                                  // fields into the boxes so an existing
                                  // row becomes editable, not blanked.
                                  customName:
                                    x.mode === 'pick'
                                      ? (x.pick?.name ?? '')
                                      : x.customName,
                                  customUnit:
                                    x.mode === 'pick'
                                      ? (x.pick?.unit ?? '')
                                      : x.customUnit,
                                  customGroup:
                                    x.mode === 'pick'
                                      ? (x.pick?.group_id ?? 1)
                                      : x.customGroup,
                                }
                              : x,
                          ),
                        )
                      }
                      className="text-xs text-content-tertiary hover:text-oe-blue"
                    >
                      {r.mode === 'pick'
                        ? t('boq.norm_row_custom', {
                            defaultValue: '→ нов ресурс (не е в каталога)',
                          })
                        : t('boq.norm_row_pick', {
                            defaultValue: '→ избери от каталога',
                          })}
                    </button>
                  </div>
                </div>
              ))}
              {rows.length === 0 && (
                <div className="text-sm text-content-tertiary italic">
                  {t('boq.norm_recipe_empty', {
                    defaultValue: 'без състав — нормата е само регистрационен ред',
                  })}
                </div>
              )}
            </div>
          </div>

          </>
          )}
          {err && <div className="text-xs text-danger">{err}</div>}
        </div>

        <div className="flex items-center gap-2 px-4 py-3 border-t border-border-light">
          {editing && operatorNorm && (
            <button
              type="button"
              disabled={deleteMutation.isPending}
              onClick={() =>
                confirmDel
                  ? deleteMutation.mutate()
                  : setConfirmDel(true)
              }
              className="text-xs text-danger border border-danger/40 rounded px-2 py-1.5"
            >
              {confirmDel
                ? t('boq.norm_delete_confirm', {
                    defaultValue: 'Сигурно? Изтрий {{j}}',
                    j: editJifwr,
                  })
                : t('boq.norm_delete', { defaultValue: 'Изтрий нормата' })}
            </button>
          )}
          <div className="flex-1" />
          <button
            type="button"
            onClick={onClose}
            className="text-xs rounded border border-border-light px-3 py-1.5 text-content-secondary"
          >
            {t('common.cancel', { defaultValue: 'Отказ' })}
          </button>
          <button
            type="button"
            disabled={
              saveMutation.isPending ||
              name.trim().length < 3 ||
              !unit.trim() ||
              (!editing && !bookId)
            }
            onClick={() => saveMutation.mutate()}
            className="text-xs rounded bg-oe-blue text-white px-3 py-1.5 disabled:opacity-50 flex items-center gap-1"
          >
            {saveMutation.isPending && (
              <Loader2 size={12} className="animate-spin" />
            )}
            {editing
              ? t('boq.norm_save', { defaultValue: 'Запази' })
              : t('boq.norm_create', { defaultValue: 'Създай нормата' })}
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}

export function NormDeriveSection({
  positionId,
  onApplied,
  onNextUnnormed,
  foreignSplit = false,
}: {
  positionId: string;
  onApplied: () => void;
  onNextUnnormed?: () => void;
  /** True when the position's applied split is NOT this tool's explosion
   *  (an observed анализ or a manual split). The drawer then shows the
   *  stored rows under the tool and the grid below stays hidden until
   *  the operator picks a шифър themselves - an unprompted candidate
   *  preview next to a different applied split reads as two competing
   *  analyses. */
  foreignSplit?: boolean;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  // The operator's шифър pick; null asks the server for its best
  // unit-compatible candidate.
  const [jifwr, setJifwr] = useState<string | null>(null);
  // Compound (';'-separated) lines take one шифър per work element;
  // keys are element indexes, '' means that element is not allocated.
  const [elemPicks, setElemPicks] = useState<Record<number, string>>({});
  const [rates, setRates] = useState<Record<string, string>>({});
  // Which corpus card a hint-filled rate came from - travels back on apply
  // so the learned operator pick keeps its provenance.
  const [cardCodes, setCardCodes] = useState<Record<string, string>>({});
  const [setUnitRate, setSetUnitRate] = useState(false);
  // Приведени анализни цени — first gate (the checkbox). The second gate
  // is the apply click itself: both flags ride the request, the backend
  // 422s on one without the other. Scaling touches THIS row's recipe
  // only - количества and every ДРТ/ДРМ/ТСР/печалба % stay byte-identical;
  // the norm library and price corpus are never written.
  const [scaleToKcc, setScaleToKcc] = useState(false);
  const [applyError, setApplyError] = useState<string | null>(null);
  const [normDivergence, setNormDivergence] = useState<PrecedentDivergenceDetail | null>(null);
  const [applyNotice, setApplyNotice] = useState<string | null>(null);
  // The delivered object a доставка line prices on top of the recipe:
  // operator's picked card, or the recorded decision to price it elsewhere.
  const [supplyPick, setSupplyPick] = useState<{
    rate: string;
    card_code?: string;
    description?: string;
    unit?: string;
    quantity?: string;
  } | null>(null);
  const [supplySkipped, setSupplySkipped] = useState(true);
  const [supplyQty, setSupplyQty] = useState<string>('');
  // Показатели - the bill-level СЕК project parameters (flat часова
  // ставка + ТСР/ДРТ/ДРМ/печалба %) that drive the legal unit-price
  // formula. Bill-scoped: editing here re-derives every position's sheet.
  const [paramsDraft, setParamsDraft] = useState<NormParams | null>(null);
  // Norm authoring hub: open = the modal; jifwr set = edit mode;
  // applyTo = which element pick a newly created norm lands on
  // (null = the single-line select).
  const [normEditor, setNormEditor] = useState<{
    open: boolean;
    jifwr?: string;
    applyTo: number | null;
  }>({ open: false, applyTo: null });

  // The browsable library hub (📖 button on the pick row): books on the
  // left, whole-library + анализи search on the right, recipe preview,
  // pick applies straight to the line (or the element slot it opened
  // from).
  const [hub, setHub] = useState<{
    open: boolean;
    applyTo: number | null;
  }>({ open: false, applyTo: null });

  // Compound query param: a sparse positional join 'a,,c' keeps element
  // alignment server-side; null until the allocation is known.
  const pickedIdx = Object.keys(elemPicks).map(Number);
  const compoundParam = pickedIdx.length
    ? Array.from(
        { length: Math.max(...pickedIdx) + 1 },
        (_, i) => elemPicks[i] ?? '',
      ).join(',')
    : null;
  const jifwrParam = compoundParam ?? jifwr;
  // The entries area (grid + показатели + СЕК + apply) renders when there
  // is a norm this tool actually owns: the stored/applied шифър, or one
  // the operator picked this session. A foreign split keeps the tool but
  // suppresses the auto-preview - its truth is the stored table below.
  const explicitPick = jifwr !== null || pickedIdx.length > 0;

  const { data, isLoading, error } = useQuery({
    queryKey: ['boq-norm-analysis', positionId, jifwrParam ?? 'auto'],
    queryFn: () => boqApi.getNormAnalysis(positionId, jifwrParam || null),
    enabled: !!positionId,
  });

  const elements = data?.elements ?? [];
  const compound = elements.length > 1;
  // Seed the picks from the server's suggested allocation once - after
  // that the operator's choices own the slots (incl. deliberate empties).
  const serverPicks = data?.jifwrs;
  useEffect(() => {
    if (compound && serverPicks && pickedIdx.length === 0) {
      setElemPicks(
        Object.fromEntries(serverPicks.map((j, i) => [i, j ?? ''])),
      );
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverPicks?.join(',')]);
  // Effective per-element allocation: the operator's pick, else the
  // server's suggested candidate.
  const effectivePicks = elements.map(
    (_, i) => elemPicks[i] ?? serverPicks?.[i] ?? '',
  );
  // Every element must carry its шифър before apply - a partial recipe
  // prices only part of the declared work, which is the legal hazard.
  const allocationComplete =
    !compound || effectivePicks.every((p) => p !== '');

  const applyMutation = useMutation({
    mutationFn: (divergenceChoice?: 'observed' | 'recipe') =>
      boqApi.applyNormAnalysis(positionId, {
        divergence_choice: divergenceChoice,
        jifwr:
          explosion?.source === 'precedent_applied'
            ? null
            : data?.jifwr ??
              effectivePicks.find((p) => p !== '') ??
              '',
        precedent_id:
          explosion?.source === 'precedent_applied'
            ? explosion.precedent_id
            : undefined,
        jifwrs: compound ? effectivePicks : undefined,
        // Only finite entries ride - a cleared field means "keep the
        // mapped rate", not "send an empty string that fails validation".
        rates: Object.fromEntries(
          Object.entries(rates).filter(([, v]) =>
            Number.isFinite(parseFloat(v)),
          ),
        ),
        card_codes: cardCodes,
        set_unit_rate: setUnitRate,
        scale_to_position_rate: scaleToKcc,
        scale_confirm: scaleToKcc,
        supply: supplyPick
          ? {
              rate: supplyPick.rate,
              card_code: supplyPick.card_code,
              description: supplyPick.description,
              unit: supplyPick.unit,
              quantity: supplyQty || undefined,
            }
          : null,
        supply_skipped: supplySkipped && !supplyPick,
        // The КСС-declared шифър rides into the analysis audit when the
        // bill carried one.
        authority_jifwr: data?.authority?.jifwr,
      }),
    onSuccess: (out) => {
      // The split now lives on the position: refetch everything that read
      // the old shape - this drawer's own query, the sheet below, and the
      // BOQ positions list that supplies hasResourceSplit.
      queryClient.invalidateQueries({ queryKey: ['boq-price-analysis', positionId] });
      queryClient.invalidateQueries({ queryKey: ['boq-norm-analysis', positionId] });
      queryClient.invalidateQueries({ queryKey: ['boq'] });
      setScaleToKcc(false);
      setApplyNotice(
        out.unpriced?.length
          ? t('boq.norm_applied_unpriced', {
              defaultValue:
                'Applied - {{n}} rows still have no rate; they are listed in the analysis audit and can be priced in the recipe split.',
              n: out.unpriced.length,
            })
          : null,
      );
      setNormDivergence(null);
      onApplied();
    },
    onError: (e) => {
      // The norm lane's >2x divergence gate (recipe total vs the position's
      // observed corpus median) - the operator picks which honest price lands.
      const div = precedentDivergenceDetail(e);
      if (div) {
        setNormDivergence(div);
        setApplyNotice(null);
        setApplyError(null);
        return;
      }
      setApplyError(getErrorMessage(e));
      setApplyNotice(null);
    },
  });

  // The аналог apply: the awarded analysis IS the recipe - its real
  // ingredients and rates write the split; the corpus map is never
  // consulted. Canon rule enforced server-side (incomplete → 422).
  const applyPrecedentMutation = useMutation({
    mutationFn: (precedentId: string) =>
      boqApi.applyNormAnalysis(positionId, {
        jifwr: null,
        precedent_id: precedentId,
        rates: {},
        set_unit_rate: setUnitRate,
        scale_to_position_rate: scaleToKcc,
        scale_confirm: scaleToKcc,
        supply: supplyPick
          ? {
              rate: supplyPick.rate,
              card_code: supplyPick.card_code,
              description: supplyPick.description,
              unit: supplyPick.unit,
              quantity: supplyQty || undefined,
            }
          : null,
        supply_skipped: supplySkipped && !supplyPick,
        authority_jifwr: data?.authority?.jifwr,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['boq-price-analysis', positionId] });
      queryClient.invalidateQueries({ queryKey: ['boq-norm-analysis', positionId] });
      queryClient.invalidateQueries({ queryKey: ['boq'] });
      setScaleToKcc(false);
      onApplied();
    },
    onError: (e) => setApplyError(getErrorMessage(e)),
  });

  const explosion = data?.explosion ?? null;
  const precedentView = explosion?.source === 'precedent_applied';
  const unpriced = useMemo(
    () => (explosion?.components ?? []).filter((c) => c.rate === null),
    [explosion],
  );
  const unpricedCovered = unpriced.filter((c) =>
    Number.isFinite(parseFloat(rates[rateKey(c)] ?? '')),
  );
  const allPriced = unpriced.length === 0 || unpricedCovered.length === unpriced.length;

  /** Rate in effect per row: whatever the operator typed, else the mapped
   *  one. Every row is editable - a typed value overrides even a priced
   *  row's mapped rate and is learned as an operator pick on apply. */
  const effectiveRate = (c: NormComponent): number | null => {
    const v = parseFloat(rates[rateKey(c)] ?? '');
    if (Number.isFinite(v)) return v;
    return c.rate !== null ? toNum(c.rate) : null;
  };

  /** Live buildup: qty × effective rate, bucketed by kind. Matches the
   *  backend's stack: overhead on direct, risk on direct+overhead, profit on
   *  that base — the same order price_breakdown computes it. */
  const liveTotals = useMemo(() => {
    const byKind: Record<string, number> = {};
    for (const c of explosion?.components ?? []) {
      const r = effectiveRate(c);
      if (r === null) continue;
      byKind[c.kind] = (byKind[c.kind] ?? 0) + toNum(c.quantity) * r;
    }
    // The picked delivered object joins as a material line - its per-unit
    // quantity is 1 (or the operator's edit on a non-countable unit).
    const supplyRate = supplyPick ? parseFloat(supplyPick.rate) : NaN;
    if (Number.isFinite(supplyRate)) {
      const sq = parseFloat(supplyQty) || toNum(data?.supply?.quantity) || 1;
      byKind.material = (byKind.material ?? 0) + sq * supplyRate;
    }
    const direct = Object.values(byKind).reduce((a, b) => a + b, 0);
    // An applied observed анализ carries its own ДОП.Р./ПЕЧАЛБА rows -
    // stacking the bill's markups on top would charge the ladder twice.
    const prec = explosion?.source === 'precedent_applied';
    const oh = prec ? 0 : toNum(data?.markups?.overhead_pct);
    const risk = prec ? 0 : toNum(data?.markups?.risk_pct);
    const profit = prec ? 0 : toNum(data?.markups?.profit_pct);
    const overhead = (direct * oh) / 100;
    const riskAmt = ((direct + overhead) * risk) / 100;
    const profitAmt = ((direct + overhead + riskAmt) * profit) / 100;
    return { byKind, direct, overhead, riskAmt, profitAmt, unitRate: direct + overhead + riskAmt + profitAmt };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [explosion, rates, data?.markups, data?.supply, supplyPick, supplyQty]);

  const supply = data?.supply ?? null;
  // A declared доставка with no pick and no recorded skip is an incomplete
  // price - the backend refuses it (422 supply_missing); disable locally.
  const supplyUnresolved = !!supply && !supplyPick && !supplySkipped;

  const sec = data?.derived?.sec ?? null;
  const paramsMutation = useMutation({
    mutationFn: (body: NormParams) =>
      boqApi.putNormParams(data!.position.boq_id, body),
    onSuccess: () => {
      // Draft cleared: the chips re-render from the stored params once
      // the refetch lands; the 'запазени' flag stays until the next edit.
      setParamsDraft(null);
      queryClient.invalidateQueries({ queryKey: ['boq-norm-analysis', positionId] });
      queryClient.invalidateQueries({ queryKey: ['boq'] });
    },
    onError: (e) => setApplyError(getErrorMessage(e)),
  });

  // The 60-book catalog behind the 'Раздел → книги' dropdown - static per
  // library import, cache it hard. The operator's pick overrides the
  // section-derived anchors so a misfiled line still browses its book.
  const normBooks = useQuery({
    queryKey: ['boq-norm-books'],
    queryFn: () => boqApi.listNormBooks(),
    staleTime: Infinity,
  });
  const booksMutation = useMutation({
    mutationFn: (books: number[]) => boqApi.setNormBooks(positionId, books),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['boq-norm-analysis', positionId] });
    },
    onError: (e) => setApplyError(getErrorMessage(e)),
  });
  const bookOverride =
    (data?.norm_books?.length ? data.norm_books[0] : 0) ?? 0;

  if (error != null) {
    return null; // no norm library on this install - stay silent, keep the honest line
  }
  if (isLoading) {
    return (
      <div className="flex items-center gap-2 text-xs text-content-tertiary animate-pulse">
        <Loader2 size={14} className="animate-spin" />
        {t('boq.norm_analysis_loading', { defaultValue: 'Checking the УСН norms...' })}
      </div>
    );
  }
  if (!data) {
    return null;
  }

  const showEntries =
    !foreignSplit || explicitPick || !!data.stored_jifwr;

  return (
    <div className="rounded-lg border border-border-light bg-surface-secondary/50 p-4 space-y-4">
      <div className="flex items-center gap-2">
        <BookOpen size={14} className="text-oe-blue shrink-0" />
        <h3 className="text-xs font-semibold text-content-primary">
          {t('boq.norm_analysis_title', { defaultValue: 'Derive from a УСН norm' })}
        </h3>
      </div>

      {/* Authority шифър - the КСС declared the code itself. Present in
          our book it is the line to verify; absent, the same-prefix
          family rows are the substitution options (marked КСС~) - unless
          the code is starred (*), the authority's own собствен анализ,
          which shares no УСН prefix hierarchy at all. */}
      {data.authority && (
        <div className="rounded-md border border-oe-blue/50 bg-oe-blue-subtle/30 px-2 py-1.5 text-sm">
          {data.authority.in_book ? (
            <span className="text-content-primary">
              {t('boq.norm_authority_present', {
                defaultValue: 'КСС шифър {{code}} — възложителският код е в библиотеката; проверката е по него.',
                code: data.authority.jifwr,
              })}
            </span>
          ) : data.authority.custom ? (
            <span className="text-amber-700 dark:text-amber-400">
              {t('boq.norm_authority_custom', {
                defaultValue:
                  'КСС шифър {{code}} — собствен анализ на възложителя, не е УСН шифър; доказателството е по текст и прецеденти.',
                code: data.authority.jifwr,
              })}
            </span>
          ) : data.authority.family?.length ? (
            <span className="text-amber-700 dark:text-amber-400">
              {t('boq.norm_authority_absent', {
                defaultValue:
                  'КСС шифър {{code}} липсва в нашата редакция — редовете КСС~ са същата норм-група от нашата книга.',
                code: data.authority.jifwr,
              })}
            </span>
          ) : (
            <span className="text-amber-700 dark:text-amber-400">
              {t('boq.norm_authority_absent_nofamily', {
                defaultValue:
                  'КСС шифър {{code}} липсва в нашата редакция и няма близка норм-група; доказателството е по текст и прецеденти.',
                code: data.authority.jifwr,
              })}
            </span>
          )}
        </div>
      )}

      {/* Norm books: the section headers anchored a guess, the operator
          can override it - a misfiled line (a cable-box dismantle under
          'Демонтажни работи') otherwise browses books that never cover it.
          Picking a book re-scores the WHOLE book against the line; the
          search box above stays scoped inside it. */}
      <div className="text-xs text-content-tertiary flex items-center gap-1.5 flex-wrap">
        <span>
          {t('boq.norm_anchored_books', { defaultValue: 'Раздел → книги:' })}{' '}
          {data.anchored_books.slice(0, 3).map((b) => b.name).join(' · ') || '—'}
          {data.books_source === 'operator' && (
            <span className="ml-1 text-oe-blue">
              {t('boq.norm_books_manual', { defaultValue: '(ръчно избрана)' })}
            </span>
          )}
        </span>
        <select
          value={bookOverride}
          disabled={booksMutation.isPending}
          onChange={(e) => {
            const id = Number(e.target.value);
            booksMutation.mutate(id > 0 ? [id] : []);
          }}
          title={t('boq.norm_books_pick', {
            defaultValue: 'Избери книга - нормите на реда се търсят в нея',
          })}
          className="max-w-[16rem] text-xs rounded border border-border-light bg-surface-elevated px-1 py-0.5 text-content-primary"
        >
          <option value={0}>
            {t('boq.norm_books_auto', { defaultValue: 'Авто (от раздела)' })}
          </option>
          {(normBooks.data?.books ?? []).map((b) => (
            <option key={b.book_id} value={b.book_id}>
              {b.name}
            </option>
          ))}
        </select>
      </div>

      {/* The split live on the position right now may have come from an
          observed анализ, not a norm - a precedent apply stores no шифър,
          so the select below defaults to a candidate and looks like the
          applied object. Name what was applied before offering a pick. */}
      {data?.applied_precedent && (
        <div className="text-sm rounded-md border border-oe-blue/30 bg-oe-blue/5 px-2.5 py-1.5 text-content-secondary">
          <span className="font-medium text-oe-blue">
            {t('boq.norm_applied_precedent', {
              defaultValue: '🏛 Приложен наблюдаем анализ',
            })}
          </span>
          {': '}
          {data.applied_precedent.name}
          {data.applied_precedent.unit ? ` [${data.applied_precedent.unit}]` : ''}
        </div>
      )}

      {/* High-confidence matched Precedent Analyses (oe_norm_precedent) & УСН Norms (oe_norm_task)
          surfaced directly as clickable cards so the operator sees all strong matches immediately. */}
      {((data.precedents?.length ?? 0) > 0 || (data.candidates?.length ?? 0) > 0) && (
        <div className="space-y-2 rounded-md border border-border-light bg-surface-elevated p-2.5">
          {(data.precedents?.length ?? 0) > 0 && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <span className="text-sm font-bold uppercase tracking-wide text-oe-blue">
                  🏛 Намерени анализи от спечелени оферти ({data.precedents!.length})
                </span>
                <span className="text-xs text-content-tertiary">
                  Кликни „Приложи“, за да заредиш пълния състав и начисления
                </span>
              </div>
              <div className="max-h-44 space-y-1 overflow-y-auto pr-1">
                {data.precedents!.slice(0, 6).map((p) => {
                  const pct =
                    p.canon
                      ? 100
                      : p.score != null
                        ? Math.round(Number(p.score) * 100)
                        : p.resolve_score != null
                          ? Math.round(Number(p.resolve_score) * 100)
                          : 85;
                  const isApplied =
                    data.applied_precedent?.id != null &&
                    String(data.applied_precedent.id) === String(p.id);
                  return (
                    <div
                      key={p.id}
                      className={`flex items-center justify-between gap-2 rounded border px-2 py-1.5 text-xs transition-colors ${
                        isApplied
                          ? 'border-emerald-500/60 bg-emerald-500/10'
                          : pct >= 75
                            ? 'border-oe-blue/40 bg-oe-blue/5 hover:bg-oe-blue/10'
                            : 'border-border-light bg-surface-primary hover:bg-surface-secondary'
                      }`}
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span
                            className={`rounded px-1.5 py-0.5 text-xs font-bold ${
                              !p.recipe_complete
                                ? 'bg-amber-600 text-white'
                                : pct >= 80
                                  ? 'bg-emerald-600 text-white'
                                  : 'bg-oe-blue text-white'
                            }`}
                          >
                            {pct}%
                          </span>
                          {p.canon && p.recipe_complete && (
                            <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-xs font-bold text-amber-700 dark:text-amber-300">
                              Точен анализ
                            </span>
                          )}
                          {!p.recipe_complete && (
                            <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-xs font-bold text-amber-700 dark:text-amber-300">
                              ⚠ Шаблон без цени (редактируем)
                            </span>
                          )}
                          <span className="font-medium text-content-primary truncate" title={p.name}>
                            {p.name}
                          </span>
                          <span className="text-sm text-content-tertiary">
                            [{p.unit || data.position.unit}]
                          </span>
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-2 text-xs text-content-tertiary">
                          {p.observed_rate ? (
                            <span className="font-semibold text-content-secondary">
                              Ед. цена по анализ: {formatCurrency(p.observed_rate, 'EUR')}
                            </span>
                          ) : (
                            <span className="font-semibold text-amber-600 dark:text-amber-400">
                              Без остойностени ресурси — кликни „Разкрий / Приложи“, за да въведеш цени
                            </span>
                          )}
                          {p.resource_count != null && (
                            <span>· {p.resource_count} ресурса</span>
                          )}
                          {p.resolved_jifwr && (
                            <span>· УСН {p.resolved_jifwr}</span>
                          )}
                          {p.source_doc && (
                            <span className="truncate max-w-[220px]" title={p.source_doc}>
                              · {p.source_label ?? formatSourceLabel(p.source_doc)}
                            </span>
                          )}
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          onClick={() => {
                            setJifwr(`prec:${p.id}`);
                            setRates({});
                            setCardCodes({});
                            setApplyError(null);
                            setApplyNotice(null);
                          }}
                          title="Разкрий и редактирай ресурсите и цените на този анализ долу"
                          className="rounded border border-oe-blue/40 px-2 py-1 text-sm font-semibold text-oe-blue hover:bg-oe-blue/10 transition-colors"
                        >
                          Разкрий
                        </button>
                        <button
                          type="button"
                          disabled={applyPrecedentMutation.isPending}
                          onClick={() => applyPrecedentMutation.mutate(p.id)}
                          className={`rounded px-2.5 py-1 text-sm font-semibold transition-colors ${
                            isApplied
                              ? 'bg-emerald-600 text-white'
                              : 'bg-oe-blue text-white hover:bg-oe-blue/90'
                          }`}
                        >
                          {isApplied ? '✓ Приложен' : 'Приложи'}
                        </button>
                        {onNextUnnormed && p.recipe_complete && (
                          <button
                            type="button"
                            disabled={applyPrecedentMutation.isPending}
                            onClick={async () => {
                              await applyPrecedentMutation.mutateAsync(p.id);
                              onNextUnnormed();
                            }}
                            title="Приложи този анализ и премини веднага към следващата позиция без норма"
                            className="rounded bg-emerald-600 px-2 py-1 text-sm font-bold text-white hover:bg-emerald-500 disabled:opacity-50 transition-colors"
                          >
                            Приложи ⏭
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {!compound && (data.candidates?.length ?? 0) > 0 && (
            <div className="space-y-1.5 pt-1">
              <div className="flex items-center justify-between">
                <span className="text-sm font-bold uppercase tracking-wide text-content-secondary">
                  📐 Предложени УСН / ТНС норми ({data.candidates.length})
                </span>
                <span className="text-xs text-content-tertiary">
                  Кликни норма за преглед на разходните норми (Труд / Материали / Механизация)
                </span>
              </div>
              <div className="max-h-40 space-y-1 overflow-y-auto pr-1">
                {data.candidates.slice(0, 5).map((c) => {
                  const scPct =
                    c.score != null
                      ? Math.round(Number(c.score) * 100)
                      : c.resolve_score != null
                        ? Math.round(Number(c.resolve_score) * 100)
                        : null;
                  const isSelected = (jifwr ?? data.jifwr) === c.jifwr;
                  return (
                    <button
                      key={c.jifwr}
                      type="button"
                      onClick={() => {
                        setJifwr(c.jifwr);
                        setRates({});
                        setCardCodes({});
                        setSupplyPick(null);
                        setSupplySkipped(true);
                        setSupplyQty('');
                        setApplyError(null);
                        setApplyNotice(null);
                      }}
                      className={`flex w-full items-center justify-between gap-2 rounded border px-2 py-1.5 text-left text-xs transition-colors ${
                        isSelected
                          ? 'border-oe-blue bg-oe-blue/15 font-semibold'
                          : (scPct ?? 0) >= 75
                            ? 'border-emerald-500/40 bg-emerald-500/5 hover:bg-emerald-500/10'
                            : 'border-border-light bg-surface-primary hover:bg-surface-secondary'
                      }`}
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-mono text-sm font-bold text-oe-blue">
                            {c.jifwr}
                          </span>
                          {scPct != null && (
                            <span
                              className={`rounded px-1.5 py-0.5 text-xs font-bold ${
                                scPct >= 75
                                  ? 'bg-emerald-600 text-white'
                                  : 'bg-slate-600 text-white'
                              }`}
                            >
                              {scPct}%
                            </span>
                          )}
                          {c.resolved_by_analysis && (
                            <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-xs font-bold text-amber-700 dark:text-amber-300">
                              ⚓ Потвърдена от анализ
                            </span>
                          )}
                          <span className="text-content-primary truncate" title={c.name}>
                            {c.name}
                          </span>
                        </div>
                        <div className="mt-0.5 text-xs text-content-tertiary">
                          Мярка: <strong>{c.unit}</strong>
                          {c.book_name ? ` · ${c.book_name}` : ''}
                          {!c.unit_compatible ? ' · ⚠ различна мярка' : ''}
                        </div>
                      </div>
                      <span className="shrink-0 rounded border border-oe-blue/40 px-2 py-0.5 text-xs font-semibold text-oe-blue">
                        {isSelected ? 'Избрана' : 'Разкрий'}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}

      {/* Norm candidates - scored, never auto-picked silently.
          Compound lines get one select per work element; every element
          needs its шифър before apply (the recipe is their sum). */}
      <div className="space-y-1">
        <label className="text-sm text-content-tertiary uppercase tracking-wide">
          {compound
            ? t('boq.norm_analysis_elements', {
                defaultValue: 'Норми по елементи на работата',
              })
            : t('boq.norm_analysis_norm', { defaultValue: 'Norm' })}
        </label>
        {compound ? (
          elements.map((el, i) => (
            <div key={i} className="space-y-0.5">
              <div className="text-sm text-content-secondary italic">
                {i + 1}. {el.text}
              </div>
              <NormSelect
                positionId={positionId}
                value={effectivePicks[i] ?? ''}
                candidates={el.candidates}
                onPick={(j) => {
                  setElemPicks((p) => ({ ...p, [i]: j }));
                  setRates({});
                  setCardCodes({});
                  setApplyError(null);
                  setApplyNotice(null);
                }}
                onNewNorm={() =>
                  setNormEditor({ open: true, applyTo: i })
                }
                onEditNorm={(j) =>
                  setNormEditor({ open: true, jifwr: j, applyTo: i })
                }
                onBrowseHub={() => setHub({ open: true, applyTo: i })}
                placeholder={t('boq.norm_analysis_pick', {
                  defaultValue: '— избери шифър —',
                })}
              />
            </div>
          ))
        ) : (
          <NormSelect
            positionId={positionId}
            value={data.jifwr ?? ''}
            candidates={data.candidates}
            onPick={(j) => {
              setJifwr(j);
              setRates({});
              setCardCodes({});
              setSupplyPick(null);
              setSupplySkipped(true);
              setSupplyQty('');
              setApplyError(null);
              setApplyNotice(null);
            }}
            onNewNorm={() =>
              setNormEditor({ open: true, applyTo: null })
            }
            onEditNorm={(j) =>
              setNormEditor({ open: true, jifwr: j, applyTo: null })
            }
            onBrowseHub={() => setHub({ open: true, applyTo: null })}
            onPickPrecedent={(id) => applyPrecedentMutation.mutate(id)}
            placeholder={t('boq.norm_analysis_pick', {
              defaultValue: '— избери шифър —',
            })}
          />
        )}
      </div>



      {/* Delivered object - the доставка half the norm never prices.
          Corpus goods cards are candidates, operator picks or skips. */}
      {supply && (
        <div className="rounded-md border border-dashed border-oe-blue/50 p-2 space-y-1.5">
          <div className="flex items-center justify-between gap-2">
            <label className="text-sm text-content-tertiary uppercase tracking-wide">
              {t('boq.norm_supply_title', { defaultValue: 'Delivered object (доставка)' })}
            </label>
            {supply.quantity_assumed && (
              <span className="text-xs text-amber-600 dark:text-amber-400">
                {t('boq.norm_supply_qty_assumed', { defaultValue: 'qty is a guess - check it' })}
              </span>
            )}
          </div>
          {supplyPick ? (
            <div className="flex items-center justify-between gap-2 text-xs">
              <span className="text-content-primary truncate" title={supplyPick.description}>
                {supplyPick.description ?? supplyPick.card_code ?? t('boq.norm_supply_manual', { defaultValue: 'manual rate' })}
              </span>
              <span className="flex items-center gap-1.5">
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  value={supplyPick.rate}
                  onChange={(e) => setSupplyPick((p) => (p ? { ...p, rate: e.target.value } : p))}
                  className="w-20 text-xs text-right rounded border border-border-light bg-surface-elevated px-1.5 py-1 tabular-nums"
                />
                <span className="text-content-tertiary">€</span>
                <button
                  type="button"
                  onClick={() => setSupplyPick(null)}
                  className="text-content-tertiary hover:text-red-500"
                  title={t('common.clear', { defaultValue: 'Clear' })}
                >
                  ×
                </button>
              </span>
            </div>
          ) : (
            /* No corpus cards under a norm - the norm's price is its own
               recipe. The delivered object is operator input: a typed
               rate, or the recorded decision to price it elsewhere. */
            <div className="space-y-0.5">
              <div className="flex items-center gap-2 pt-1">
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  placeholder={t('boq.norm_supply_manual_rate', { defaultValue: 'manual rate' })}
                  className="w-24 text-xs text-right rounded border border-border-light bg-surface-elevated px-1.5 py-1 tabular-nums"
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      const v = parseFloat((e.target as HTMLInputElement).value);
                      if (Number.isFinite(v)) setSupplyPick({ rate: String(v) });
                    }
                  }}
                  onBlur={(e) => {
                    const v = parseFloat(e.target.value);
                    if (Number.isFinite(v)) setSupplyPick({ rate: String(v) });
                  }}
                />
                {supply.quantity_assumed && (
                  <input
                    type="number"
                    step="0.01"
                    min="0"
                    placeholder="qty"
                    value={supplyQty}
                    onChange={(e) => setSupplyQty(e.target.value)}
                    className="w-16 text-xs text-right rounded border border-border-light bg-surface-elevated px-1.5 py-1 tabular-nums"
                  />
                )}
                <label className="flex items-center gap-1 text-sm text-content-tertiary ml-auto">
                  <input
                    type="checkbox"
                    checked={supplySkipped}
                    onChange={(e) => setSupplySkipped(e.target.checked)}
                    className="rounded"
                  />
                  {t('boq.norm_supply_skip', { defaultValue: 'price it elsewhere' })}
                </label>
              </div>
            </div>
          )}
        </div>
      )}

      {!showEntries && (
        <p className="text-sm text-content-tertiary">
          {t('boq.norm_pick_to_explode', {
            defaultValue:
              'Приложеният състав е показан под този инструмент — избери шифър, за да разкриеш норма.',
          })}
        </p>
      )}

      {/* Reduced state: the tool stays alive when no norm earns a recipe -
          low-score candidates are never auto-exploded, and a precedent-only
          anchor has no book recipe. The picker, books and precedent hits
          above remain the operator's way forward. */}
      {showEntries && !explosion && (
        <p className="text-sm text-amber-600 dark:text-amber-400">
          {t('boq.norm_no_reliable_recipe', {
            defaultValue:
              '⚠ Няма надежна норма със състав за този ред — избери шифър от кандидатите по-горе или приложи наблюдаем анализ.',
          })}
        </p>
      )}

      {showEntries && explosion && (
      <>
      {/* Recipe honesty: shells, dead rows and mega-norms say so. */}
      {(explosion.recipe_missing ||
        (explosion.dead_rows ?? 0) > 0 ||
        (explosion.suspect_rows ?? 0) > 0 ||
        explosion.heavy_labor) && (
        <div className="text-sm text-warning space-y-0.5">
          {explosion.recipe_missing && (
            <div>
              {t('boq.norm_recipe_missing', {
                defaultValue: '⚠ Нормата няма състав в книгата',
              })}
            </div>
          )}
          {(explosion.dead_rows ?? 0) > 0 && (
            <div>
              {t('boq.norm_dead_rows', {
                defaultValue: '{{n}} нулеви реда в нормата (пропуснати)',
                n: explosion.dead_rows,
              })}
            </div>
          )}
          {(explosion.suspect_rows ?? 0) > 0 && (
            <div>
              {t('boq.norm_suspect_rows', {
                defaultValue:
                  '⚠ {{n}} реда с невъзможно количество за мерната единица (вероятно в кг) - не влизат в сумата',
                n: explosion.suspect_rows,
              })}
            </div>
          )}
          {explosion.heavy_labor && (
            <div>
              {t('boq.norm_heavy_labor', {
                defaultValue:
                  '⚠ Висока трудомощност: {{h}} чч/ед - провери шифъра',
                h: explosion.labor_hours,
              })}
            </div>
          )}
        </div>
      )}

      {/* Показатели - the bill's СЕК parameters as editable chips, the
          same П1..П5 block the won анализи declare. Unset bills inherit
          the median values harvested from those анализи (marked медиана);
          typing + Запази stores them on the bill - bill-scoped, one edit
          re-derives every position's sheet. */}
      {(() => {
        const draft = paramsDraft ?? data.params ?? {};
        const dirty = paramsDraft !== null;
        const paramChips: Array<{
          key: keyof NormParams; tag: string; labelKey: string; fallback: string; suffix: string;
        }> = [
          { key: 'labor_rate', tag: 'П1', labelKey: 'boq.norm_param_labor_rate', fallback: 'часова ставка труд', suffix: '€/чч' },
          { key: 'drt_pct', tag: 'П2', labelKey: 'boq.norm_param_drt', fallback: 'доп. разходи труд', suffix: '%' },
          { key: 'drm_pct', tag: 'П3', labelKey: 'boq.norm_param_drm', fallback: 'доп. разходи механизация', suffix: '%' },
          { key: 'tsr_pct', tag: 'П4', labelKey: 'boq.norm_param_tsr', fallback: 'ТСР материали', suffix: '%' },
          { key: 'profit_pct', tag: 'П5', labelKey: 'boq.norm_param_profit', fallback: 'печалба', suffix: '%' },
          { key: 'pdu_pct', tag: 'П6', labelKey: 'boq.norm_param_pdu', fallback: 'доп. разходи услуги', suffix: '%' },
          { key: 'pdc_pct', tag: 'П7', labelKey: 'boq.norm_param_pdc', fallback: 'доп. разходи други', suffix: '%' },
        ];
        return (
          <div className="rounded-md border border-border-light bg-surface-elevated/40 px-2 py-1.5 space-y-1">
            <div className="flex items-center gap-x-2 gap-y-1 flex-wrap">
              <span className="text-xs uppercase tracking-wide text-content-tertiary">
                {t('boq.norm_params_title', { defaultValue: 'Показатели' })}
              </span>
              {paramChips.map((p) => (
                <label
                  key={p.key}
                  title={t(p.labelKey, { defaultValue: p.fallback })}
                  className="flex items-center gap-1 rounded border border-border-light bg-surface-elevated px-1.5 py-0.5"
                >
                  <span className="text-xs font-medium text-content-tertiary">{p.tag}</span>
                  <input
                    type="text"
                    inputMode="decimal"
                    value={draft[p.key] ?? ''}
                    placeholder="—"
                    onChange={(e) => {
                      paramsMutation.reset();
                      setParamsDraft({ ...draft, [p.key]: e.target.value });
                    }}
                    className="w-11 text-sm text-right bg-transparent outline-none tabular-nums text-content-primary placeholder:text-content-tertiary/50"
                  />
                  <span className="text-xs text-content-tertiary/70">{p.suffix}</span>
                </label>
              ))}
              {data.derived?.sec_params_default && (
                <span
                  className="text-xs text-amber-600 dark:text-amber-400"
                  title={t('boq.norm_params_default_hint', {
                    defaultValue:
                      'стойности по подразбиране - медиана от спечелени анализи; запази, за да станат проектни',
                  })}
                >
                  {t('boq.norm_params_default', { defaultValue: 'медиана спечелени' })}
                </span>
              )}
              {dirty && (
                <button
                  type="button"
                  disabled={paramsMutation.isPending}
                  onClick={() => paramsMutation.mutate(draft)}
                  className="px-2 py-0.5 text-xs font-medium rounded bg-oe-blue text-white hover:bg-oe-blue/90 disabled:opacity-50"
                >
                  {paramsMutation.isPending
                    ? '…'
                    : t('boq.norm_params_save', { defaultValue: 'Запази' })}
                </button>
              )}
              {paramsMutation.isSuccess && !dirty && (
                <span className="text-xs text-emerald-600">
                  {t('boq.norm_params_saved', { defaultValue: 'запазени' })}
                </span>
              )}
              {paramsMutation.isError && (
                <span className="text-xs text-red-500">
                  {getErrorMessage(paramsMutation.error)}
                </span>
              )}
            </div>
          </div>
        );
      })()}

      {/* Recipe rows grouped by the sheet's classes - I.ТРУД / II.МАТЕРИАЛИ /
          III.МЕХАНИЗАЦИЯ / услуги / комплекти - each with its subtotal, the
          way the source анализ reads. Percentage rows (ДОП.Р./ПЕЧАЛБА from
          an observed анализ) are NOT resources - they render in the СЕК
          waterfall below. */}
      {(() => {
        const groups: Array<{ key: string; labelKey: string; fallback: string }> = [
          { key: 'labor', labelKey: 'boq.sec_group_labor', fallback: 'I. Труд' },
          { key: 'material', labelKey: 'boq.sec_group_material', fallback: 'II. Материали' },
          { key: 'machinery', labelKey: 'boq.sec_group_machinery', fallback: 'III. Механизация' },
          { key: 'service', labelKey: 'boq.sec_group_service', fallback: 'IV. Услуги' },
          { key: 'assembly', labelKey: 'boq.sec_group_assembly', fallback: 'V. Комплекти' },
          { key: 'other', labelKey: 'boq.sec_group_other', fallback: 'VI. Други' },
        ];
        const bucketOf = (k: string) =>
          k === 'labor' ? 'labor'
          : k === 'material' ? 'material'
          : k === 'machinery' ? 'machinery'
          : k === 'assembly' ? 'assembly'
          : ['service', 'transport', 'equipment', 'subcontractor'].includes(k) ? 'service'
          : 'other';
        const comps = explosion.components.filter((c) => !LADDER_KINDS.has(c.kind));
        return (
          <div className="space-y-2">
            {groups.map((g) => {
              const rows = comps.filter((c) => bucketOf(c.kind) === g.key);
              if (rows.length === 0) return null;
              const subtotal = rows.reduce(
                (a, c) => a + (toNum(c.quantity) * (effectiveRate(c) ?? 0)),
                0,
              );
              return (
                <div key={g.key}>
                  <div className="flex items-center justify-between text-xs uppercase tracking-wide text-content-tertiary font-medium">
                    <span>{t(g.labelKey, { defaultValue: g.fallback })}</span>
                    <span className="tabular-nums">{formatCurrency(subtotal, 'EUR')}</span>
                  </div>
                  <table className="w-full text-xs">
                    <tbody>
                      {rows.map((c) => {
                        const key = rateKey(c);
                        const firstCand = c.candidates[0];
                        const effRate = effectiveRate(c);
                        const amount =
                          effRate === null || c.qty_suspect
                            ? null
                            : toNum(c.quantity) * effRate;
                        return (
                          <tr key={`${c.kod}-${c.ordinal}`} className="border-t border-border-light/50 align-top">
                            <td className="py-1 pr-2 w-4">
                              <span
                                className={`inline-block w-2 h-2 rounded-sm ${KIND_DOT_CLASSES[c.kind] ?? 'bg-gray-500'}`}
                                title={t(KIND_LABEL_KEYS[c.kind] ?? 'price_breakdown.kind.other', { defaultValue: c.kind })}
                              />
                            </td>
                            <td className="py-1 pr-2 text-content-primary">
                              {c.name}
                              <div className="text-xs text-content-tertiary">
                                {formatValue(toNum(c.quantity), 'number', { maximumFractionDigits: 4 })} {c.unit}
                                {c.qty_suspect && (
                                  <span
                                    className="ml-1 text-amber-600 dark:text-amber-400"
                                    title={t('boq.norm_qty_suspect_hint', {
                                      defaultValue:
                                        'количеството е невъзможно в тази мерна единица - вероятно е въведено в кг',
                                    })}
                                  >
                                    {t('boq.norm_qty_suspect', { defaultValue: '⚠ кол.' })}
                                  </span>
                                )}
                                {c.unit_factor != null && c.norm_quantity != null && (
                                  <span
                                    className="ml-1"
                                    title={t('boq.norm_unit_factor_hint', {
                                      defaultValue: 'norm quantity scaled to the line unit',
                                    })}
                                  >
                                    ({formatValue(toNum(c.norm_quantity), 'number', { maximumFractionDigits: 4 })}
                                    {' ×'}{c.unit_factor})
                                  </span>
                                )}
                                {c.element != null && (
                                  <span className="ml-1" title={c.norm_jifwr ?? undefined}>
                                    · е{c.element + 1}
                                  </span>
                                )}
                                {/* 'unresolved' means "no catalog map pick" - when a
                                    project ставка or operator rate still priced the row,
                                    saying 'без цена' next to a visible price is a lie.
                                    'ambiguous' always shows: a filled rate still needs a
                                    source check. */}
                                {(c.status === 'ambiguous' ||
                                  (c.status !== 'resolved' && c.rate === null)) && (
                                  <span className="ml-1 text-amber-600 dark:text-amber-400">
                                    {t(`boq.norm_status_${c.status}`, { defaultValue: c.status })}
                                  </span>
                                )}
                              </div>
                            </td>
                            <td className="py-1 text-right whitespace-nowrap w-32">
                              <div className="space-y-0.5">
                                <input
                                  type="number"
                                  step="0.01"
                                  min="0"
                                  value={
                                    rates[key] ??
                                    (c.rate !== null ? String(toNum(c.rate)) : '')
                                  }
                                  onChange={(e) =>
                                    setRates((prev) => ({ ...prev, [key]: e.target.value }))
                                  }
                                  placeholder={t('boq.norm_rate_placeholder', { defaultValue: 'rate' })}
                                  className="w-24 text-xs text-right rounded border border-border-light bg-surface-elevated px-1.5 py-1 tabular-nums"
                                />
                                {c.rate !== null && (
                                  <div className="text-xs text-content-tertiary">
                                    {rates[key] != null &&
                                    Number.isFinite(parseFloat(rates[key])) &&
                                    parseFloat(rates[key]) !== toNum(c.rate)
                                      ? t('boq.norm_rate_was', {
                                          defaultValue: 'билo e {{rate}}',
                                          rate: formatCurrency(c.rate, c.currency ?? 'EUR'),
                                        })
                                      : formatCurrency(c.rate, c.currency ?? 'EUR')}
                                    {c.rate_source === 'project_rate' && (
                                      <span
                                        className="ml-1 text-oe-blue"
                                        title={t('boq.norm_rate_project', {
                                          defaultValue: "the bill's flat часова ставка (Показатели)",
                                        })}
                                      >
                                        {t('boq.norm_rate_project_chip', { defaultValue: 'ставка' })}
                                      </span>
                                    )}
                                  </div>
                                )}
                                {firstCand?.rate != null && (
                                  <button
                                    type="button"
                                    onClick={() => {
                                      setRates((prev) => ({ ...prev, [key]: String(firstCand.rate) }));
                                      if (firstCand.code)
                                        setCardCodes((prev) => ({ ...prev, [key]: firstCand.code! }));
                                    }}
                                    className="block w-full text-left text-xs text-oe-blue hover:underline truncate"
                                    title={firstCand.description ?? undefined}
                                  >
                                    {formatCurrency(firstCand.rate, firstCand.currency ?? 'EUR')}{' '}
                                    {firstCand.code ?? ''}
                                  </button>
                                )}
                              </div>
                            </td>
                            {/* Line amount: norm quantity × the rate in effect.
                                The себестойност sheet lives on this product, not
                                the bare rate, so it renders as its own column and
                                stays honest (blank) while no rate exists. */}
                            <td className="py-1 pl-2 text-right whitespace-nowrap w-24 align-top">
                              {amount === null ? (
                                <span className="text-content-tertiary">—</span>
                              ) : (
                                <span className="tabular-nums text-content-primary font-medium">
                                  {formatCurrency(amount, c.currency ?? 'EUR')}
                                </span>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              );
            })}
          </div>
        );
      })()}

      {/* The СЕК waterfall - the legal unit-price sheet the won анализи
          declare: преки разходи → + надбавки по клас → себестойност →
          + печалба → ед. цена. Live: every typed rate/param re-derives it.
          For an applied observed анализ the ladder rows are the анализ's
          own declared charges, rendered as they were stated. */}
      {(() => {
        const p = paramsDraft ?? data.params ?? {};
        const pct = (k: keyof NormParams) => {
          const v = parseFloat(p[k] ?? '');
          return Number.isFinite(v) ? v : 0;
        };
        const bk = liveTotals.byKind;
        const labor = bk['labor'] ?? 0;
        const mats = bk['material'] ?? 0;
        const mach = bk['machinery'] ?? 0;
        const usl =
          (bk['service'] ?? 0) + (bk['transport'] ?? 0) +
          (bk['equipment'] ?? 0) + (bk['subcontractor'] ?? 0) + (bk['other'] ?? 0);
        const com = bk['assembly'] ?? 0;
        // Преки = the resource rows only. In an observed-анализ view the
        // ladder rows (ДОП.Р./ПЕЧАЛБА) carry rates too and already sit in
        // liveTotals.direct - they must not double-count here.
        const ladderSum = explosion.components
          .filter((c) => LADDER_KINDS.has(c.kind))
          .reduce((a, c) => a + toNum(c.amount), 0);
        const direct = liveTotals.direct - ladderSum;
        const tsr = (mats * pct('tsr_pct')) / 100;
        const drt = (labor * pct('drt_pct')) / 100;
        const drm = (mach * pct('drm_pct')) / 100;
        const pdu = (usl * pct('pdu_pct')) / 100;
        const pdc = (com * pct('pdc_pct')) / 100;
        const cdop = tsr + drt + drm + pdu + pdc;
        const selfCost = direct + cdop;
        const profitAmt = (selfCost * pct('profit_pct')) / 100;
        const unitRate = selfCost + profitAmt;
        const ladderRows = explosion.components.filter((c) => LADDER_KINDS.has(c.kind));
        const wrow = (
          label: ReactNode,
          basis: ReactNode,
          amount: number | null,
          cls = '',
        ) => (
          <div className={`flex items-baseline justify-between gap-2 ${cls}`}>
            <span className="text-content-tertiary">
              {label}
              {basis}
            </span>
            <span className="tabular-nums text-content-secondary">
              {amount === null ? '—' : formatCurrency(amount, 'EUR')}
            </span>
          </div>
        );
        const pctBasis = (pc: number, base: number) => (
          <span className="text-content-tertiary/70">
            {'  '}{formatValue(pc, 'number', { maximumFractionDigits: 2 })}%
            {' × '}{formatCurrency(base, 'EUR')}
          </span>
        );
        // A surcharge line only earns its row when its class carries a
        // base: 10% × €0.00 can never hold an amount, so it is noise
        // (the param itself still shows on the П-chips above). A class
        // WITH a base but no declared % keeps its row - it tells the
        // operator which chip to set.
        const surcharges = [
          { key: 'drt', labelKey: 'boq.norm_sec_drt', fallback: '+ Доп. разходи труд', pc: pct('drt_pct'), base: labor, amt: drt },
          { key: 'drm', labelKey: 'boq.norm_sec_drm', fallback: '+ Доп. разходи механизация', pc: pct('drm_pct'), base: mach, amt: drm },
          { key: 'tsr', labelKey: 'boq.norm_sec_tsr', fallback: '+ ТСР материали', pc: pct('tsr_pct'), base: mats, amt: tsr },
          { key: 'pdu', labelKey: 'boq.norm_sec_pdu', fallback: '+ Доп. разходи услуги', pc: pct('pdu_pct'), base: usl, amt: pdu },
          { key: 'pdc', labelKey: 'boq.norm_sec_pdc', fallback: '+ Доп. разходи други', pc: pct('pdc_pct'), base: com, amt: pdc },
        ].filter((s) => s.base !== 0);
        return (
          <div className="rounded-md border border-oe-blue/40 bg-oe-blue-subtle/20 px-2.5 py-2 space-y-0.5 text-sm">
            <div className="flex items-center justify-between">
              <span className="text-xs uppercase tracking-wide text-content-secondary font-medium">
                {t('boq.norm_sec_sheet', { defaultValue: 'Анализ по СЕК' })}
              </span>
              {(sec?.labor_hours ?? '0') !== '0' && (
                <span className="text-xs text-content-tertiary tabular-nums">
                  {t('boq.norm_sec_labor_hours', { defaultValue: 'Трудомощност' })}: {sec!.labor_hours} чч
                </span>
              )}
            </div>
            {wrow(
              t('boq.norm_sec_direct', { defaultValue: 'Преки разходи' }),
              null,
              direct,
              'font-medium text-content-primary',
            )}
            {precedentView ? (
              /* The анализ's own declared ladder: ДОП.Р./ПЕЧАЛБА rows as
                 the sheet stated them - not recomputed from проектни %. */
              ladderRows.map((c) => (
                <div key={`lad-${c.kod}-${c.ordinal}`} className="flex items-baseline justify-between gap-2 pl-3">
                  <span className="text-content-tertiary">
                    + {c.name}
                    {c.pct != null && c.base != null && (
                      <span className="text-content-tertiary/70">
                        {'  '}{formatValue(toNum(c.pct), 'number', { maximumFractionDigits: 2 })}%
                        {' × '}{formatCurrency(toNum(c.base), c.currency ?? 'EUR')}
                      </span>
                    )}
                  </span>
                  <span className="tabular-nums text-content-secondary">
                    {formatCurrency(toNum(c.amount), c.currency ?? 'EUR')}
                  </span>
                </div>
              ))
            ) : (
              <>
                <div className="pl-3">
                  {surcharges.map((s) => (
                    <div key={`sur-${s.key}`}>
                      {wrow(t(s.labelKey, { defaultValue: s.fallback }), pctBasis(s.pc, s.base), s.amt)}
                    </div>
                  ))}
                </div>
                {surcharges.length > 0 && wrow(
                  t('boq.norm_sec_cdop', { defaultValue: 'Допълнителни разходи (Σ)' }),
                  null,
                  cdop,
                  'pl-3 border-t border-border-light/40 pt-0.5 mt-0.5',
                )}
                {wrow(
                  t('boq.norm_sec_selfcost', { defaultValue: 'Себестойност' }),
                  <span className="text-content-tertiary/70">
                    {'  '}{formatCurrency(direct, 'EUR')} + {formatCurrency(cdop, 'EUR')}
                  </span>,
                  selfCost,
                  'border-t border-border-light/60 pt-0.5 mt-0.5 font-medium',
                )}
                <div className="pl-3">
                  {wrow(t('boq.norm_sec_profit', { defaultValue: '+ Печалба' }), pctBasis(pct('profit_pct'), selfCost), profitAmt)}
                </div>
              </>
            )}
            {precedentView && (explosion.stated_total ?? null) !== null && (
              <div className="flex items-baseline justify-between gap-2 border-t border-border-light/60 pt-0.5 mt-0.5">
                <span className="text-content-tertiary">
                  {t('boq.norm_stated_total', { defaultValue: 'Общо по анализа (заявено)' })}
                </span>
                <span className="tabular-nums text-content-secondary font-medium">
                  {formatCurrency(explosion.stated_total!, 'EUR')}
                </span>
              </div>
            )}
            {explosion.totals.unpriced > 0 && (
              <div className="flex justify-between text-amber-600 dark:text-amber-400">
                <span>
                  {t('boq.norm_unpriced_count', { defaultValue: 'Ресурси без цена' })}
                </span>
                <span>{explosion.totals.unpriced - unpricedCovered.length}</span>
              </div>
            )}
            {/* The hero: the единична цена this sheet produces - the same
                number the apply writes onto the position. */}
            <div className="flex items-center justify-between gap-2 mt-1 rounded bg-oe-blue/10 px-2 py-1.5">
              <span className="text-content-primary font-semibold">
                {t('boq.norm_sec_unit_rate', { defaultValue: 'Ед. цена без ДДС' })}
                <span className="text-content-tertiary font-normal">/{data.position.unit}</span>
              </span>
              <span className="text-base font-bold tabular-nums text-oe-blue">
                {formatCurrency(precedentView ? liveTotals.direct : unitRate, 'EUR')}
              </span>
            </div>
            {!precedentView && (
              <div className="text-xs text-content-tertiary/70">
                {t('boq.norm_sec_generic_note', {
                  defaultValue: 'общите надбавки на BOQ не се прилагат - в сила е анализът по СЕК',
                })}
              </div>
            )}
            {/* ── Приведени анализни цени ─────────────────────────────
                The committed KCC unit rate vs this analysis's total. The
                KCC price is never recomputed - the checkbox arms the
                conform and the apply click executes it. Количества and
                every ladder % stay byte-identical; only this row's stored
                rates/amounts rescale. Nothing reaches the norm library. */}
            {(() => {
              const kccRate = parseFloat(data.position.unit_rate ?? '');
              // The backend conforms the legal analysis total - the СЕК
              // ladder (ТСР/ДРТ/ДРМ/печалба) when Показатели are set, else
              // the generic markup ladder; a precedent's row sum is its
              // own price. Mirror the same number here so the delta the
              // operator confirms is the delta the server erases.
              const secRate = toNum(sec?.unit_rate);
              const hasLocalEdits = Object.keys(rates).length > 0;
              const analysisRate = precedentView
                ? liveTotals.direct
                : !hasLocalEdits && secRate > 0
                  ? secRate
                  : unitRate;
              if (!Number.isFinite(kccRate) || kccRate <= 0 || analysisRate <= 0) {
                return null;
              }
              const delta = analysisRate - kccRate;
              const deltaPct = (delta / kccRate) * 100;
              const matched = Math.abs(delta) < 0.005;
              return (
                <div
                  className={`mt-2 rounded-md border px-3 py-2 ${
                    matched
                      ? 'border-emerald-500/40 bg-emerald-500/5'
                      : 'border-amber-500/50 bg-amber-500/5'
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
                    <span className="text-content-secondary">
                      {t('boq.norm_kcc_price', { defaultValue: 'Цена по КСС' })}:{' '}
                      <span className="font-bold tabular-nums text-content-primary">
                        {formatCurrency(kccRate, 'EUR')}
                      </span>
                    </span>
                    <span className="text-content-secondary">
                      {t('boq.norm_analysis_total', { defaultValue: 'Анализ' })}:{' '}
                      <span className="font-bold tabular-nums text-content-primary">
                        {formatCurrency(analysisRate, 'EUR')}
                      </span>
                    </span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-xs font-bold tabular-nums ${
                        matched
                          ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400'
                          : 'bg-amber-500/15 text-amber-700 dark:text-amber-400'
                      }`}
                    >
                      {matched
                        ? t('boq.norm_matches_kcc', { defaultValue: 'СЪВПАДА' })
                        : `Δ ${delta >= 0 ? '+' : ''}${formatValue(deltaPct, 'number', { maximumFractionDigits: 1 })}%`}
                    </span>
                  </div>
                  {!matched && (
                    <label
                      className={`mt-2 flex items-start gap-2 text-xs cursor-pointer ${
                        !allPriced ? 'opacity-50 cursor-not-allowed' : ''
                      }`}
                      title={
                        !allPriced
                          ? t('boq.norm_scale_needs_priced', {
                              defaultValue:
                                'Първо въведете цени на всички редове - частичен анализ не може да се приведе.',
                            })
                          : undefined
                      }
                    >
                      <input
                        type="checkbox"
                        checked={scaleToKcc}
                        disabled={!allPriced}
                        onChange={(e) => setScaleToKcc(e.target.checked)}
                        className="mt-0.5 rounded"
                      />
                      <span className="text-content-secondary">
                        {t('boq.norm_scale_to_kcc', {
                          defaultValue:
                            'Приведи анализа към цената от КСС ({{rate}}) — променя само анализа на този ред; нормите в базата остават непроменени',
                          rate: formatCurrency(kccRate, 'EUR'),
                        })}
                      </span>
                    </label>
                  )}
                </div>
              );
            })()}
          </div>
        );
      })()}

      {applyError && (
        <p className="text-xs text-red-600 dark:text-red-400">{applyError}</p>
      )}
      {normDivergence && (
        <div className="rounded-md border border-amber-300 bg-amber-500/10 p-3 space-y-2">
          <p className="text-xs font-medium text-amber-700 dark:text-amber-300">
            {t('boq.divergence_pick_title', {
              defaultValue: 'Анализът носи две цени — коя да влезе на реда?',
            })}{' '}
            {normDivergence.precedent_name}
            {normDivergence.ratio &&
              ` · ${t('boq.divergence_ratio', { defaultValue: 'разлика' })} ×${normDivergence.ratio}`}
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => applyMutation.mutate('observed')}
              className="flex-1 px-3 py-2 text-left text-xs rounded-md border border-border-light hover:bg-surface-secondary/60"
              data-testid="norm-divergence-observed"
            >
              <span className="block font-medium text-content-primary">
                {t('boq.divergence_observed', { defaultValue: 'Оферираната цена' })}
              </span>
              <span className="block text-content-secondary">
                {normDivergence.observed_total}
              </span>
            </button>
            <button
              type="button"
              onClick={() => applyMutation.mutate('recipe')}
              className="flex-1 px-3 py-2 text-left text-xs rounded-md border border-border-light hover:bg-surface-secondary/60"
              data-testid="norm-divergence-recipe"
            >
              <span className="block font-medium text-content-primary">
                {normDivergence.basis === 'sec'
                  ? t('boq.divergence_sec', { defaultValue: 'Анализна цена с начисления' })
                  : t('boq.divergence_recipe', { defaultValue: 'Сумата на рецептата' })}
              </span>
              <span className="block text-content-secondary">
                {normDivergence.recipe_total}
              </span>
            </button>
            <button
              type="button"
              onClick={() => setNormDivergence(null)}
              className="px-2 text-xs text-content-secondary hover:text-content-primary"
            >
              {t('common.cancel', { defaultValue: 'Отказ' })}
            </button>
          </div>
        </div>
      )}
      {!allocationComplete && (
        <p className="text-xs text-amber-600 dark:text-amber-400">
          {t('boq.norm_elements_unallocated', {
            defaultValue:
              'Compound line: every work element needs its шифър before the analysis applies.',
          })}
        </p>
      )}
      {supplyUnresolved && (
        <p className="text-xs text-amber-600 dark:text-amber-400">
          {t('boq.norm_supply_unresolved', {
            defaultValue:
              'The line declares доставка - pick a delivered-object card or check "price it elsewhere".',
          })}
        </p>
      )}
      {/* Unpriced rows no longer block the apply - the operator is
          sovereign. The warning stays so the partial split is a
          deliberate choice, not a surprise. */}
      {!allPriced && (
        <p className="text-xs text-amber-600 dark:text-amber-400">
          {t('boq.norm_apply_warns_unpriced', {
            defaultValue:
              '{{n}} rows have no rate - the apply writes them into the audit unpriced; fill them in the recipe split after.',
            n: explosion.totals.unpriced - unpricedCovered.length,
          })}
        </p>
      )}
      {applyNotice && (
        <p className="text-xs text-amber-600 dark:text-amber-400">{applyNotice}</p>
      )}

      <div className="flex items-center justify-between gap-3 pt-1">
        <label className="flex items-center gap-1.5 text-xs text-content-secondary">
          <input
            type="checkbox"
            checked={setUnitRate}
            onChange={(e) => setSetUnitRate(e.target.checked)}
            className="rounded"
          />
          {t('boq.norm_set_unit_rate', { defaultValue: 'Write derived rate onto the position' })}
        </label>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            disabled={
              (!precedentView && !allocationComplete) ||
              supplyUnresolved ||
              applyMutation.isPending
            }
            title={
              !allPriced
                ? t('boq.norm_apply_warns_unpriced', {
                    defaultValue:
                      '{{n}} rows have no rate - the apply writes them into the audit unpriced; fill them in the recipe split after.',
                    n: explosion.totals.unpriced - unpricedCovered.length,
                  })
                : undefined
            }
            onClick={() => applyMutation.mutate()}
            className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-oe-blue text-white hover:bg-oe-blue/90 disabled:opacity-50 transition-colors"
          >
            {applyMutation.isPending ? (
              <Loader2 size={13} className="animate-spin" />
            ) : (
              <Check size={13} />
            )}
            {scaleToKcc
              ? t('boq.norm_apply_scaled', {
                  defaultValue: 'Приложи и приведи към {{rate}}',
                  rate: formatCurrency(
                    parseFloat(data.position.unit_rate ?? '0'),
                    'EUR',
                  ),
                })
              : t('boq.norm_apply', { defaultValue: 'Apply analysis' })}
          </button>
          {onNextUnnormed && (
            <button
              type="button"
              disabled={
                (!precedentView && !allocationComplete) ||
                supplyUnresolved ||
                applyMutation.isPending
              }
              onClick={async () => {
                await applyMutation.mutateAsync();
                onNextUnnormed();
              }}
              title="Приложи анализа и премини веднага към следващата позиция без норма"
              className="flex items-center gap-1 px-3 py-1.5 text-xs font-bold rounded-md bg-emerald-600 text-white hover:bg-emerald-500 disabled:opacity-50 transition-colors"
            >
              Приложи и следваща ⏭
            </button>
          )}
        </div>
      </div>
      </>
      )}

      <NormHubDialog
        open={hub.open}
        positionId={positionId}
        lineDesc={data.position.description}
        lineUnit={data.position.unit}
        books={normBooks.data?.books ?? []}
        onPickNorm={(j) => {
          if (hub.applyTo === null) {
            setJifwr(j);
            setSupplyPick(null);
            setSupplySkipped(true);
            setSupplyQty('');
          } else {
            setElemPicks((p) => ({ ...p, [hub.applyTo!]: j }));
          }
          setRates({});
          setCardCodes({});
          setApplyError(null);
          setApplyNotice(null);
        }}
        onPickPrecedent={(id) => applyPrecedentMutation.mutate(id)}
        onClose={() => setHub({ open: false, applyTo: null })}
      />

      <NormEditorModal
        open={normEditor.open}
        lineDesc={data.position.description}
        lineUnit={data.position.unit}
        books={normBooks.data?.books ?? []}
        editJifwr={normEditor.jifwr}
        defaultBookId={
          bookOverride > 0
            ? bookOverride
            : data.anchored_books?.[0]?.book_id
        }
        onClose={() => setNormEditor({ open: false, applyTo: null })}
        onSaved={(d) => {
          if (!normEditor.jifwr) {
            // Created norm → straight onto the pick slot it was
            // launched for.
            if (normEditor.applyTo === null) {
              setJifwr(d.jifwr);
            } else {
              setElemPicks((p) => ({ ...p, [normEditor.applyTo!]: d.jifwr }));
            }
            setRates({});
            setCardCodes({});
          }
          setNormEditor({ open: false, applyTo: null });
        }}
        onDeleted={(j) => {
          if (jifwr === j) setJifwr(null);
          setElemPicks((p) =>
            Object.fromEntries(
              Object.entries(p).filter(([, v]) => v !== j),
            ),
          );
          setNormEditor({ open: false, applyTo: null });
        }}
      />
    </div>
  );
}
