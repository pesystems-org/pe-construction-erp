// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction

/**
 * Resolves the TenderOps workspace URL for "back to TenderOps" links.
 *
 * ``VITE_TENDEROPS_URL`` always wins when set. Without it the right target
 * depends on where the SPA itself is served from: on a developer machine it
 * is the local TenderOps instance (:9000); on a deployed host a loopback
 * URL would send the user's browser to *their own* machine, so the public
 * tunnel domain is used instead.
 */
export function tenderOpsUrl(): string {
  const configured = import.meta.env.VITE_TENDEROPS_URL;
  if (configured) return configured;
  const host = window.location.hostname;
  if (host === 'localhost' || host === '127.0.0.1' || host === '::1') {
    return 'http://localhost:9000';
  }
  return 'https://tenderops.io';
}
