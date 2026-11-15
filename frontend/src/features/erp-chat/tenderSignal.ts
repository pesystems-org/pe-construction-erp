/**
 * Tender signal — when a CAIS EOP tender id surfaces anywhere in the chat,
 * the floating assistant wakes up: the button pulses, and the panel offers
 * prebuilt Bulgarian commands for that tender (dossier pull, rules summary,
 * package generation, audit, scoring analysis).
 *
 * Detection is pattern-based (6+ digit ids, T-prefixed ids, eop.bg links) —
 * no tender id is hardcoded anywhere.
 */

import { create } from 'zustand';

/** 6+ digits (optionally T-prefixed) or a numeric docId inside an eop.bg URL. */
const TENDER_ID_RE = /\bT?(\d{6,})\b/;
const EOP_URL_RE = /eop\.bg[^\s]*?(?:tender|docId?|id)[=/](\d{5,})/i;

/**
 * Returns the first tender id found in `text` (digits only, no `T` prefix),
 * or null. Matches `610421`, `T610421`, `тендер 610421`, eop.bg links.
 */
export function detectTenderId(text: string): string | null {
  if (!text) return null;
  const url = EOP_URL_RE.exec(text);
  if (url) return url[1] ?? null;
  const m = TENDER_ID_RE.exec(text);
  return m?.[1] ?? null;
}

interface TenderSignalState {
  /** The most recently detected tender id, or null when cleared. */
  tenderId: string | null;
  /** Scan `text` for a tender id; when found, store it so the UI can react. */
  signalFromText: (text: string) => string | null;
  /** Store an id directly (e.g. a surface that already knows the id). */
  signal: (tenderId: string) => void;
  clear: () => void;
}

export const useTenderSignalStore = create<TenderSignalState>((set) => ({
  tenderId: null,
  signalFromText: (text: string) => {
    const id = detectTenderId(text);
    if (id) set({ tenderId: id });
    return id;
  },
  signal: (tenderId: string) => {
    const id = tenderId.replace(/\D/g, '');
    if (id) set({ tenderId: id });
  },
  clear: () => set({ tenderId: null }),
}));

export interface TenderCommand {
  label: string;
  /** What gets sent/drafted — the {id} placeholder is replaced by the tender id. */
  template: string;
  /** `ask` sends immediately; `draft` fills the composer for review. */
  kind: 'ask' | 'draft';
}

/**
 * The prebuilt consultant commands for a detected tender — Bulgarian, matching
 * the tool surface (pull_eop_dossier / inspect_eop_tender / checklists /
 * generate / evaluate).
 */
export function tenderCommandsFor(tenderId: string): TenderCommand[] {
  const id = tenderId;
  return [
    {
      label: `Дръпни досието`,
      template: `Дръпни пълното досие на тендер ${id} — свали всички документи от ЦАИС ЕОП, разархивирай ги и извлечи текста.`,
      kind: 'ask',
    },
    {
      label: `Правила и капани`,
      template: `Какви са изискванията, таваните на показателите и капаните за отстраняване на тендер ${id}?`,
      kind: 'ask',
    },
    {
      label: `Методика за оценка`,
      template: `Обобщи методиката за оценка на тендер ${id} — какво печели точки и какво е задължително?`,
      kind: 'ask',
    },
    {
      label: `Генерирай пакет`,
      template: `Генерирай тендерния пакет за ${id} — КСС, анализи, линеен график, диаграми на ръка и механизация.`,
      kind: 'draft',
    },
    {
      label: `Одитирай пакета`,
      template: `Одитирай генерирания тендерен пакет за ${id} — покажи всяка проверка с доказателство.`,
      kind: 'ask',
    },
    {
      label: `История и прецеденти`,
      template: `Какво са подавали участниците в подобни тендери на този възложител? Провери историята на офертите за ${id}.`,
      kind: 'ask',
    },
  ];
}
