// Operator, 2026-11-29: "парола! не, пароля! какво е вебхук? нека е webhook."
// A light guard over the Bulgarian strings: no Russian word forms, no Russian-only
// letters, and the technical word stays "webhook".

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'fs';
import path from 'path';

const BG = readFileSync(path.resolve(__dirname, '../locales/bg.ts'), 'utf-8');
const HEADER = readFileSync(path.resolve(__dirname, '../layout/Header.tsx'), 'utf-8');

const lines = BG.split('\n').filter((l) => /^\s*"[^"]+":\s*"/.test(l));

function offenders(re: RegExp, allow: RegExp | null = null): string[] {
  return lines.filter((l) => re.test(l) && !(allow && allow.test(l))).map((l) => l.trim().slice(0, 90));
}

describe('the Bulgarian text is Bulgarian', () => {
  it('says "парола", never the Russian "пароля"', () => {
    expect(offenders(/[Пп]арол[яю](?![а-я])/)).toEqual([]);
  });

  it('keeps "webhook" as it is written, not "вебхук" / "уебхук"', () => {
    expect(offenders(/[Вв]ебх[уъ]к|[Уу]ебхук/)).toEqual([]);
  });

  it('has no Russian-only letters (the multi-language sample line aside)', () => {
    expect(offenders(/[ыэёЫЭЁ]/, /match_elements\.new_text\.lines_placeholder/)).toEqual([]);
  });

  it('says "списък", never "список"', () => {
    expect(offenders(/[Сс]писок(?![а-я])/)).toEqual([]);
  });
});

describe('the header opens nothing outside the app', () => {
  it('shows no ? help menu, no error journal and no report menu', () => {
    expect(HEADER).not.toMatch(/<HelpMenu\s*\/>/);
    expect(HEADER).not.toMatch(/<BugReportMenu\s*\/>/);
    expect(HEADER).not.toMatch(/<IssueJournal/);
  });
});
