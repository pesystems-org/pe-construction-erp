// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Bulgarian Construction Linear Schedule (Линеен календарен график на СМР)
 *
 * Implements the full specification from C:\lab\idiot\Lineargraph:
 * 1. Classic Bulgarian Tender Linear Schedule table + Gantt (1.png, 3.jpg, 5.jpg, 7.png):
 *    - Columns: ID | Код | СМР / Дейност (с обосновка) | Дни | Начало | Край | Раб. | Часове | Стойност (EUR)
 *    - Summary bracket bars (Етап with downward end-caps), Critical Path bars (Критичен път in red),
 *      standard task bars (Задача in blue), Milestone diamonds (Събитие — Акт 2 / Акт 14 / Акт 15),
 *      inline crew & machinery callouts on bars (Работник[6]; БАГЕР[1]), SVG dependency arrows,
 *      and official bottom Legend (ЛЕГЕНДА).
 * 2. Synchronized Time-Phased Resource Rows & Histograms (4.webp & 5.jpg):
 *    - Period-by-period rows under the Gantt: Работници (бр.), Часове (ч.ч.), Механизация (мсм), Разходи (EUR)
 *    - Диаграма на работната ръка (Workforce histogram with Peak & Средно Раб. line)
 *    - Диаграма на механизацията (Machinery histogram with equipment breakdown)
 *    - График на часовете и разходите (Labor hours & EUR cashflow chart)
 * 3. Two Generation Paths + Natural-Language Refinement (Линейният график в строителството.txt):
 *    - Path A: ИИ / Шаблонно генериране от текстово описание + 4 готови примера + оранжево копче «Генерирай график»
 *    - Path B: Автоматично генериране директно от КСС / Оферта (Обобщен по СМР етапи / По раздели / Подробен)
 *    - Режим „Доуточняване" (e.g. „увеличи всички зидарийни задачи с 3 дни")
 * 4. Multi-format Bulgarian Tender Export:
 *    - Two-sheet styled Excel (.xlsx) with colored Gantt cells + embedded Excel BarCharts
 *    - MS Project XML (.xml)
 */

import { useState, useMemo, useRef } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import {
  Sparkles,
  FileBarChart,
  Wand2,
  Download,
  Users,
  Truck,
  Clock,
  Euro,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Diamond,
  Info,
  Printer,
  Table2,
  BarChart3,
} from 'lucide-react';
import { Card, Badge, Button } from '@/shared/ui';
import { apiGet, getErrorMessage } from '@/shared/lib/api';
import { useToastStore } from '@/stores/useToastStore';
import {
  scheduleApi,
  type Activity,
  type LinearScheduleAnalytics,
} from './api';
import { refreshAfterGenerate } from './generateWindow';

interface LinearScheduleBgPanelProps {
  scheduleId: string;
  scheduleName: string;
  projectId: string;
  projectName?: string;
  scheduleStartDate?: string | null;
  scheduleEndDate?: string | null;
  activities: Activity[];
  criticalActivityIds?: Set<string>;
  onSelectActivity?: (activityId: string) => void;
}

interface BOQItemLite {
  id: string;
  project_id: string;
  name: string;
  description: string;
  status: string;
}

const TEXT_PRESETS: Array<{
  key: 'new_house' | 'apartment_renovation' | 'residential_building' | 'infrastructure_vik';
  label: string;
  prompt: string;
  months: number;
}> = [
  {
    key: 'new_house',
    label: 'Нова къща',
    prompt:
      'Двуетажна еднофамилна къща 180 кв.м., монолитна конструкция, скатен покрив, фасадна топлоизолация, вътрешни ВиК, Електро и ОВК инсталации, довършителни работи и вертикална планировка, започваме април, срок 8 месеца, района на София.',
    months: 8,
  },
  {
    key: 'apartment_renovation',
    label: 'Ремонт на апартамент / сграда',
    prompt:
      'Основен вътрешен ремонт и преустройство на обект 120 кв.м. — демонтажни работи, подмяна на ВиК и Електро инсталации, гипсокартон, замазки, шпакловка, боядисване, фаянс и гранитогрес, монтаж на врати, срок 3 месеца.',
    months: 3,
  },
  {
    key: 'residential_building',
    label: 'Жилищна / Обществена сграда',
    prompt:
      'Нова многофамилна жилищна/обществена сграда с РЗП 1800 кв.м. на 5 етажа със сутерен, монолитна конструкция, тухлена зидария, покривна хидроизолация, фасадна система, пълен комплекс ВиК, Електро, ОДФ и ОВК инсталации и благоустрояване, срок 14 месеца.',
    months: 14,
  },
  {
    key: 'infrastructure_vik',
    label: 'Инженерна инфраструктура / ВиК',
    prompt:
      'Реконструкция на улична водопроводна и канализационна мрежа и възстановяване на пътна и тротоарна асфалтова настилка с дължина 850 м, ревизионни шахти, сградни отклонения, хидравлични изпитвания и видеоинспекция, срок 5 месеца.',
    months: 5,
  },
];

const QUICK_REFINEMENTS = [
  'Увеличи всички зидарийни задачи с 3 дни',
  'Добави 2 работници на кофраж и бетон',
  'Съкрати довършителните работи с 15%',
  'Увеличи земните работи с 2 дни',
  'Измести началото на графика с 7 дни',
];

function parseIsoMs(s: string): number {
  const clean = (s || '').slice(0, 10);
  const t = Date.parse(`${clean}T00:00:00Z`);
  return Number.isNaN(t) ? Date.now() : t;
}

function fmtBgDate(s: string): string {
  const clean = (s || '').slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(clean)) return s || '—';
  const [y, m, d] = clean.split('-');
  return `${d}.${m}.${(y ?? '').slice(2)}`;
}

