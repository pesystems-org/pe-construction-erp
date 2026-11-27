// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction

/**
 * Resolves the TenderOps workspace URL for "back to TenderOps" links.
 *
 * ``VITE_TENDEROPS_URL`` always wins when set. Without it the right target
 * is the public TenderOps site (the local :9000 instance is retired).
 */
export function tenderOpsUrl(): string {
  const configured = import.meta.env.VITE_TENDEROPS_URL;
  if (configured) return configured;
  // The local TenderOps instance (:9000) was retired on 2026-11-15; pointing a
  // local browser at it made the logo and sidebar link dead ends. Without an
  // explicit VITE_TENDEROPS_URL every host now goes to the public site.
  return 'https://tenderops.io';
}
