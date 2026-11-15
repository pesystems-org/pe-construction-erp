import { describe, it, expect } from 'vitest';
import { mergeCostDbResources } from '../costDbMerge';

// The production bug: a recipe-shaped position (beton + sign + labor,
// rate 78.48) got the picked 138.50 item APPENDED — the position priced
// at 216.98 instead of the selected 138.50.
const recipe = [
  { name: 'бетон С 12/15', quantity: 0.11, unit_rate: 61.0 },
  { name: 'километричен пътен знак', quantity: 1, unit_rate: 45.0 },
];
const pick = [{ name: 'ДОСТАВКА И МОНТАЖ…', quantity: 1, unit_rate: 138.5 }];
const carrier = [{ name: 'whole price', quantity: 1, unit_rate: 78.48 }];

describe('mergeCostDbResources', () => {
  it('position-menu pick replaces a real recipe (no summing)', () => {
    const merged = mergeCostDbResources('replace', recipe, pick, false);
    expect(merged).toHaveLength(1);
    expect(merged[0]!.unit_rate).toBe(138.5);
  });

  it('position-menu pick replaces a lone carrier', () => {
    expect(mergeCostDbResources('replace', carrier, pick, true)).toEqual(pick);
  });

  it('position-menu pick into an empty position lands the pick', () => {
    expect(mergeCostDbResources('replace', [], pick, false)).toEqual(pick);
  });

  it('resource "+" pick appends a component onto a recipe', () => {
    const merged = mergeCostDbResources('append', recipe, pick, false);
    expect(merged).toHaveLength(3);
  });

  it('resource "+" pick still collapses a lone carrier (old contract kept)', () => {
    expect(mergeCostDbResources('append', carrier, pick, true)).toEqual(pick);
  });
});
