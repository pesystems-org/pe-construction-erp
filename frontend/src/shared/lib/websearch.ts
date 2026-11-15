/**
 * Web-check query contract — the ONE builder every web-search affordance
 * uses (cost-match card "Уеб" link, BOQ candidates drawer, anywhere else):
 *
 *   `<line words> цена крайна евро <unit-as-search-word>`
 *
 * The backend enforces the same template on model-issued searches
 * (webverify._enforce_query_terms) — keep this map mirrored with
 * webverify._UNIT_SEARCH_WORD.
 */

/** Unit token → the word Bulgarian supplier pages index (бр → брой). */
const UNIT_SEARCH_WORD: Record<string, string> = {
  'бр': 'брой', 'бр.': 'брой', 'брой': 'брой',
  'м': 'метър', 'л.м': 'линеен метър', 'м.д': 'линеен метър',
  'лм': 'линеен метър', 'мд': 'линеен метър',
  'м2': 'квадратен метър', 'кв.м': 'квадратен метър', 'м.кв': 'квадратен метър',
  'м3': 'кубичен метър', 'куб.м': 'кубичен метър',
  'кг': 'килограм', 'т': 'тон', 'тон': 'тон', 'т.': 'тон',
  'л': 'литър', 'л.': 'литър',
  'ч.ч': 'човекочас', 'чч': 'човекочас',
  'компл': 'комплект', 'компл.': 'комплект', 'к-т': 'комплект',
};

export function unitSearchWord(unit: string | null | undefined): string {
  const raw = (unit || '').trim().toLowerCase();
  return UNIT_SEARCH_WORD[raw] ?? raw;
}

export function buildWebSearchQuery(
  description: string | null | undefined,
  unit: string | null | undefined,
): string {
  const unitWord = unitSearchWord(unit);
  return `${(description || '').trim()} цена крайна евро${unitWord ? ` ${unitWord}` : ''}`;
}

export function buildWebSearchUrl(
  description: string | null | undefined,
  unit: string | null | undefined,
): string {
  return `https://www.google.com/search?q=${encodeURIComponent(buildWebSearchQuery(description, unit))}`;
}