function fmtNum(n: number | undefined | null, decimals = 0): string {
  const val = Number(n ?? 0);
  if (!Number.isFinite(val)) return '0';
  return val.toLocaleString('bg-BG', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

export function LinearScheduleBgPanel({
  scheduleId,
  scheduleName,
  projectId,
  projectName,
  scheduleStartDate,
  activities,
  criticalActivityIds,
  onSelectActivity,
}: LinearScheduleBgPanelProps) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const addToast = useToastStore((s) => s.addToast);

  // Generator studio state
  const [studioTab, setStudioTab] = useState<'boq' | 'text' | 'refine'>(
    activities.length === 0 ? 'boq' : 'refine',
  );
  const [textPrompt, setTextPrompt] = useState(TEXT_PRESETS[0]!.prompt);
  const [selectedPreset, setSelectedPreset] = useState<
    'new_house' | 'apartment_renovation' | 'residential_building' | 'infrastructure_vik' | null
  >('new_house');
  const [genStartDate, setGenStartDate] = useState(
    () => scheduleStartDate?.slice(0, 10) || new Date().toISOString().slice(0, 10),
  );
  // null = automatic: durations come from the КСС quantities and norms, no imposed total
  // (legal review 2026-11-17 - a term is the tender's or the bidder's, never a static default).
  const [genDurationDays, setGenDurationDays] = useState<number | null>(null);
  const [selectedBoqId, setSelectedBoqId] = useState<string>('');
  const [groupingMode, setGroupingMode] = useState<'smr_phases' | 'boq_sections' | 'detailed'>('smr_phases');
  const [refineInstruction, setRefineInstruction] = useState('');

  // Display options
  const [bucketMode, setBucketMode] = useState<'auto' | 'day' | 'week' | 'month'>('auto');
  const [showRationale, setShowRationale] = useState<boolean>(true);
  const [showBarResourceLabels, setShowBarResourceLabels] = useState<boolean>(true);
  const [collapsedSummaries, setCollapsedSummaries] = useState<Set<string>>(new Set());
  const [exportingXlsx, setExportingXlsx] = useState(false);

  // Fetch project BOQs
  const { data: projectBoqs } = useQuery({
    queryKey: ['boqs', projectId],
    queryFn: () => apiGet<BOQItemLite[]>(`/v1/boq/boqs/?project_id=${projectId}`),
    enabled: !!projectId,
  });

  const resolvedBoqId = selectedBoqId || projectBoqs?.[0]?.id || '';

  // Fetch synchronized Workforce / Machinery / Hours / Cost analytics
  const { data: analytics } = useQuery<LinearScheduleAnalytics>({
    queryKey: ['linear-analytics', scheduleId, bucketMode, activities.length],
    queryFn: () => scheduleApi.getLinearAnalytics(scheduleId, bucketMode),
    enabled: !!scheduleId && activities.length > 0,
  });

  // Mutations
  const generateFromBoqMut = useMutation({
    mutationFn: async () => {
      if (!resolvedBoqId) throw new Error('Моля, изберете КСС от списъка.');
      if (activities.length > 0) {
        await scheduleApi.clearActivities(scheduleId);
      }
      if (genStartDate) {
        await scheduleApi.updateSchedule(scheduleId, { start_date: genStartDate });
      }
      await scheduleApi.generateFromBOQ(
        scheduleId,
        resolvedBoqId,
        genDurationDays != null ? Math.max(14, genDurationDays) : undefined,
        groupingMode,
      );
      await scheduleApi.calculateCPM(scheduleId);
    },
    onSuccess: async () => {
      await refreshAfterGenerate(queryClient, scheduleId);
      await queryClient.invalidateQueries({ queryKey: ['linear-analytics', scheduleId] });
      setStudioTab('refine');
      addToast({
        type: 'success',
        title: 'Линейният график е генериран от КСС',
        message: 'Етапите, продължителностите, работната ръка, механизацията и критичният път са изчислени.',
      });
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: 'Грешка при генериране от КСС',
        message: getErrorMessage(err),
      });
    },
  });

  const generateFromTextMut = useMutation({
    mutationFn: async () => {
      await scheduleApi.generateFromText(scheduleId, {
        description: textPrompt,
        preset: selectedPreset,
        start_date: genStartDate,
        ...(genDurationDays != null ? { total_project_days: Math.max(14, genDurationDays) } : {}),
        replace_existing: true,
      });
    },
    onSuccess: async () => {
      await refreshAfterGenerate(queryClient, scheduleId);
      await queryClient.invalidateQueries({ queryKey: ['linear-analytics', scheduleId] });
      setStudioTab('refine');
      addToast({
        type: 'success',
        title: 'Линейният график е генериран от описанието',
        message: 'Фазите, бригадите, механизацията и критичният път са валидирани.',
      });
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: 'Грешка при генериране на график',
        message: getErrorMessage(err),
      });
    },
  });

  const refineMut = useMutation({
    mutationFn: (instruction: string) => scheduleApi.refineSchedule(scheduleId, instruction),
    onSuccess: async (res) => {
      await refreshAfterGenerate(queryClient, scheduleId);
      await queryClient.invalidateQueries({ queryKey: ['linear-analytics', scheduleId] });
      setRefineInstruction('');
      addToast({
        type: 'success',
        title: 'Графикът е пренареден успешно',
        message: res.summary_bg,
      });
    },
    onError: (err) => {
      addToast({
        type: 'error',
        title: 'Грешка при доуточняване',
        message: getErrorMessage(err),
      });
    },
  });

  // Visible rows (respecting collapsed summary bars)
  const visibleActivities = useMemo(() => {
    if (collapsedSummaries.size === 0) return activities;
    return activities.filter((a) => !a.parent_id || !collapsedSummaries.has(a.parent_id));
  }, [activities, collapsedSummaries]);

  // Timeline geometry
  const timelineBounds = useMemo(() => {
    const periods = analytics?.periods ?? [];
    if (periods.length > 0) {
      const startMs = parseIsoMs(periods[0]!.start_date);
      const endMs = parseIsoMs(periods[periods.length - 1]!.end_date) + 86_400_000;
      return { startMs, endMs, spanMs: Math.max(86_400_000, endMs - startMs) };
    }
    if (activities.length === 0) {
      const now = Date.now();
      return { startMs: now, endMs: now + 30 * 86_400_000, spanMs: 30 * 86_400_000 };
    }
    const starts = activities.map((a) => parseIsoMs(a.start_date));
    const ends = activities.map((a) => parseIsoMs(a.end_date) + 86_400_000);
    const minS = Math.min(...starts);
    const maxE = Math.max(...ends);
    return { startMs: minS, endMs: maxE, spanMs: Math.max(86_400_000, maxE - minS) };
  }, [analytics, activities]);

  // Group periods by Month for the top header tier (М1, М2, М3... like 1.png & 3.jpg)
  const monthGroups = useMemo(() => {
    const periods = analytics?.periods ?? [];
    if (periods.length === 0) return [];
    const groups: Array<{ label: string; count: number }> = [];
    for (const p of periods) {
      const ym = p.start_date.slice(0, 7); // YYYY-MM
      const [y, m] = ym.split('-');
      const mLabel = `М${groups.length + 1} (${m}.${y?.slice(2)})`;
      const last = groups[groups.length - 1];
      if (last && last.label.endsWith(`(${m}.${y?.slice(2)})`)) {
        last.count += 1;
      } else {
        groups.push({ label: mLabel, count: 1 });
      }
    }
    return groups;
  }, [analytics]);

  const toggleSummary = (id: string) => {
    setCollapsedSummaries((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleExportXlsx = async () => {
    try {
      setExportingXlsx(true);
      const safe = (scheduleName || 'Lineen_Grafik').replace(/\s+/g, '_');
      await scheduleApi.exportLinearXlsx(scheduleId, `Линеен_График_${safe}.xlsx`, bucketMode);
      addToast({
        type: 'success',
        title: 'Експортиран Линеен График (.xlsx)',
        message: 'Файлът съдържа Линеен график + Диаграма на работната ръка и механизацията.',
      });
    } catch (err) {
      addToast({
        type: 'error',
        title: 'Грешка при експорт',
        message: getErrorMessage(err),
      });
    } finally {
      setExportingXlsx(false);
    }
  };

  const periods = analytics?.periods ?? [];
  // Wide canvas on purpose: % bars stay thin on long schedules, so the
  // timeline overflows and becomes scrollable/draggable instead of
  // compressing 1-2 day tasks into invisible slivers.
  const colWidthPx = periods.length > 28 ? 96 : periods.length > 16 ? 120 : 150;
  const timelineMinWidth = Math.max(640, periods.length * colWidthPx);

  // Mouse-drag panning for the Gantt canvas (click still works — a <5px
  // move is treated as a click, not a drag).
  const tlScrollRef = useRef<HTMLDivElement>(null);
  const tlDragRef = useRef<{ x: number; left: number; moved: boolean } | null>(null);
  const tlJustDraggedRef = useRef(false);
  const onTimelineMouseDown = (e: React.MouseEvent<HTMLDivElement>) => {
    const el = tlScrollRef.current;
    if (!el) return;
    tlDragRef.current = { x: e.clientX, left: el.scrollLeft, moved: false };
  };
  const onTimelineMouseMove = (e: React.MouseEvent<HTMLDivElement>) => {
    const el = tlScrollRef.current;
    const d = tlDragRef.current;
    if (!el || !d) return;
    const dx = e.clientX - d.x;
    if (Math.abs(dx) > 4 && !d.moved) {
      d.moved = true;
      el.style.cursor = 'grabbing';
      el.style.userSelect = 'none';
    }
    if (d.moved) {
      e.preventDefault();
      el.scrollLeft = d.left - dx;
    }
  };
  const endTimelineDrag = () => {
    const el = tlScrollRef.current;
    if (tlDragRef.current?.moved) tlJustDraggedRef.current = true;
    tlDragRef.current = null;
    if (el) {
      el.style.cursor = '';
      el.style.userSelect = '';
    }
  };

  return (
    <div className="space-y-5" data-testid="linear-schedule-bg-panel">
      {/* ── 1. GENERATOR & REFINEMENT STUDIO ─────────────────────────────── */}
      <Card padding="md" className="border-2 border-border-light bg-surface-primary shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border-light pb-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-amber-500/15 text-amber-600 dark:text-amber-400">
              <Sparkles size={18} />
            </div>
            <div>
              <h2 className="text-base font-bold text-content-primary">
                Генератор на Линеен Календарен График (БГ СМР)
              </h2>
              <p className="text-xs text-content-secondary">
                Автоматично преобразуване от КСС в технологична последователност СМР, генериране от текст с 4 шаблона и режим „Доуточняване“
              </p>
            </div>
          </div>

          <div className="flex items-center gap-1.5 rounded-xl border border-border-light bg-surface-secondary/60 p-1">
            <button
              type="button"
              onClick={() => setStudioTab('boq')}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition-all ${
                studioTab === 'boq'
                  ? 'bg-oe-blue text-white shadow-sm'
                  : 'text-content-secondary hover:text-content-primary'
              }`}
            >
              <FileBarChart size={14} />
              От КСС / Оферта
            </button>
            <button
              type="button"
              onClick={() => setStudioTab('text')}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition-all ${
                studioTab === 'text'
                  ? 'bg-amber-600 text-white shadow-sm'
                  : 'text-content-secondary hover:text-content-primary'
              }`}
            >
              <Sparkles size={14} />
              От текстово описание
            </button>
            {activities.length > 0 && (
              <button
                type="button"
                onClick={() => setStudioTab('refine')}
                className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition-all ${
                  studioTab === 'refine'
                    ? 'bg-emerald-600 text-white shadow-sm'
                    : 'text-content-secondary hover:text-content-primary'
                }`}
              >
                <Wand2 size={14} />
                Режим „Доуточняване“
              </button>
            )}
          </div>
        </div>

        {/* Studio Tab 1: Generate directly from BOQ (КСС) */}
        {studioTab === 'boq' && (
          <div className="mt-4 space-y-4">
            <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
              <div className="md:col-span-2">
                <label className="mb-1 block text-xs font-semibold text-content-primary">
                  Изходна Количествено-стойностна сметка (КСС)
                </label>
                <select
                  value={resolvedBoqId}
                  onChange={(e) => setSelectedBoqId(e.target.value)}
                  className="h-10 w-full rounded-lg border border-border bg-surface-primary px-3 text-sm font-medium text-content-primary focus:border-oe-blue focus:outline-none"
                >
                  {!projectBoqs || projectBoqs.length === 0 ? (
                    <option value="">Няма налични КСС в този проект</option>
                  ) : (
                    projectBoqs.map((b) => (
                      <option key={b.id} value={b.id}>
                        {b.name} ({b.status})
                      </option>
                    ))
                  )}
                </select>
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-content-primary">
                  Технологично групиране на СМР
                </label>
                <select
                  value={groupingMode}
                  onChange={(e) =>
                    setGroupingMode(e.target.value as 'smr_phases' | 'boq_sections' | 'detailed')
                  }
                  className="h-10 w-full rounded-lg border border-border bg-surface-primary px-3 text-sm font-medium text-content-primary focus:border-oe-blue focus:outline-none"
                >
                  <option value="smr_phases">
                    Обобщен по етапи и части СМР (Препоръчително)
                  </option>
                  <option value="boq_sections">По раздели от КСС</option>
                  <option value="detailed">Подробен (всяка позиция от КСС)</option>
                </select>
              </div>

              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-content-primary">
                    Начална дата (Акт 2)
                  </label>
                  <input
                    type="date"
                    value={genStartDate}
                    onChange={(e) => setGenStartDate(e.target.value)}
                    className="h-10 w-full rounded-lg border border-border bg-surface-primary px-2.5 text-sm text-content-primary"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-semibold text-content-primary">
                    Срок (кал. дни)
                  </label>
                  <input
                    type="number"
                    min={14}
                    max={3650}
                    value={genDurationDays ?? ''}
                    placeholder="авто"
                    title="Празно = продължителностите се извеждат от количествата и нормите по КСС"
                    onChange={(e) => setGenDurationDays(e.target.value === '' ? null : Math.max(14, Number(e.target.value) || 14))}
                    className="h-10 w-full rounded-lg border border-border bg-surface-primary px-2.5 text-sm font-semibold text-content-primary"
                  />
                </div>
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <p className="text-xs text-content-secondary">
                Автоматично подрежда дейностите в технологична последователност (Акт 2 → Земни → Груб строеж / Акт 14 → Покрив → Фасада → ВиК/Електро/ОВК → Довършителни → Благоустрояване / Акт 15) и изчислява работници, часове и механизация.
              </p>
              <Button
                variant="primary"
                icon={<FileBarChart size={16} />}
                loading={generateFromBoqMut.isPending}
                disabled={!resolvedBoqId}
                onClick={() => generateFromBoqMut.mutate()}
              >
                Генерирай Линеен График от КСС
              </Button>
            </div>
          </div>
        )}

        {/* Studio Tab 2: Generate from Text Description (with 4 Presets + Orange Button) */}
        {studioTab === 'text' && (
          <div className="mt-4 space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-semibold text-content-secondary">
                Предварителни шаблони:
              </span>
              {TEXT_PRESETS.map((pr) => (
                <button
                  key={pr.key}
                  type="button"
                  onClick={() => {
                    setSelectedPreset(pr.key);
                    setTextPrompt(pr.prompt);
                    setGenDurationDays(pr.months * 30);
                  }}
                  className={`rounded-full border px-3 py-1 text-xs font-semibold transition-all ${
                    selectedPreset === pr.key
                      ? 'border-amber-500 bg-amber-500/15 text-amber-700 dark:text-amber-300'
                      : 'border-border-light bg-surface-secondary text-content-secondary hover:text-content-primary'
                  }`}
                >
                  {pr.label} ({pr.months} мес.)
                </button>
              ))}
            </div>

            <textarea
              rows={3}
              value={textPrompt}
              onChange={(e) => setTextPrompt(e.target.value)}
              placeholder="Напр.: Двуетажна еднофамилна къща 180 кв.м., монолитна конструкция, започваме април, срок 8 месеца, района на София..."
              className="w-full rounded-xl border border-border bg-surface-primary p-3 text-sm text-content-primary focus:border-amber-500 focus:outline-none focus:ring-2 focus:ring-amber-500/20"
            />

            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-3">
                <div className="flex items-center gap-2">
                  <label className="text-xs font-semibold text-content-secondary">Начало:</label>
                  <input
                    type="date"
                    value={genStartDate}
                    onChange={(e) => setGenStartDate(e.target.value)}
                    className="h-9 rounded-lg border border-border bg-surface-primary px-2.5 text-xs font-medium text-content-primary"
                  />
                </div>
                <div className="flex items-center gap-2">
                  <label className="text-xs font-semibold text-content-secondary">Срок (дни):</label>
                  <input
                    type="number"
                    min={14}
                    max={3650}
                    value={genDurationDays ?? ''}
                    placeholder="авто"
                    title="Празно = продължителностите се извеждат от количествата и нормите по КСС"
                    onChange={(e) => setGenDurationDays(e.target.value === '' ? null : Math.max(14, Number(e.target.value) || 14))}
                    className="h-9 w-24 rounded-lg border border-border bg-surface-primary px-2.5 text-xs font-semibold text-content-primary"
                  />
                </div>
              </div>

              <button
                type="button"
                disabled={generateFromTextMut.isPending || !textPrompt.trim()}
                onClick={() => generateFromTextMut.mutate()}
                className="inline-flex items-center gap-2 rounded-xl bg-amber-600 px-5 py-2.5 text-sm font-bold text-white shadow-md transition-all hover:bg-amber-500 disabled:opacity-50"
              >
                <Sparkles size={16} />
                {generateFromTextMut.isPending ? 'Генериране...' : 'Генерирай график'}
              </button>
            </div>
          </div>
        )}

        {/* Studio Tab 3: Natural-Language Refinement (Режим „Доуточняване") */}
        {studioTab === 'refine' && (
          <div className="mt-4 space-y-3">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-xs font-semibold text-content-secondary">Бързи инструкции:</span>
              {QUICK_REFINEMENTS.map((q) => (
                <button
                  key={q}
                  type="button"
                  onClick={() => {
                    setRefineInstruction(q);
                    refineMut.mutate(q);
                  }}
                  className="rounded-full border border-border-light bg-surface-secondary/70 px-2.5 py-1 text-xs font-medium text-content-secondary transition-colors hover:border-emerald-500/50 hover:text-content-primary"
                >
                  {q}
                </button>
              ))}
            </div>

            <form
              onSubmit={(e) => {
                e.preventDefault();
                if (refineInstruction.trim()) refineMut.mutate(refineInstruction.trim());
              }}
              className="flex flex-col gap-2 sm:flex-row"
            >
              <input
                type="text"
                value={refineInstruction}
                onChange={(e) => setRefineInstruction(e.target.value)}
                placeholder="Напишете инструкция, напр. „увеличи всички зидарийни задачи с 3 дни“ или „добави 2 работници на кофраж и бетон“..."
                className="h-10 flex-1 rounded-xl border border-border bg-surface-primary px-3.5 text-sm text-content-primary focus:border-emerald-600 focus:outline-none"
              />
              <Button
                variant="primary"
                type="submit"
                icon={<Wand2 size={15} />}
                loading={refineMut.isPending}
                disabled={!refineInstruction.trim()}
              >
                Доуточни графика
              </Button>
            </form>
          </div>
        )}
      </Card>

      {activities.length === 0 ? (
        <Card padding="lg" className="text-center">
          <p className="text-base font-semibold text-content-primary">
            Линейният график все още няма генерирани СМР задачи
          </p>
          <p className="mt-1 text-sm text-content-secondary">
            Използвайте панела горе, за да генерирате готов Линеен график директно от КСС или от текстово описание за секунди.
          </p>
        </Card>
      ) : (
        <>
          {/* ── 2. KPI & SCHEDULE COMPLIANCE STRIP (Sensei / Tender KPIs) ── */}
          {analytics && (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
              <Card padding="sm" className="border border-border-light">
                <div className="flex items-center gap-2 text-xs font-semibold text-content-secondary">
                  <Clock size={14} className="text-oe-blue" />
                  Общ срок на СМР
                </div>
                <p className="mt-1 text-lg font-bold tabular-nums text-content-primary">
                  {analytics.working_days} раб. дни
                </p>
                <p className="text-2xs text-content-tertiary">
                  {analytics.calendar_days} кал. дни ({fmtBgDate(analytics.start_date)} – {fmtBgDate(analytics.end_date)})
                </p>
              </Card>

              <Card padding="sm" className="border border-border-light">
                <div className="flex items-center gap-2 text-xs font-semibold text-content-secondary">
                  <Users size={14} className="text-emerald-600" />
                  Работна ръка (Раб.)
                </div>
                <p className="mt-1 text-lg font-bold tabular-nums text-content-primary">
                  Средно {fmtNum(analytics.avg_workers, 1)} раб.
                </p>
                <p className="text-2xs text-content-tertiary">
                  Пик: <strong>{analytics.peak_workers}</strong> работници/ден
                </p>
              </Card>

              <Card padding="sm" className="border border-border-light">
                <div className="flex items-center gap-2 text-xs font-semibold text-content-secondary">
                  <BarChart3 size={14} className="text-amber-600" />
                  Трудови часове
                </div>
                <p className="mt-1 text-lg font-bold tabular-nums text-content-primary">
                  {fmtNum(analytics.total_labor_hours, 0)} ч.ч.
                </p>
                <p className="text-2xs text-content-tertiary">
                  По норми за труд (8 ч./ден)
                </p>
              </Card>

              <Card padding="sm" className="border border-border-light">
                <div className="flex items-center gap-2 text-xs font-semibold text-content-secondary">
                  <Truck size={14} className="text-purple-600" />
                  Механизация
                </div>
                <p className="mt-1 text-lg font-bold tabular-nums text-content-primary">
                  {fmtNum(analytics.total_machinery_shifts, 0)} мсм
                </p>
                <p className="text-2xs text-content-tertiary">
                  Пик: <strong>{analytics.peak_machinery}</strong> машини/ден
                </p>
              </Card>

              <Card padding="sm" className="border border-border-light">
                <div className="flex items-center gap-2 text-xs font-semibold text-content-secondary">
                  <Euro size={14} className="text-oe-blue" />
                  Планирана стойност
                </div>
                <p className="mt-1 text-lg font-bold tabular-nums text-content-primary">
                  {fmtNum(analytics.total_cost_eur, 2)} €
                </p>
                <p className="text-2xs text-content-tertiary">
                  Критичен път: <strong>{analytics.critical_tasks_count}</strong> задачи
                </p>
              </Card>

              <Card padding="sm" className="border border-emerald-500/30 bg-emerald-500/5">
                <div className="flex items-center justify-between text-xs font-semibold text-emerald-700 dark:text-emerald-300">
                  <span className="flex items-center gap-1">
                    <CheckCircle2 size={14} />
                    Валидация СМР
                  </span>
                  <Badge variant="success" size="sm">
                    {analytics.compliance_score_pct}%
                  </Badge>
                </div>
                <div className="mt-1.5 space-y-0.5">
                  {analytics.compliance_checks.slice(0, 2).map((chk) => (
                    <p key={chk.code} className="truncate text-2xs text-content-secondary" title={chk.detail_bg}>
                      {chk.passed ? '✓' : '⚠'} {chk.detail_bg}
                    </p>
                  ))}
                </div>
              </Card>
            </div>
          )}

          {/* ── 3. CLASSIC BULGARIAN CONSTRUCTION LINEAR GANTT (1.png / 3.jpg / 5.jpg) ── */}
          <Card padding="none" className="overflow-hidden border-2 border-slate-300 dark:border-slate-700 shadow-md">
            {/* Official Bulgarian Tender Title Header Bar */}
            <div className="flex flex-wrap items-center justify-between gap-3 bg-slate-900 px-4 py-3 text-white">
              <div>
                <div className="flex items-center gap-2">
                  <span className="rounded bg-amber-500 px-2 py-0.5 text-2xs font-black uppercase tracking-wider text-slate-950">
                    ЛИНЕЕН ГРАФИК
                  </span>
                  <h3 className="text-sm font-bold tracking-wide sm:text-base">
                    ОБЕКТ: „{projectName || scheduleName}“ — {scheduleName}
                  </h3>
                </div>
                {analytics && (
                  <p className="mt-0.5 text-xs text-slate-300">
                    Начало: <strong>{fmtBgDate(analytics.start_date)}</strong> &middot; Край:{' '}
                    <strong>{fmtBgDate(analytics.end_date)}</strong> &middot; Работни дни:{' '}
                    <strong>{analytics.working_days} дни</strong> &middot; Средно работници:{' '}
                    <strong>Средно {fmtNum(analytics.avg_workers, 0)} бр.</strong> (Пик {analytics.peak_workers} бр.)
                  </p>
                )}
              </div>

              {/* Toolbar inside title banner */}
              <div className="flex flex-wrap items-center gap-2">
                <div className="flex items-center rounded-lg bg-slate-800 p-0.5 text-xs">
                  {(
                    [
                      { key: 'auto', label: 'Авто' },
                      { key: 'day', label: 'Дни' },
                      { key: 'week', label: 'Седмици' },
                      { key: 'month', label: 'Месеци' },
                    ] as const
                  ).map((b) => (
                    <button
                      key={b.key}
                      type="button"
                      onClick={() => setBucketMode(b.key)}
                      className={`rounded-md px-2.5 py-1 font-semibold transition-colors ${
                        bucketMode === b.key
                          ? 'bg-oe-blue text-white'
                          : 'text-slate-300 hover:text-white'
                      }`}
                    >
                      {b.label}
                    </button>
                  ))}
                </div>

                <button
                  type="button"
                  onClick={() => setShowRationale((v) => !v)}
                  className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-colors ${
                    showRationale
                      ? 'border-amber-400/60 bg-amber-500/20 text-amber-200'
                      : 'border-slate-700 bg-slate-800 text-slate-300'
                  }`}
                  title="Покажи технологичната обосновка под всяка задача"
                >
                  <Info size={13} />
                  Обосновка
                </button>

                <button
                  type="button"
                  onClick={() => setShowBarResourceLabels((v) => !v)}
                  className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-colors ${
                    showBarResourceLabels
                      ? 'border-emerald-400/60 bg-emerald-500/20 text-emerald-200'
                      : 'border-slate-700 bg-slate-800 text-slate-300'
                  }`}
                  title="Покажи Работник[...] и Механизация[...] до всяка лента в графика"
                >
                  <Users size={13} />
                  Бригади/Мех.
                </button>

                <button
                  type="button"
                  onClick={handleExportXlsx}
                  disabled={exportingXlsx}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-bold text-white shadow hover:bg-emerald-500 disabled:opacity-50"
                >
                  <Download size={14} />
                  {exportingXlsx ? 'Експорт...' : 'Експорт Excel (.xlsx)'}
                </button>

                <button
                  type="button"
                  onClick={() =>
                    scheduleApi.exportMspXml(
                      scheduleId,
                      `Schedule_${scheduleName.replace(/\s+/g, '_')}.xml`,
                    )
                  }
                  className="inline-flex items-center gap-1 rounded-lg border border-slate-600 bg-slate-800 px-2.5 py-1.5 text-xs font-semibold text-slate-200 hover:bg-slate-700"
                >
                  <Download size={13} />
                  MS Project XML
                </button>

                <button
                  type="button"
                  onClick={() => window.print()}
                  className="inline-flex items-center gap-1 rounded-lg border border-slate-600 bg-slate-800 px-2.5 py-1.5 text-xs font-semibold text-slate-200 hover:bg-slate-700"
                >
                  <Printer size={13} />
                  Печат
                </button>
              </div>
            </div>

            {/* Split Table + Synchronized Timeline Scroll Container */}
            <div
              ref={tlScrollRef}
              className="overflow-x-auto cursor-grab"
              onMouseDown={onTimelineMouseDown}
              onMouseMove={onTimelineMouseMove}
              onMouseUp={endTimelineDrag}
              onMouseLeave={endTimelineDrag}
              onClickCapture={(e) => {
                if (tlJustDraggedRef.current) {
                  tlJustDraggedRef.current = false;
                  e.stopPropagation();
                  e.preventDefault();
                }
              }}
            >
              <table className="w-full border-collapse text-left text-xs">
                <thead>
                  {/* Tier 1 Header: Fixed Table Headers + Month Spans (М1, М2...) */}
                  <tr className="border-b border-slate-300 bg-slate-100 text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100">
                    <th
                      rowSpan={2}
                      className="w-10 border-r border-slate-300 px-2 py-2 text-center font-bold dark:border-slate-700"
                    >
                      ID
                    </th>
                    <th
                      rowSpan={2}
                      className="min-w-[290px] max-w-[380px] border-r border-slate-300 px-3 py-2 font-bold dark:border-slate-700"
                    >
                      СМР / Наименование на дейността
                    </th>
                    <th
                      rowSpan={2}
                      className="w-16 border-r border-slate-300 px-2 py-2 text-center font-bold dark:border-slate-700"
                    >
                      Дни
                    </th>
                    <th
                      rowSpan={2}
                      className="w-20 border-r border-slate-300 px-2 py-2 text-center font-bold dark:border-slate-700"
                    >
                      Start
                    </th>
                    <th
                      rowSpan={2}
                      className="w-20 border-r border-slate-300 px-2 py-2 text-center font-bold dark:border-slate-700"
                    >
                      Finish
                    </th>
                    <th
                      rowSpan={2}
                      className="w-20 border-r border-slate-300 px-2 py-2 text-center font-bold dark:border-slate-700"
                      title="Брой работници (за етап: Средно бр.)"
                    >
                      Раб.
                    </th>
                    <th
                      rowSpan={2}
                      className="w-20 border-r border-slate-300 px-2 py-2 text-right font-bold dark:border-slate-700"
                    >
                      Часове
                    </th>
                    <th
                      rowSpan={2}
                      className="w-24 border-r-2 border-slate-400 px-2 py-2 text-right font-bold dark:border-slate-600"
                    >
                      Стойност (€)
                    </th>
                    {monthGroups.length > 0 ? (
                      monthGroups.map((mg, idx) => (
                        <th
                          key={mg.label + idx}
                          colSpan={mg.count}
                          className="border-b border-r border-slate-300 bg-slate-200/80 px-2 py-1 text-center text-2xs font-extrabold uppercase tracking-wider text-slate-900 dark:border-slate-700 dark:bg-slate-900/90 dark:text-slate-200"
                        >
                          {mg.label}
                        </th>
                      ))
                    ) : (
                      <th
                        rowSpan={2}
                        style={{ minWidth: timelineMinWidth }}
                        className="px-3 py-2 text-center font-bold"
                      >
                        Времева скала (Календарен график)
                      </th>
                    )}
                  </tr>

                  {/* Tier 2 Header: Period Bucket Labels (1..N / С1..СN) */}
                  {periods.length > 0 && (
                    <tr className="border-b-2 border-slate-400 bg-slate-50 text-2xs font-bold text-slate-700 dark:border-slate-600 dark:bg-slate-800/70 dark:text-slate-300">
                      {periods.map((p) => (
                        <th
                          key={p.index}
                          style={{ minWidth: colWidthPx, width: colWidthPx }}
                          className="border-r border-slate-200 px-1 py-1 text-center tabular-nums dark:border-slate-700"
                          title={`${p.label}: ${fmtBgDate(p.start_date)} – ${fmtBgDate(p.end_date)}`}
                        >
                          {p.short_label}
                        </th>
                      ))}
                    </tr>
                  )}
                </thead>

                <tbody>
                  {visibleActivities.map((act, rowIdx) => {
                    const isSummary = act.activity_type === 'summary';
                    const isMilestone = act.activity_type === 'milestone';
                    const isCritical =
                      Boolean(act.is_critical) || (criticalActivityIds?.has(act.id) ?? false);
                    const md = (act.metadata ?? {}) as Record<string, unknown>;
                    const workers = Number(md.workers_count ?? 0);
                    const laborHours = Number(md.labor_hours_total ?? md.aggregated_labor_hours ?? 0);
                    const machLabel = String(md.machinery_label ?? '');
                    const rationale = String(md.rationale ?? act.description ?? '');
                    const costEur = Number(act.cost_planned ?? md.cost_planned_eur ?? 0);
                    const isCollapsed = collapsedSummaries.has(act.id);

                    // Compute horizontal bar position across the timeline span
                    const actStartMs = parseIsoMs(act.start_date);
                    const actEndMs = parseIsoMs(act.end_date) + 86_400_000;
                    const leftPct = Math.max(
                      0,
                      Math.min(99, ((actStartMs - timelineBounds.startMs) / timelineBounds.spanMs) * 100),
                    );
                    const widthPct = isMilestone
                      ? 1.2
                      : Math.max(
                          1.2,
                          Math.min(
                            100 - leftPct,
                            ((actEndMs - actStartMs) / timelineBounds.spanMs) * 100,
                          ),
                        );

                    return (
                      <tr
                        key={act.id}
                        onClick={() => onSelectActivity?.(act.id)}
                        className={`cursor-pointer border-b transition-colors ${
                          isSummary
                            ? 'border-slate-300 bg-slate-100/90 font-bold text-slate-950 hover:bg-slate-200/70 dark:border-slate-700 dark:bg-slate-800/90 dark:text-white'
                            : isMilestone
                              ? 'border-amber-200 bg-amber-50/40 font-semibold text-slate-900 hover:bg-amber-100/40 dark:border-slate-800 dark:bg-amber-950/20 dark:text-amber-200'
                              : 'border-slate-200 bg-white text-slate-900 hover:bg-blue-50/40 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-100 dark:hover:bg-slate-800/50'
                        }`}
                      >
                        {/* 1. ID */}
                        <td className="border-r border-slate-200 px-2 py-2 text-center tabular-nums text-slate-600 dark:border-slate-800 dark:text-slate-400">
                          {rowIdx + 1}
                        </td>

                        {/* 2. СМР / Дейност + Обосновка */}
                        <td className="border-r border-slate-200 px-3 py-2 dark:border-slate-800">
                          <div className={`flex items-start gap-1.5 ${!isSummary && !isMilestone ? 'pl-4' : ''}`}>
                            {isSummary && (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  toggleSummary(act.id);
                                }}
                                className="mt-0.5 rounded p-0.5 text-slate-700 hover:bg-slate-300 dark:text-slate-200 dark:hover:bg-slate-700"
                              >
                                {isCollapsed ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                              </button>
                            )}
                            {isMilestone && (
                              <Diamond
                                size={12}
                                className="mt-0.5 shrink-0 text-amber-500"
                                fill="currentColor"
                              />
                            )}
                            <div className="min-w-0 flex-1">
                              <div className="flex flex-wrap items-center gap-1.5">
                                {act.wbs_code && (
                                  <span className="rounded bg-slate-200/80 px-1.5 py-0.5 font-mono text-[10px] font-bold text-slate-700 dark:bg-slate-700 dark:text-slate-200">
                                    {act.wbs_code}
                                  </span>
                                )}
                                {isCritical && !isSummary && (
                                  <span className="rounded bg-red-600 px-1.5 py-0.5 text-[10px] font-extrabold text-white">
                                    КП
                                  </span>
                                )}
                                <span className={isSummary ? 'font-extrabold' : 'font-semibold'}>
                                  {act.name}
                                </span>
                                {(act.boq_position_ids?.length ?? 0) > 0 && (
                                  <button
                                    type="button"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      const pid = act.boq_position_ids[0];
                                      if (pid) navigate(`/boq?positionId=${encodeURIComponent(pid)}`);
                                    }}
                                    className="inline-flex items-center gap-0.5 rounded border border-oe-blue/40 bg-oe-blue/10 px-1.5 py-0.5 text-[10px] font-bold text-oe-blue hover:bg-oe-blue/20"
                                    title="Отвори позицията в КСС"
                                  >
                                    <Table2 size={10} />
                                    КСС ({act.boq_position_ids.length})
                                  </button>
                                )}
                              </div>
                              {showRationale && rationale && !isSummary && (
                                <p className="mt-0.5 line-clamp-1 text-[11px] font-normal text-slate-500 dark:text-slate-400">
                                  {rationale}
                                </p>
                              )}
                            </div>
                          </div>
                        </td>

                        {/* 3. Дни */}
                        <td className="border-r border-slate-200 px-2 py-2 text-center font-bold tabular-nums dark:border-slate-800">
                          {act.duration_days} days
                        </td>

                        {/* 4. Start */}
                        <td className="border-r border-slate-200 px-2 py-2 text-center tabular-nums text-slate-700 dark:border-slate-800 dark:text-slate-300">
                          {fmtBgDate(act.start_date)}
                        </td>

                        {/* 5. Finish */}
                        <td className="border-r border-slate-200 px-2 py-2 text-center tabular-nums text-slate-700 dark:border-slate-800 dark:text-slate-300">
                          {fmtBgDate(act.end_date)}
                        </td>

                        {/* 6. Раб. (Средно X on summary, X on task — like 3.jpg) */}
                        <td className="border-r border-slate-200 px-2 py-2 text-center font-semibold tabular-nums dark:border-slate-800">
                          {isMilestone
                            ? ''
                            : isSummary
                              ? workers > 0
                                ? `Средно ${workers}`
                                : '—'
                              : workers > 0
                                ? workers
                                : '—'}
                        </td>

                        {/* 7. Часове */}
                        <td className="border-r border-slate-200 px-2 py-2 text-right tabular-nums text-slate-700 dark:border-slate-800 dark:text-slate-300">
                          {laborHours > 0 ? fmtNum(laborHours, 0) : '—'}
                        </td>

                        {/* 8. Стойност (€) */}
                        <td className="border-r-2 border-slate-400 px-2 py-2 text-right font-semibold tabular-nums dark:border-slate-600">
                          {costEur > 0 ? fmtNum(costEur, 2) : '—'}
                        </td>

                        {/* 9. Synchronized Gantt Bar Canvas Across All Period Columns */}
                        <td
                          colSpan={Math.max(1, periods.length)}
                          className="relative p-0 align-middle"
                          style={{ minWidth: timelineMinWidth, height: showRationale ? 42 : 32 }}
                        >
                          {/* Vertical period gridlines */}
                          <div className="pointer-events-none absolute inset-0 flex">
                            {periods.map((p) => (
                              <div
                                key={p.index}
                                style={{ width: `${100 / periods.length}%` }}
                                className="h-full border-r border-slate-200/70 dark:border-slate-800/80"
                              />
                            ))}
                          </div>

                          {/* Render Summary Bracket (Етап) / Milestone Diamond (Събитие) / Task Bar (Задача / КП) */}
                          {isMilestone ? (
                            <div
                              className="absolute top-1/2 -translate-y-1/2 flex items-center gap-1.5"
                              style={{ left: `${leftPct}%` }}
                            >
                              <div className="h-3.5 w-3.5 rotate-45 bg-slate-950 ring-2 ring-amber-400 dark:bg-amber-400" />
                              <span className="whitespace-nowrap rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-bold text-slate-900 dark:text-amber-200">
                                { fmtBgDate(act.start_date) } — {act.name}
                              </span>
                            </div>
                          ) : isSummary ? (
                            /* Classic MS Project / 1.png / 3.jpg Black Summary Bracket with downward end-caps */
                            <div
                              className="absolute top-1/2 -translate-y-1/2"
                              style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                            >
                              <div className="relative h-2.5 w-full rounded-t-sm bg-slate-900 shadow-sm dark:bg-slate-200">
                                <div className="absolute -bottom-1.5 left-0 h-0 w-0 border-x-[5px] border-t-[6px] border-x-transparent border-t-slate-900 dark:border-t-slate-200" />
                                <div className="absolute -bottom-1.5 right-0 h-0 w-0 border-x-[5px] border-t-[6px] border-x-transparent border-t-slate-900 dark:border-t-slate-200" />
                              </div>
                            </div>
                          ) : (
                            /* Task bar (Red crosshatch/solid for Critical Path, Royal Blue for regular Task) + inline crew/machinery label (5.jpg) */
                            <div
                              className="absolute top-1/2 -translate-y-1/2 flex items-center"
                              style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                            >
                              <div
                                className={`relative h-5 w-full overflow-hidden rounded border shadow-sm ${
                                  isCritical
                                    ? 'border-red-700 bg-red-600/85 text-white'
                                    : 'border-blue-700 bg-blue-600/85 text-white'
                                }`}
                                style={{
                                  backgroundImage: isCritical
                                    ? 'repeating-linear-gradient(45deg, rgba(255,255,255,0.18) 0, rgba(255,255,255,0.18) 4px, transparent 4px, transparent 8px)'
                                    : 'repeating-linear-gradient(-45deg, rgba(255,255,255,0.14) 0, rgba(255,255,255,0.14) 4px, transparent 4px, transparent 8px)',
                                }}
                              >
                                {act.progress_pct > 0 && (
                                  <div
                                    className="h-full bg-emerald-500/80"
                                    style={{ width: `${Math.min(100, act.progress_pct)}%` }}
                                  />
                                )}
                                <span className="absolute inset-0 flex items-center px-1.5 text-[10px] font-bold text-white drop-shadow">
                                  {act.duration_days}д
                                </span>
                              </div>

                              {showBarResourceLabels && machLabel && (
                                <span className="ml-2 whitespace-nowrap rounded bg-slate-900/85 px-1.5 py-0.5 text-[10px] font-bold text-white shadow-sm dark:bg-slate-800 dark:text-slate-100">
                                  {machLabel}
                                </span>
                              )}
                            </div>
                          )}
                        </td>
                      </tr>
                    );
                  })}

                  {/* ── Bottom Tabular Resource & Cost Rows (exactly like 4.webp) ── */}
                  {periods.length > 0 && analytics && (
                    <>
                      <tr className="border-t-2 border-slate-400 bg-blue-50/80 font-bold text-slate-900 dark:border-slate-600 dark:bg-slate-800/90 dark:text-slate-100">
                        <td colSpan={5} className="border-r border-slate-300 px-3 py-1.5 text-right dark:border-slate-700">
                          Работници по периоди (Пик бр./ден):
                        </td>
                        <td className="border-r border-slate-300 px-2 py-1.5 text-center text-emerald-700 dark:border-slate-700 dark:text-emerald-400">
                          Пик {analytics.peak_workers}
                        </td>
                        <td colSpan={2} className="border-r-2 border-slate-400 px-2 py-1.5 text-right dark:border-slate-600">
                          Средно {fmtNum(analytics.avg_workers, 1)} раб.
                        </td>
                        {periods.map((p) => (
                          <td
                            key={`w-${p.index}`}
                            className="border-r border-slate-300 px-1 py-1.5 text-center tabular-nums text-2xs dark:border-slate-700"
                          >
                            {p.workers_peak > 0 ? p.workers_peak : ''}
                          </td>
                        ))}
                      </tr>

                      <tr className="border-t border-slate-300 bg-amber-50/70 font-bold text-slate-900 dark:border-slate-700 dark:bg-slate-800/70 dark:text-slate-100">
                        <td colSpan={6} className="border-r border-slate-300 px-3 py-1.5 text-right dark:border-slate-700">
                          Трудови часове (ч.ч.):
                        </td>
                        <td colSpan={2} className="border-r-2 border-slate-400 px-2 py-1.5 text-right text-amber-700 dark:border-slate-600 dark:text-amber-400">
                          {fmtNum(analytics.total_labor_hours, 0)} ч.ч.
                        </td>
                        {periods.map((p) => (
                          <td
                            key={`lh-${p.index}`}
                            className="border-r border-slate-300 px-1 py-1.5 text-center tabular-nums text-2xs dark:border-slate-700"
                          >
                            {p.labor_hours > 0 ? fmtNum(p.labor_hours, 0) : ''}
                          </td>
                        ))}
                      </tr>

                      <tr className="border-t border-slate-300 bg-purple-50/70 font-bold text-slate-900 dark:border-slate-700 dark:bg-slate-800/60 dark:text-slate-100">
                        <td colSpan={6} className="border-r border-slate-300 px-3 py-1.5 text-right dark:border-slate-700">
                          Механизация (машиносмени мсм):
                        </td>
                        <td colSpan={2} className="border-r-2 border-slate-400 px-2 py-1.5 text-right text-purple-700 dark:border-slate-600 dark:text-purple-400">
                          {fmtNum(analytics.total_machinery_shifts, 1)} мсм
                        </td>
                        {periods.map((p) => (
                          <td
                            key={`m-${p.index}`}
                            className="border-r border-slate-300 px-1 py-1.5 text-center tabular-nums text-2xs dark:border-slate-700"
                          >
                            {p.machinery_shifts > 0 ? fmtNum(p.machinery_shifts, 0) : ''}
                          </td>
                        ))}
                      </tr>

                      <tr className="border-t border-slate-300 bg-emerald-50/70 font-bold text-slate-900 dark:border-slate-700 dark:bg-slate-800/50 dark:text-slate-100">
                        <td colSpan={6} className="border-r border-slate-300 px-3 py-1.5 text-right dark:border-slate-700">
                          Разходи по КСС (EUR):
                        </td>
                        <td colSpan={2} className="border-r-2 border-slate-400 px-2 py-1.5 text-right text-emerald-700 dark:border-slate-600 dark:text-emerald-400">
                          {fmtNum(analytics.total_cost_eur, 2)} €
                        </td>
                        {periods.map((p) => (
                          <td
                            key={`c-${p.index}`}
                            className="border-r border-slate-300 px-1 py-1.5 text-center tabular-nums text-[10px] dark:border-slate-700"
                          >
                            {p.planned_cost_eur > 0 ? fmtNum(p.planned_cost_eur, 0) : ''}
                          </td>
                        ))}
                      </tr>
                    </>
                  )}
                </tbody>
              </table>
            </div>

            {/* Official Bulgarian Tender Legend Bar (like 3.jpg: ЛЕГЕНДА: Задача | Критичен път | Събитие | Етап) */}
            <div className="flex flex-wrap items-center justify-between gap-4 border-t-2 border-slate-400 bg-slate-100 px-4 py-2.5 text-xs font-bold text-slate-800 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200">
              <div className="flex flex-wrap items-center gap-5">
                <span className="uppercase tracking-wider text-slate-500">ЛЕГЕНДА:</span>
                <span className="inline-flex items-center gap-2">
                  <span className="inline-block h-3.5 w-8 rounded border border-blue-700 bg-blue-600" />
                  Задача (СМР)
                </span>
                <span className="inline-flex items-center gap-2">
                  <span className="inline-block h-3.5 w-8 rounded border border-red-700 bg-red-600" />
                  Критичен път (CPM)
                </span>
                <span className="inline-flex items-center gap-2">
                  <span className="inline-block h-3 w-3 rotate-45 bg-slate-950 ring-2 ring-amber-400 dark:bg-amber-400" />
                  Събитие (Акт 2 / Акт 14 / Акт 15)
                </span>
                <span className="inline-flex items-center gap-2">
                  <span className="inline-block h-2.5 w-8 bg-slate-900 dark:bg-slate-200" />
                  Етап / Част СМР
                </span>
              </div>
              <span className="text-2xs font-medium text-slate-500">
                Кликнете върху задача за редакция на зависимости (FS/SS) и връзки с КСС
              </span>
            </div>
          </Card>

          {/* ── 4. SYNCHRONIZED WORKFORCE, MACHINERY & HOURS HISTOGRAMS (4.webp & 5.jpg) ── */}
          {analytics && periods.length > 0 && (
            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              {/* Chart A: Диаграма на работната ръка (Workforce Histogram) */}
              <Card padding="md" className="border border-border-light">
                <div className="mb-3 flex items-center justify-between">
                  <div>
                    <h3 className="flex items-center gap-2 text-sm font-bold text-content-primary">
                      <Users size={16} className="text-oe-blue" />
                      Диаграма на работната ръка (бр. работници)
                    </h3>
                    <p className="text-xs text-content-secondary">
                      Пик: <strong>{analytics.peak_workers} раб.</strong> &middot; Средно:{' '}
                      <strong>{fmtNum(analytics.avg_workers, 1)} раб.</strong> &middot; Общо труд:{' '}
                      <strong>{fmtNum(analytics.total_labor_hours, 0)} ч.ч.</strong>
                    </p>
                  </div>
                  <Badge variant="blue" size="sm">
                    Работна ръка
                  </Badge>
                </div>

                <div className="relative flex h-48 items-end gap-1.5 border-b border-l border-slate-300 px-2 pt-6 pb-1 dark:border-slate-700">
                  {/* Average workforce reference line */}
                  {analytics.peak_workers > 0 && (
                    <div
                      className="pointer-events-none absolute left-0 right-0 border-t-2 border-dashed border-amber-500/80"
                      style={{
                        bottom: `${Math.min(95, (analytics.avg_workers / Math.max(1, analytics.peak_workers)) * 85)}%`,
                      }}
                    >
                      <span className="absolute -top-4 right-2 rounded bg-amber-500 px-1.5 py-0.5 text-[10px] font-bold text-slate-950">
                        Средно: {fmtNum(analytics.avg_workers, 1)} раб.
                      </span>
                    </div>
                  )}

                  {periods.map((p) => {
                    const maxW = Math.max(1, analytics.peak_workers);
                    const hPct = Math.max(3, Math.round((p.workers_peak / maxW) * 85));
                    return (
                      <div
                        key={p.index}
                        className="group flex flex-1 flex-col items-center justify-end h-full"
                        title={`${p.label}: Пик ${p.workers_peak} раб. (Средно ${p.workers_avg} раб., ${p.labor_hours} ч.ч.)`}
                      >
                        <span className="mb-1 text-[10px] font-bold tabular-nums text-content-primary">
                          {p.workers_peak > 0 ? p.workers_peak : ''}
                        </span>
                        <div
                          className="w-full max-w-[34px] rounded-t bg-gradient-to-t from-blue-700 to-blue-500 transition-all group-hover:from-amber-600 group-hover:to-amber-400"
                          style={{ height: `${p.workers_peak > 0 ? hPct : 2}%` }}
                        />
                        <span className="mt-1 truncate text-[9px] font-semibold text-content-tertiary">
                          {p.short_label}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </Card>

              {/* Chart B: Диаграма на механизацията и часовете (5.jpg & 4.webp) */}
              <Card padding="md" className="border border-border-light">
                <div className="mb-3 flex items-center justify-between">
                  <div>
                    <h3 className="flex items-center gap-2 text-sm font-bold text-content-primary">
                      <Truck size={16} className="text-purple-600" />
                      Диаграма на механизацията (мсм) и часовете (ч.ч.)
                    </h3>
                    <p className="text-xs text-content-secondary">
                      Общо машиносмени: <strong>{fmtNum(analytics.total_machinery_shifts, 1)} мсм</strong> &middot; Пик машини:{' '}
                      <strong>{analytics.peak_machinery} бр./ден</strong>
                    </p>
                  </div>
                  <Badge variant="neutral" size="sm">
                    Механизация & Часове
                  </Badge>
                </div>

                <div className="relative flex h-48 items-end gap-1.5 border-b border-l border-slate-300 px-2 pt-6 pb-1 dark:border-slate-700">
                  {(() => {
                    const maxShifts = Math.max(1, ...periods.map((p) => p.machinery_shifts));
                    return periods.map((p) => {
                      const hPct = Math.max(3, Math.round((p.machinery_shifts / maxShifts) * 85));
                      const eqDetails = Object.entries(p.machinery_by_type || {})
                        .map(([k, v]) => `${k}: ${v} мсм`)
                        .join(', ');
                      return (
                        <div
                          key={p.index}
                          className="group flex flex-1 flex-col items-center justify-end h-full"
                          title={`${p.label}: ${p.machinery_shifts} мсм (${eqDetails || 'няма'})`}
                        >
                          <span className="mb-1 text-[10px] font-bold tabular-nums text-content-primary">
                            {p.machinery_shifts > 0 ? Math.round(p.machinery_shifts) : ''}
                          </span>
                          <div
                            className="w-full max-w-[34px] rounded-t bg-gradient-to-t from-amber-600 to-amber-400 transition-all group-hover:from-purple-600 group-hover:to-purple-400"
                            style={{ height: `${p.machinery_shifts > 0 ? hPct : 2}%` }}
                          />
                          <span className="mt-1 truncate text-[9px] font-semibold text-content-tertiary">
                            {p.short_label}
                          </span>
                        </div>
                      );
                    });
                  })()}
                </div>
              </Card>
            </div>
          )}
        </>
      )}
    </div>
  );
}
