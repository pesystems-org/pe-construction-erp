// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// RouteAccess — the hard gate behind "the default user cannot open a hidden
// screen even if he types the URL himself" (operator ruling 2026-10-29).
//
// The nav sidebar hiding rows is cosmetics; this module is the enforcement.
// It derives the denied-path set from the SAME navCatalog the sidebar reads,
// so a screen cannot drift visible-by-route / hidden-by-menu or vice versa:
//
//   - every `to` under a group outside DEFAULT_USER_GROUP_IDS is denied, and
//   - every item carrying `adminOnly` is denied, wherever it sits,
//   - matching is by path SEGMENT, so '/governance' also denies
//     '/governance?tab=permissions' and any child path the screen mounts.
//
// Deliberately a deny-list over an allow-list: the operator asked for four
// visible groups and blocked hidden URLs. Routes that never had a nav row
// (utility screens, detail pages under an allowed parent like '/boq/123')
// stay reachable — a path nobody catalogued is not a module surface, and a
// wrongly-allowed deep link is a smaller leak than a wrongly-blocked page a
// user needs. The exception that proves the rule: adminGridItems paths the
// sidebar gates by role (/users) are listed here explicitly because they
// live in Sidebar.tsx, not the catalogue.
import { Navigate, useLocation } from 'react-router-dom';
import type { ReactNode } from 'react';
import { DEFAULT_USER_GROUP_IDS, navGroups } from './navCatalog';
import { isPrivilegedRole, useAuthStore } from '@/stores/useAuthStore';

/** Paths gated for default users that never appear as nav-group rows —
 *  the admin grid tiles (Settings -> Users) which Sidebar gates by role. */
const EXTRA_DENIED_PATHS: readonly string[] = ['/users'];

/** The set of path prefixes a default user may not open. */
export function deniedPathsForDefault(): readonly string[] {
  const out: string[] = [...EXTRA_DENIED_PATHS];
  for (const group of navGroups) {
    const groupDenied = !DEFAULT_USER_GROUP_IDS.has(group.id);
    for (const item of group.items) {
      if (groupDenied || item.adminOnly) {
        out.push(item.to.split('?')[0]!);
      }
    }
  }
  return out;
}

function pathDenied(pathname: string, denied: readonly string[]): boolean {
  for (const prefix of denied) {
    if (prefix === '/') continue; // root never denies everything
    if (pathname === prefix || pathname.startsWith(prefix + '/')) return true;
  }
  return false;
}

const DENIED = deniedPathsForDefault();

/**
 * Wraps the protected route tree under AppShell: privileged roles pass
 * untouched; a default user hitting a denied path is bounced to /404 —
 * hidden rather than visibly forbidden, matching AdminOnly's doctrine.
 */
export function RouteAccess({ children }: { children: ReactNode }) {
  const userRole = useAuthStore((s) => s.userRole);
  const { pathname } = useLocation();
  if (!isPrivilegedRole(userRole) && pathDenied(pathname, DENIED)) {
    return <Navigate to="/404" replace />;
  }
  return <>{children}</>;
}
