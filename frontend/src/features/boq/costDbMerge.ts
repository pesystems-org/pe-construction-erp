/** Merge contract for a cost-DB pick landing on a priced position.
 *
 * Two entry surfaces, two semantics (operator-confirmed):
 *   'replace' — the position context menu: the pick IS the new price
 *     basis and replaces ALL existing resources. Summing a whole-work
 *     pick on top of a recipe or carrier double-counts the same scope
 *     (measured production bug: 78.48 + 138.50 = 216.98).
 *   'append' — the resource "+" row: the pick adds a component, EXCEPT
 *     when the existing resources are a lone price-carrier row (the
 *     previously applied price wearing a resource shape) — then the
 *     carrier is replaced rather than summed on top of.
 */
export function mergeCostDbResources(
  mode: 'replace' | 'append',
  existing: Array<Record<string, unknown>>,
  incoming: Array<Record<string, unknown>>,
  isCarrier: boolean,
): Array<Record<string, unknown>> {
  if (mode === 'replace' || isCarrier) return incoming;
  return [...existing, ...incoming];
}
