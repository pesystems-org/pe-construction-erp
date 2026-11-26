// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Cost Match — pricing a foreign bill against a cost base you trust.
 *
 * The module is a two-pass workflow and the screen is arranged as one. The
 * machine passes first and never applies anything: every line comes back
 * pending whatever tier it landed in. The person passes second, and that pass
 * is the only thing that turns a suggestion into a price the project uses.
 *
 * So the queue leads. `Review queue` holds exactly the lines where the matcher
 * is *not* claiming an answer, which is the backend's own predicate rather than
 * a filter invented here; `All lines` is the record, including the ones already
 * ruled on. A run whose queue is empty still has confirming left to do, and the
 * counts strip says so rather than showing an encouraging green nothing.
 *
 * Three things the layout is deliberate about.
 *
 * A card reads in the order a reviewer works it: THE LINE (the bill's own
 * description as the headline, identifiers a quiet meta row), THE OFFER
 * (the suggested item, rate large, at most three status badges in one
 * right-aligned cluster), WHY (the verdict sentence plus the reason codes
 * as translated chips), ACTIONS (one filled ruling, the rest ghosted), and
 * only then the collapsible evidence drawer. A bill-queue row is the same
 * card, so every queue reads identically.
 *
 * A ruled line renders what the ruling adopted, never what the row still
 * suggests. After an override those two disagree, and `suggested_code` is the
 * item the reviewer explicitly refused - so `adoptedItem` is the only source
 * for that block.
 *
 * Reason codes are matcher vocabulary and never reach the DOM as codes.
 * `explanation` and `hint` were meant to be their localized rendering, but
 * the server falls back to humanising the code itself when a message key is
 * missing (`pool_diverged` -> "Pool diverged"), which is how raw English
 * jargon reached the cards. The verdict is therefore built HERE from
 * `reason_codes` through `reasonLabelMap` - a code this build does not know
 * produces no text at all, so nothing untranslated can leak.
 *
 * Confidence is shown as the backend banded it. Re-thresholding it here against
 * the platform's shared confidence cutoffs would repaint rows the scorer had
 * already answered, which is why `confidenceBand` reads cost-match's own two
 * constants and `ConfidenceBadge`'s `score` prop is not used.
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  ClipboardCopy,
  ClipboardPaste,
  FileSearch,
  Globe,
  Layers,
  Lock,
  ListChecks,
  Replace,
  Search,
  ShieldCheck,
  Sparkles,
  Trash2,
  Unlock,
  X,
} from 'lucide-react';

import { Badge } from '@/shared/ui/Badge';
import { Button } from '@/shared/ui/Button';
import { ConfirmDialog } from '@/shared/ui/ConfirmDialog';
import { EmptyState } from '@/shared/ui/EmptyState';
import { apiGet, getErrorMessage } from '@/shared/lib/api';
import { fmtList } from '@/shared/lib/formatters';
import { buildWebSearchQuery } from '@/shared/lib/websearch';
import { useIsPrivileged } from '@/stores/useAuthStore';
import { useProjectContextStore } from '@/stores/useProjectContextStore';
import { useToastStore } from '@/stores/useToastStore';

import {
  type BillQueueItem,
  type CostBaseItem,
  type CostMatchValidationReport,
  type CriteriaSearchHit,
  type DecisionKind,
  type DecisionStateFilter,
  type DuplicateGroup,
  type MatchCandidate,
  type MatchResult,
  type MatchRun,
  type SemanticChoice,
  type SemanticLink,
  type TierFilter,
  MAX_BATCH_LINES,
  bulkRatePositions,
  createRun,
  criteriaSearch,
  confirmBoqPositionsAsync,
  decideResult,
  deleteRun,
  getBillQueue,
  getDuplicateGroups,
  listBills,
  listCostBaseRegions,
  listReviewQueue,
  listRunResults,
  listRuns,
  postReviewEvent,
  previewSemanticLinks,
  promoteOperatorPrice,
  searchCostBase,
  startWebVerifyJob,
  pollWebVerifyJob,
  updateRun,
  validateRun,
} from './api';
import { SemanticLinkReview } from './SemanticLinkReview';
import { PropagateRateModal } from '@/features/boq/PropagateRateModal';
import { boqApi, type PropagationCandidatesResponse } from '@/features/boq/api';
import {
  type BadgeTone,
  type DecisionState,
  type MatchTier,
  DECISION_STATE_ORDER,
  TIER_ORDER,
  adoptedItem,
  canConfirm,
  confidenceBand,
  confidencePercent,
  currentDecision,
  decisionStateOf,
  decisionTone,
  isOperatorPrecedent,
  manualPriceOf,
  overrideOptions,
  parseBillLines,
  resultTier,
  tallyResults,
  tierTone,
} from './costMatchStatus';

const PAGE_SIZE = 50;

/* ── Vocabulary rendered in the reader's language ──────────────────────── */

/** Translator function as `useTranslation` hands it over. */
type Translate = (key: string, options?: Record<string, unknown>) => string;

/**
 * The tier names, as plain functions of `t`.
 *
 * Plain rather than hooks because they are also needed inside a `.map()` that
 * builds the filter options, and a hook may not be called from a callback.
 */
function tierLabelMap(t: Translate): Record<MatchTier, string> {
  return {
    exact: t('cost_match.tier_exact', { defaultValue: 'Exact' }),
    high_confidence: t('cost_match.tier_high_confidence', { defaultValue: 'Confident' }),
    needs_review: t('cost_match.tier_needs_review', { defaultValue: 'Needs review' }),
    unmatched: t('cost_match.tier_unmatched', { defaultValue: 'Nothing found' }),
  };
}

function decisionLabelMap(t: Translate): Record<DecisionState, string> {
  return {
    pending: t('cost_match.state_pending', { defaultValue: 'Not ruled on' }),
    confirmed: t('cost_match.state_confirmed', { defaultValue: 'Confirmed' }),
    overridden: t('cost_match.state_overridden', { defaultValue: 'Overridden' }),
    rejected: t('cost_match.state_rejected', { defaultValue: 'Rejected' }),
    manual: t('cost_match.state_manual', { defaultValue: 'Manual price' }),
  };
}

function toneVariant(tone: BadgeTone): 'neutral' | 'blue' | 'success' | 'warning' | 'error' {
  return tone;
}

/* ── Reason codes → the reader's language ──────────────────────────── */

/**
 * Codes that name scoring plumbing, not a finding a reviewer can act on:
 * raw vocabulary tokens (`root:колян`, `unexplained:дюбел`), hash-lane
 * internals and v2 rung/provenance tags (`v2_cell_median`, `v2_primary`,
 * `v2_synonym_retry[0][1]`). They are dropped outright - translating them
 * would only repaint jargon.
 */
function reasonIsPlumbing(code: string): boolean {
  return (
    code.startsWith('root:') ||
    code.startsWith('unexplained:') ||
    code.startsWith('unexplained_extra:') ||
    code.startsWith('v2_') ||
    code.startsWith('roots_identity')
  );
}

/**
 * Ordering aid for the detail line: phrases about a problem (conflicts,
 * vetoes, divergent prices, unproven evidence) lead, positive signals
 * follow. A future warn-code still lands on the warn side by name shape -
 * this never decides WHETHER a code renders, only where in the sentence.
 */
const REASON_WARN_RE =
  /conflict|mismatch|veto|diverg|disagreement|arbitrated|spread|unproven|incompatible|uncovered|incomplete|weak|thin_content|no_content|no_cell|no_bidder|scoring_error|missing|low_semantic|reference_price|candidate_extra_spec|pattern_rejected|structural_row|learned_weak|scope_|unknown|mismatch|no_thickness/;

/**
 * Every matcher reason code worth a reader phrase, keyed on the base code
 * (the part before ':' - payloads like `domain_conflict:masonry:hvac` are
 * enum names and are handled separately or dropped). A code missing from
 * this map produces no text: an untranslated string can never reach the
 * DOM, which is the whole point of the map existing here.
 */
function reasonLabelMap(t: Translate): Record<string, string> {
  return {
    // Word/unit/spec evidence - what the scorer actually compared.
    exact_match: t('cost_match.reason.exact_text', {
      defaultValue: 'A corpus row carries the same wording.',
    }),
    exact_text: t('cost_match.reason.exact_text', {
      defaultValue: 'A corpus row carries the same wording.',
    }),
    strong_overlap: t('cost_match.reason.strong_overlap', {
      defaultValue: 'Every search term was found in this item.',
    }),
    partial_overlap: t('cost_match.reason.partial_overlap', {
      defaultValue: 'Some search terms were found in this item.',
    }),
    weak_overlap: t('cost_match.reason.weak_overlap', {
      defaultValue: 'Few or no search terms matched.',
    }),
    no_content_overlap: t('cost_match.reason.no_content_overlap', {
      defaultValue: 'No content words matched.',
    }),
    thin_content_coverage: t('cost_match.reason.thin_content_coverage', {
      defaultValue: 'Only a single generic word matched.',
    }),
    unit_match: t('cost_match.reason.unit_match', {
      defaultValue: 'Units are compatible.',
    }),
    unit_mismatch: t('cost_match.reason.unit_mismatch', {
      defaultValue: 'Units differ.',
    }),
    unit_veto: t('cost_match.reason.unit_veto', {
      defaultValue: 'A unit conflict rules this row out as price evidence.',
    }),
    unit_unknown: t('cost_match.reason.unit_unknown', {
      defaultValue: 'The unit could not be compared.',
    }),
    action_match: t('cost_match.reason.action_match', {
      defaultValue: 'The declared work agrees.',
    }),
    action_conflict: t('cost_match.reason.action_conflict', {
      defaultValue: 'The declared work differs.',
    }),
    spec_match: t('cost_match.reason.spec_match', {
      defaultValue: 'Declared specifications agree.',
    }),
    spec_conflict: t('cost_match.reason.spec_conflict', {
      defaultValue: 'Declared specifications conflict.',
    }),
    candidate_extra_spec: t('cost_match.reason.candidate_extra_spec', {
      defaultValue: 'The item is more specific than the line.',
    }),
    // How the offered price was arrived at.
    pooled_median: t('cost_match.reason.pooled_median', {
      defaultValue: 'The rate is the median of compatible corpus rows.',
    }),
    pool_divergence: t('cost_match.reason.pool_divergence', {
      defaultValue: 'The pooled prices diverge widely.',
    }),
    pool_diverged: t('cost_match.reason.pool_divergence', {
      defaultValue: 'The pooled prices diverge widely.',
    }),
    corpus_price_disagreement: t('cost_match.reason.corpus_price_disagreement', {
      defaultValue: 'The corpus holds conflicting prices for this item - a person picks.',
    }),
    twin_pool_arbitrated: t('cost_match.reason.twin_pool_arbitrated', {
      defaultValue: 'Rival same-text prices were arbitrated between.',
    }),
    price_spread: t('cost_match.reason.price_spread', {
      defaultValue: 'Stored prices for this description span a wide range.',
    }),
    corpus_rate_divergence: t('cost_match.reason.corpus_rate_divergence', {
      defaultValue: 'This rate sits far from the corpus median.',
    }),
    learned_price_divergence: t('cost_match.reason.learned_price_divergence', {
      defaultValue: 'A past ruling sits far from the corpus median.',
    }),
    reference_price: t('cost_match.reason.reference_price', {
      defaultValue: 'A reference price, not a committed operator price.',
    }),
    // Provenance of the row itself.
    learned_ruling: t('cost_match.reason.learned_ruling', {
      defaultValue: 'The price comes from a past ruling.',
    }),
    learned_replay: t('cost_match.reason.learned_replay', {
      defaultValue: 'A person priced this exact wording before.',
    }),
    learned_weak_origin: t('cost_match.reason.learned_weak_origin', {
      defaultValue: 'A weak past suggestion replayed - it needs re-judging.',
    }),
    pattern_confirmed: t('cost_match.reason.pattern_confirmed', {
      defaultValue: 'A reviewer confirmed this match pattern before.',
    }),
    pattern_rejected: t('cost_match.reason.pattern_rejected', {
      defaultValue: 'A reviewer rejected this match pattern before.',
    }),
    low_semantic_similarity: t('cost_match.reason.low_semantic_similarity', {
      defaultValue: 'The texts may not mean the same thing.',
    }),
    scope_mismatch: t('cost_match.reason.scope_mismatch', {
      defaultValue: 'The declared scope of work differs.',
    }),
    scope_incomplete: t('cost_match.reason.scope_incomplete', {
      defaultValue: 'The item prices only part of the declared scope.',
    }),
    position_declared_price: t('cost_match.reason.position_declared_price', {
      defaultValue: 'The bill line itself declares a price.',
    }),
    synonym_hit: t('cost_match.reason.synonym_hit', {
      defaultValue: 'Found by widening the search with a synonym.',
    }),
    // The parsed-work layer (compare_work / hash lane / v2 gate).
    hash_set_equal: t('cost_match.reason.hash_set_equal', {
      defaultValue: 'The work signatures agree exactly.',
    }),
    hash_subset_match: t('cost_match.reason.hash_subset_match', {
      defaultValue: "The row covers the line's whole work signature.",
    }),
    incomplete_work_identity: t('cost_match.reason.incomplete_work_identity', {
      defaultValue: 'The work identity is not fully proven.',
    }),
    work_context_missing: t('cost_match.reason.work_context_missing', {
      defaultValue: 'The description is a fragment - it names no priced work.',
    }),
    structural_row: t('cost_match.reason.structural_row', {
      defaultValue: 'A section header, not a priceable line.',
    }),
    work_object_conflict: t('cost_match.reason.work_object_conflict', {
      defaultValue: 'The line and this item name different objects.',
    }),
    work_object_unknown: t('cost_match.reason.work_object_unknown', {
      defaultValue: 'The object could not be confirmed.',
    }),
    work_object_unlabeled: t('cost_match.reason.work_object_unlabeled', {
      defaultValue: 'Neither side names the priced object.',
    }),
    work_operation_bundle_conflict: t('cost_match.reason.work_operation_bundle_conflict', {
      defaultValue: 'The declared operations differ.',
    }),
    work_operation_unknown: t('cost_match.reason.work_operation_unknown', {
      defaultValue: 'The operations could not all be verified.',
    }),
    work_scope_conflict: t('cost_match.reason.work_scope_conflict', {
      defaultValue: 'The declared scopes differ.',
    }),
    work_scope_unknown: t('cost_match.reason.work_scope_unknown', {
      defaultValue: 'The scope could not be verified.',
    }),
    work_material_conflict: t('cost_match.reason.work_material_conflict', {
      defaultValue: 'The declared materials differ.',
    }),
    work_material_incomplete: t('cost_match.reason.work_material_incomplete', {
      defaultValue: 'Material detail is missing on one side.',
    }),
    work_location_conflict: t('cost_match.reason.work_location_conflict', {
      defaultValue: 'The declared locations differ.',
    }),
    work_location_incomplete: t('cost_match.reason.work_location_incomplete', {
      defaultValue: 'Location detail is missing on one side.',
    }),
    work_spec_conflict: t('cost_match.reason.work_spec_conflict', {
      defaultValue: 'Declared specifications conflict.',
    }),
    work_spec_incomplete: t('cost_match.reason.work_spec_incomplete', {
      defaultValue: 'A declared specification is unverified.',
    }),
    work_inclusions_incomplete: t('cost_match.reason.work_inclusions_incomplete', {
      defaultValue: 'The included-work detail differs.',
    }),
    work_exclusions_incomplete: t('cost_match.reason.work_exclusions_incomplete', {
      defaultValue: 'The excluded-work detail differs.',
    }),
    work_exclusions_conflict: t('cost_match.reason.work_exclusions_conflict', {
      defaultValue: 'What one side excludes the other includes.',
    }),
    masonry_m2_equiv: t('cost_match.reason.masonry_m2_equiv', {
      defaultValue: 'The per-m² masonry price answers the per-m³ line.',
    }),
    masonry_m3_verbatim: t('cost_match.reason.masonry_m3_verbatim', {
      defaultValue: 'Per-m³ masonry with the same wording.',
    }),
    masonry_m3_thickness: t('cost_match.reason.masonry_m3_thickness', {
      defaultValue: 'A declared thickness bridges the m²/m³ units.',
    }),
    masonry_m3_no_thickness: t('cost_match.reason.masonry_m3_no_thickness', {
      defaultValue: 'A per-m³ masonry row needs a declared thickness.',
    }),
    // v2 gate veto heads - rare on the wire, mapped so a drawer never shows
    // the code when one arrives inside an alternatives payload.
    family_mismatch: t('cost_match.reason.family_mismatch', {
      defaultValue: 'Different work families.',
    }),
    family_unproven: t('cost_match.reason.family_unproven', {
      defaultValue: 'The work family is proven on one side only.',
    }),
    identity_unproven: t('cost_match.reason.identity_unproven', {
      defaultValue: 'The work identity is not proven.',
    }),
    opclass_mismatch: t('cost_match.reason.opclass_mismatch', {
      defaultValue: 'Different price kinds - supply vs labour.',
    }),
    chapter_mismatch: t('cost_match.reason.chapter_mismatch', {
      defaultValue: 'Different bill chapters.',
    }),
    op_incompatible: t('cost_match.reason.op_incompatible', {
      defaultValue: 'The operations point different ways.',
    }),
    op_unproven: t('cost_match.reason.op_unproven', {
      defaultValue: 'The asked-for work is not proven.',
    }),
    material_uncovered: t('cost_match.reason.material_uncovered', {
      defaultValue: 'A declared material is not covered.',
    }),
    attr_conflict: t('cost_match.reason.attr_conflict', {
      defaultValue: 'Declared attributes contradict.',
    }),
    residual_unproven: t('cost_match.reason.residual_unproven', {
      defaultValue: 'Detail words the row never answered.',
    }),
    work_mismatch: t('cost_match.reason.work_mismatch', {
      defaultValue: 'The detail wording differs.',
    }),
    spec_unproven: t('cost_match.reason.spec_unproven', {
      defaultValue: 'A defining specification is not declared.',
    }),
    no_cell_voters: t('cost_match.reason.no_cell_voters', {
      defaultValue: 'No corpus row passed the gates.',
    }),
    no_bidder_voters: t('cost_match.reason.no_bidder_voters', {
      defaultValue: 'The selected company has no offer for this work.',
    }),
    bidder_pinned: t('cost_match.reason.bidder_pinned', {
      defaultValue: 'Priced from the selected company’s own offers only.',
    }),
    scoring_error: t('cost_match.reason.scoring_error', {
      defaultValue: 'This line could not be scored.',
    }),
    domain_conflict: t('cost_match.reason.domain_conflict', {
      defaultValue: 'The line and this price belong to different trades.',
    }),
  };
}

/** The trade names `domain_conflict` payloads carry. */
function domainLabelMap(t: Translate): Record<string, string> {
  return {
    earthworks: t('cost_match.domain.earthworks', { defaultValue: 'earthworks' }),
    structural: t('cost_match.domain.structural', { defaultValue: 'structural concrete works' }),
    masonry: t('cost_match.domain.masonry', { defaultValue: 'masonry works' }),
    finishes: t('cost_match.domain.finishes', { defaultValue: 'interior finishes' }),
    roofing: t('cost_match.domain.roofing', { defaultValue: 'roofing works' }),
    waterproofing: t('cost_match.domain.waterproofing', { defaultValue: 'insulation and waterproofing' }),
    plumbing: t('cost_match.domain.plumbing', { defaultValue: 'plumbing' }),
    hvac: t('cost_match.domain.hvac', { defaultValue: 'HVAC works' }),
    electrical: t('cost_match.domain.electrical', { defaultValue: 'electrical works' }),
    elv: t('cost_match.domain.elv', { defaultValue: 'low-current systems' }),
    metalworks: t('cost_match.domain.metalworks', { defaultValue: 'metal structures' }),
    landscaping: t('cost_match.domain.landscaping', { defaultValue: 'landscaping' }),
    services: t('cost_match.domain.services', { defaultValue: 'a service' }),
    plant_transport: t('cost_match.domain.plant_transport', { defaultValue: 'plant and transport' }),
  };
}

/**
 * A result's reason codes as reader phrases: conflicts first, deduped,
 * capped. Plumbing codes and codes this build does not know produce no
 * phrase, so no untranslated matcher vocabulary can reach the DOM.
 */
function reasonPhrases(
  t: Translate,
  codes: readonly string[] | undefined,
  limit = 3,
): string[] {
  const labels = reasonLabelMap(t);
  const domains = domainLabelMap(t);
  const seen = new Set<string>();
  const warn: string[] = [];
  const info: string[] = [];
  for (const code of codes ?? []) {
    if (reasonIsPlumbing(code)) continue;
    const base = code.split(':', 1)[0] ?? code;
    let phrase = labels[base];
    if (base === 'domain_conflict') {
      // The only payload worth rendering: both names have a translated
      // domain label, else the generic sentence from the map stands.
      const parts = code.split(':');
      const q = domains[parts[1] ?? ''];
      const c = domains[parts[2] ?? ''];
      if (q && c) {
        phrase = t('cost_match.reason.domain_conflict_named', {
          defaultValue:
            'The line is {{query_domain}} and the price belongs to {{candidate_domain}} - different trades never price each other.',
          query_domain: q,
          candidate_domain: c,
        });
      }
    }
    if (!phrase || seen.has(phrase)) continue;
    seen.add(phrase);
    (REASON_WARN_RE.test(base) ? warn : info).push(phrase);
  }
  return [...warn, ...info].slice(0, limit);
}

/* ── Hint codes → the reader's language ────────────────────────────── */

/** Hint codes the backend has real translations for - `hint` is verbatim. */
const SERVER_RENDERED_HINT_CODES = new Set(['empty_query', 'no_candidates', 'no_good_match']);

/**
 * The codes `hint_code` can carry beyond the three above: fragment/section
 * early-outs and the v2 rungs. The server humanises these into English, so
 * they are mapped here instead.
 */
function hintLabelMap(t: Translate): Record<string, string> {
  return {
    work_context_missing: t('cost_match.hint.work_context_missing', {
      defaultValue: 'The description is a fragment - it names no priced work to match.',
    }),
    structural_row: t('cost_match.hint.structural_row', {
      defaultValue: 'This reads as a section header, not a priceable line.',
    }),
    diverged: t('cost_match.hint.diverged', {
      defaultValue: 'Corpus prices for this work disagree too widely to offer one.',
    }),
    unresolved: t('cost_match.hint.unresolved', {
      defaultValue: 'No corpus row passed the gates for this line.',
    }),
    cell_median: t('cost_match.hint.cell_median', {
      defaultValue: 'No offer was kept for this line.',
    }),
    single_voter: t('cost_match.hint.single_voter', {
      defaultValue: 'A single corpus row voted - too thin to offer.',
    }),
  };
}

/**
 * The no-offer sentence in the reader's language, or '' when there is
 * nothing to say. `hint` is trusted only for the three codes the backend
 * translates; every other code is humanised server-side and is mapped
 * here - and an unknown one falls back to no text rather than leaking.
 */
function hintText(
  result: Pick<MatchResult, 'hint_code' | 'hint' | 'reason_codes'>,
  t: Translate,
): string {
  if (SERVER_RENDERED_HINT_CODES.has(result.hint_code)) return result.hint ?? '';
  // A pinned run left the line empty because the chosen company never
  // priced the work - other companies did, so "no row passed" would lie.
  if ((result.reason_codes ?? []).includes('no_bidder_voters')) {
    return reasonLabelMap(t).no_bidder_voters ?? '';
  }
  return hintLabelMap(t)[result.hint_code] ?? '';
}

/* ── The verdict sentence ──────────────────────────────────────────── */

interface Verdict {
  text: string;
  tone: BadgeTone;
}

/**
 * One honest sentence about what the machine found, from the tier the run
 * recorded plus the divergence codes. No codes, no hedging adjectives: a
 * diverged pool says "prices disagree, a person picks", an unmatched line
 * with an offer says "this is the nearest row to judge, not a decision".
 */
function verdictFor(result: MatchResult, tier: MatchTier, t: Translate): Verdict {
  const hasOffer = result.suggested_cost_item_id !== null;
  const bases = (result.reason_codes ?? []).map((code) => code.split(':', 1)[0]);
  const diverged =
    result.hint_code === 'diverged' ||
    bases.some(
      (base) =>
        base === 'pool_diverged' || base === 'pool_divergence' || base === 'corpus_price_disagreement',
    );
  switch (tier) {
    case 'exact':
      return {
        text: t('cost_match.verdict_exact', {
          defaultValue: 'Same wording as a corpus row - confirm to take the price.',
        }),
        tone: 'success',
      };
    case 'high_confidence':
      return {
        text: t('cost_match.verdict_confident', {
          defaultValue: 'The machine is confident in this offer - still a proposal until a person rules.',
        }),
        tone: 'blue',
      };
    case 'needs_review':
      return {
        text: diverged
          ? t('cost_match.verdict_review_diverged', {
              defaultValue: 'The corpus prices disagree - a person picks.',
            })
          : t('cost_match.verdict_review', {
              defaultValue: 'The machine is not sure - judge the offer below.',
            }),
        tone: 'warning',
      };
    default:
      if (hasOffer && diverged) {
        return {
          text: t('cost_match.verdict_unmatched_diverged', {
            defaultValue:
              'The corpus prices disagree too widely to pick one - the row below is the strongest offer to judge, not a decision.',
          }),
          tone: 'warning',
        };
      }
      if (hasOffer) {
        return {
          text: t('cost_match.verdict_unmatched_offer', {
            defaultValue:
              'Nothing scored high enough - the row below is the nearest offer to judge, not a decision.',
          }),
          tone: 'neutral',
        };
      }
      return {
        text: t('cost_match.verdict_unmatched', {
          defaultValue: 'Nothing in this base was close enough to offer.',
        }),
        tone: 'neutral',
      };
  }
}

const VERDICT_TONE_CLASS: Record<BadgeTone, string> = {
  success: 'text-semantic-success',
  blue: 'text-oe-blue-text',
  warning: 'text-[#b45309]',
  neutral: 'text-content-secondary',
  error: 'text-semantic-error',
};

/* ── Small pieces ──────────────────────────────────────────────────────── */

/**
 * A rate with its currency, or an explicit dash.
 *
 * Rates stay strings from the wire to here on purpose, so this formats rather
 * than converts: a base really can carry a row with no usable rate, and a
 * blank cell there reads as a rate of nothing.
 */
function Rate({ value, currency }: { value: string | null; currency: string }) {
  const { t } = useTranslation();
  if (value === null || value === '') {
    return (
      <span className="text-content-tertiary" title={t('cost_match.no_rate_hint', {
        defaultValue: 'This row of the base carries no usable rate.',
      })}>
        {t('cost_match.no_rate', { defaultValue: 'no rate' })}
      </span>
    );
  }
  return (
    <span className="tabular-nums">
      {value} {currency}
    </span>
  );
}

function CountsStrip({ run }: { run: MatchRun }) {
  const { t } = useTranslation();
  const tierLabels = tierLabelMap(t);
  const decisionLabels = decisionLabelMap(t);
  const counts = run.counts;

  const cells: Array<{ label: string; value: number; tone: BadgeTone }> = [
    { label: tierLabels.exact, value: counts.exact, tone: 'success' },
    { label: tierLabels.high_confidence, value: counts.high_confidence, tone: 'blue' },
    { label: tierLabels.needs_review, value: counts.needs_review, tone: 'warning' },
    { label: tierLabels.unmatched, value: counts.unmatched, tone: 'neutral' },
  ];
  const rulings: Array<{ label: string; value: number; tone: BadgeTone }> = [
    { label: decisionLabels.pending, value: counts.pending, tone: 'warning' },
    { label: decisionLabels.confirmed, value: counts.confirmed, tone: 'success' },
    { label: decisionLabels.overridden, value: counts.overridden, tone: 'blue' },
    { label: decisionLabels.rejected, value: counts.rejected, tone: 'neutral' },
    { label: decisionLabels.manual, value: counts.manual, tone: 'success' },
  ];

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-bold uppercase tracking-wide text-content-primary">
          {t('cost_match.counts_machine', { defaultValue: 'What the matcher found' })}
        </span>
        {cells.map((cell) => (
          <Badge key={cell.label} variant={toneVariant(cell.tone)} size="md">
            {cell.label}: <span className="font-bold tabular-nums">{cell.value}</span>
          </Badge>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-bold uppercase tracking-wide text-content-primary">
          {t('cost_match.counts_human', { defaultValue: 'What people ruled' })}
        </span>
        {rulings.map((cell) => (
          <Badge key={cell.label} variant={toneVariant(cell.tone)} size="md">
            {cell.label}: <span className="font-bold tabular-nums">{cell.value}</span>
          </Badge>
        ))}
      </div>
      <p className="text-sm font-medium text-content-secondary leading-snug">
        {t('cost_match.counts_note', {
          defaultValue:
            'The queue is the lines the matcher is not claiming an answer for. Confident and exact lines are still proposals and still need confirming, so an empty queue is not an empty run.',
        })}
      </p>
    </div>
  );
}

/* ── Composing a run ───────────────────────────────────────────────────── */

interface ComposerProps {
  projectId: string;
  onClose: () => void;
  onCreated: (run: MatchRun) => void;
}

/**
 * Paste a bill, pin a base, submit.
 *
 * The paste is parsed here rather than server-side so the person sees what
 * their own separator did before anything is sent: how many lines it found,
 * how many quantities it could not read, and how many rows fall past the cap
 * the request itself cannot carry.
 */
function BillComposer({ projectId, onClose, onCreated }: ComposerProps) {
  const { t, i18n } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const queryClient = useQueryClient();

  const [name, setName] = useState('');
  const [sourceLabel, setSourceLabel] = useState('');
  const [text, setText] = useState('');
  const [costSource, setCostSource] = useState('');
  const [region, setRegion] = useState('');
  const [sourceLocale, setSourceLocale] = useState(i18n.language.split('-')[0]);

  const regionsQuery = useQuery({
    queryKey: ['cost-match', 'regions'],
    queryFn: listCostBaseRegions,
    staleTime: 5 * 60 * 1000,
  });

  const parsed = useMemo(() => parseBillLines(text, MAX_BATCH_LINES), [text]);

  const createMutation = useMutation({
    mutationFn: () =>
      createRun({
        project_id: projectId,
        name: name.trim() || undefined,
        source_label: sourceLabel.trim() || undefined,
        source_locale: sourceLocale || undefined,
        cost_source: costSource || undefined,
        region: region || null,
        lines: parsed.lines,
      }),
    onSuccess: (run) => {
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'runs', projectId] });
      addToast({
        type: 'success',
        title: t('cost_match.run_created', { defaultValue: 'The bill was matched' }),
        message: t('cost_match.run_created_detail', {
          defaultValue: '{{count}} of {{total}} lines still need a person.',
          count: run.counts.queue_length,
          total: run.counts.total,
        }),
      });
      onCreated(run);
    },
    onError: (err) =>
      addToast({
        type: 'error',
        title: t('cost_match.run_create_failed', { defaultValue: 'The bill could not be matched' }),
        message: getErrorMessage(err),
      }),
  });

  const empty = parsed.lines.length === 0;

  return (
    <div className="rounded-lg border border-border bg-surface-primary p-4 space-y-3">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-medium text-content-primary">
            {t('cost_match.composer_title', { defaultValue: 'Match a bill' })}
          </h3>
          <p className="mt-0.5 text-xs text-content-tertiary">
            {t('cost_match.composer_intro', {
              defaultValue:
                'Paste the lines as they came. Columns separated by a tab, a semicolon or a pipe are read as description, unit, quantity and the sender’s own reference; a column pasted on its own is all description.',
            })}
          </p>
        </div>
        <Button variant="ghost" size="sm" icon={<X size={14} />} onClick={onClose}>
          {t('common.cancel', { defaultValue: 'Cancel' })}
        </Button>
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <label className="block">
          <span className="text-xs text-content-secondary">
            {t('cost_match.field_name', { defaultValue: 'Name this run' })}
          </span>
          <input
            className="mt-1 w-full rounded-md border border-border bg-surface-primary px-2 py-1.5 text-sm"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={t('cost_match.field_name_placeholder', {
              defaultValue: 'Groundworks quote, revision B',
            })}
          />
        </label>
        <label className="block">
          <span className="text-xs text-content-secondary">
            {t('cost_match.field_source_label', { defaultValue: 'Where the bill came from' })}
          </span>
          <input
            className="mt-1 w-full rounded-md border border-border bg-surface-primary px-2 py-1.5 text-sm"
            value={sourceLabel}
            onChange={(e) => setSourceLabel(e.target.value)}
            placeholder={t('cost_match.field_source_label_placeholder', {
              defaultValue: 'The subcontractor or the document',
            })}
          />
        </label>
        <label className="block">
          <span className="text-xs text-content-secondary">
            {t('cost_match.field_cost_source', { defaultValue: 'Which cost base' })}
          </span>
          <input
            className="mt-1 w-full rounded-md border border-border bg-surface-primary px-2 py-1.5 text-sm"
            value={costSource}
            onChange={(e) => setCostSource(e.target.value)}
            placeholder={t('cost_match.field_cost_source_placeholder', {
              defaultValue: 'the platform default',
            })}
          />
          <span className="mt-0.5 block text-[11px] text-content-tertiary">
            {t('cost_match.field_cost_source_hint', {
              defaultValue:
                'The base is pinned to the run together with the region, so a line ruled on today cannot later refer to a catalogue that has moved on.',
            })}
          </span>
        </label>
        <label className="block">
          <span className="text-xs text-content-secondary">
            {t('cost_match.field_region', { defaultValue: 'Cost base region' })}
          </span>
          <select
            className="mt-1 w-full rounded-md border border-border bg-surface-primary px-2 py-1.5 text-sm"
            value={region}
            onChange={(e) => setRegion(e.target.value)}
          >
            <option value="">
              {t('cost_match.region_any', { defaultValue: 'Every region loaded' })}
            </option>
            {(regionsQuery.data ?? []).map((code) => (
              <option key={code} value={code}>
                {code}
              </option>
            ))}
          </select>
        </label>
        <label className="block">
          <span className="text-xs text-content-secondary">
            {t('cost_match.field_source_locale', { defaultValue: 'Language of the bill' })}
          </span>
          <input
            className="mt-1 w-full rounded-md border border-border bg-surface-primary px-2 py-1.5 text-sm"
            value={sourceLocale}
            onChange={(e) => setSourceLocale(e.target.value)}
          />
          <span className="mt-0.5 block text-[11px] text-content-tertiary">
            {t('cost_match.field_source_locale_hint', {
              defaultValue:
                'The language the descriptions are written in, which decides how they are scored. Not the language you are reading in.',
            })}
          </span>
        </label>
      </div>

      <label className="block">
        <span className="text-xs text-content-secondary">
          {t('cost_match.field_lines', { defaultValue: 'The bill' })}
        </span>
        <textarea
          className="mt-1 h-40 w-full rounded-md border border-border bg-surface-primary px-2 py-1.5 font-mono text-xs"
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder={t('cost_match.field_lines_placeholder', {
            defaultValue: 'Excavate to reduced level\tm3\t120\tA.01',
          })}
        />
      </label>

      <div className="flex flex-wrap items-center gap-2 text-xs">
        <Badge variant="neutral" size="sm">
          {t('cost_match.parsed_lines', {
            defaultValue: '{{count}} lines read',
            count: parsed.lines.length,
          })}
        </Badge>
        {parsed.unreadableQuantity > 0 && (
          <Badge variant="warning" size="sm">
            {t('cost_match.parsed_unreadable', {
              defaultValue: '{{count}} quantities could not be read',
              count: parsed.unreadableQuantity,
            })}
          </Badge>
        )}
        {parsed.overflow > 0 && (
          <Badge variant="error" size="sm">
            {t('cost_match.parsed_overflow', {
              defaultValue: '{{count}} lines past the limit of {{max}} and not sent',
              count: parsed.overflow,
              max: MAX_BATCH_LINES,
            })}
          </Badge>
        )}
      </div>
      {parsed.unreadableQuantity > 0 && (
        <p className="text-xs text-content-tertiary">
          {t('cost_match.parsed_unreadable_note', {
            defaultValue:
              'Those lines are kept and matched on their description. Only the quantity is dropped, because the batch is refused whole if one figure is not a quantity the schema accepts.',
          })}
        </p>
      )}

      <div className="flex justify-end gap-2">
        <Button
          variant="primary"
          size="sm"
          disabled={empty}
          loading={createMutation.isPending}
          icon={<Layers size={14} />}
          onClick={() => createMutation.mutate()}
        >
          {t('cost_match.submit_run', { defaultValue: 'Match these lines' })}
        </Button>
      </div>
    </div>
  );
}

/* ── Overriding onto an item the reviewer picks ────────────────────────── */

interface OverrideProps {
  run: MatchRun;
  result: MatchResult;
  onCancel: () => void;
  onPick: (
    item: { id: string; code: string; description: string },
    note: string,
    choices: SemanticChoice[],
  ) => void;
  pending: boolean;
}

/**
 * Pick the item this line is really priced against.
 *
 * The runners-up come first because they are already scored against this line,
 * and the search is scoped to the run's own pinned base: the decision endpoint
 * accepts an active item of that exact base and answers 404 for anything else,
 * so offering a wider search would offer targets that cannot be chosen.
 */
function OverridePicker({ run, result, onCancel, onPick, pending }: OverrideProps) {
  const { t, i18n } = useTranslation();
  // The search opens pre-filled with the line's own wording — the reviewer
  // refines it, they never retype it.
  const [query, setQuery] = useState(result.source_description ?? '');
  const [note, setNote] = useState('');
  const [submitted, setSubmitted] = useState('');
  const [selected, setSelected] = useState<{ id: string; code: string; description: string } | null>(null);
  const [choices, setChoices] = useState<SemanticChoice[]>([]);
  const preview = useQuery({
    queryKey: ['cost-match', 'semantic-preview', result.id, selected?.id],
    queryFn: () => previewSemanticLinks(result.id, selected!.id),
    enabled: !!selected,
  });

  const alternatives = useMemo(() => overrideOptions(result), [result]);

  const searchQuery = useQuery({
    queryKey: ['cost-match', 'base-search', run.id, submitted, i18n.language],
    queryFn: () =>
      searchCostBase({
        q: submitted,
        costSource: run.cost_source,
        region: run.region,
        catalogId: run.catalog_id,
        locale: i18n.language,
      }),
    enabled: submitted.trim().length > 1,
  });

  const rows: Array<{ id: string; code: string; description: string; unit: string; rate: string | null; currency: string; scored?: MatchCandidate }> = [];
  for (const candidate of alternatives) {
    if (!candidate.cost_item_id) continue;
    rows.push({
      id: candidate.cost_item_id,
      code: candidate.code,
      description: candidate.description,
      unit: candidate.unit,
      rate: candidate.rate,
      currency: candidate.currency,
      scored: candidate,
    });
  }
  const seen = new Set(rows.map((r) => r.id));
  for (const item of searchQuery.data?.items ?? ([] as CostBaseItem[])) {
    if (seen.has(item.id)) continue;
    rows.push({
      id: item.id,
      code: item.code,
      description: item.description,
      unit: item.unit,
      rate: item.rate === null || item.rate === undefined ? null : String(item.rate),
      currency: item.currency ?? '',
    });
  }

  return (
    <div className="mt-3 rounded-md border border-oe-blue/40 bg-oe-blue-subtle/30 p-3.5 space-y-2.5">
      <div className="flex items-center justify-between">
        <span className="text-sm font-medium text-content-primary">
          {t('cost_match.override_title', { defaultValue: 'Price this line against' })}
        </span>
        <Button variant="ghost" size="sm" onClick={onCancel}>
          {t('common.cancel', { defaultValue: 'Cancel' })}
        </Button>
      </div>

      <form
        className="flex gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          setSubmitted(query);
        }}
      >
        <input
          className="flex-1 rounded-md border border-border bg-surface-primary px-2.5 py-1.5 text-sm"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={t('cost_match.override_search_placeholder', {
            defaultValue: 'Search the base this run is pinned to',
          })}
        />
        <Button type="submit" variant="secondary" size="sm" icon={<Search size={14} />}>
          {t('common.search', { defaultValue: 'Search' })}
        </Button>
      </form>

      <label className="block">
        <span className="text-sm text-content-secondary">
          {t('cost_match.override_note', { defaultValue: 'Why (kept with the ruling)' })}
        </span>
        <input
          className="mt-1 w-full rounded-md border border-border bg-surface-primary px-2.5 py-1.5 text-sm"
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </label>

      {rows.length === 0 ? (
        <p className="text-sm text-content-tertiary">
          {submitted.trim().length > 1
            ? t('cost_match.override_no_hits', {
                defaultValue: 'Nothing in this base matched that. Try fewer words.',
              })
            : t('cost_match.override_prompt', {
                defaultValue:
                  'The matcher offered no runner-up for this line. Search the base for the item it should be priced against.',
              })}
        </p>
      ) : (
        <ul className="max-h-64 space-y-1.5 overflow-y-auto">
          {rows.map((row) => (
            <li key={row.id}>
              <button
                type="button"
                disabled={pending}
                onClick={() => {
                  setSelected({ id: row.id, code: row.code, description: row.description });
                  setChoices([]);
                }}
                className="w-full rounded-md border border-border bg-surface-primary px-2.5 py-2 text-left text-sm hover:bg-surface-secondary disabled:opacity-50"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-content-secondary">{row.code}</span>
                  <span className="flex items-center gap-2">
                    {row.scored?.in_pool && (
                      <Badge variant="blue" size="sm">
                        {t('cost_match.in_pool', { defaultValue: 'counted in median' })}
                      </Badge>
                    )}
                    {row.scored && (
                      <Badge variant={toneVariant(confidenceBand(row.scored.confidence) === 'high' ? 'blue' : 'neutral')} size="sm">
                        {t('cost_match.candidate_score', {
                          defaultValue: 'scored {{percent}}%',
                          percent: confidencePercent(row.scored.confidence),
                        })}
                      </Badge>
                    )}
                    <Rate value={row.rate} currency={row.currency} />
                  </span>
                </div>
                <div className="mt-0.5 text-content-primary">{row.description}</div>
                {row.unit && <div className="text-content-tertiary">{row.unit}</div>}
                {!!row.scored?.matched_tokens?.length && (
                  <div className="mt-1 flex flex-wrap gap-1">
                    {row.scored.matched_tokens.map((token) => (
                      <span
                        key={token}
                        className="rounded bg-oe-blue-subtle px-1.5 py-px text-xs text-content-secondary"
                      >
                        {token}
                      </span>
                    ))}
                  </div>
                )}
              </button>
            </li>
          ))}
        </ul>
      )}
      {selected && <div role="region" aria-label={t('cost_match.override_selected', { defaultValue: 'Selected item' })} className="rounded-md border border-border bg-surface-primary p-3">
        <p className="text-sm font-medium text-content-primary">{selected.code}: {selected.description}</p>
        {preview.isError && <p role="alert" className="text-sm text-semantic-error">
          {t('cost_match.override_links_error', {
            defaultValue: 'Could not load the word links for this item. Pick another or try again.',
          })}
        </p>}
        {preview.data && <SemanticLinkReview links={preview.data} choices={choices}
          onChange={setChoices} disabled={pending} />}
        <Button variant="primary" size="sm"
          disabled={pending || !preview.data}
          onClick={() => onPick(selected, note, choices.map((choice) => ({ ...choice, cost_item_id: selected.id })))}>
          {t('cost_match.override_confirm', { defaultValue: 'Price against this item' })}
        </Button>
      </div>}
    </div>
  );
}

/* ── One line ──────────────────────────────────────────────────────────── */

interface ResultRowProps {
  run: MatchRun;
  result: MatchResult;
  onDecide: (
    result: MatchResult,
    kind: DecisionKind,
    costItemId: string | null,
    note: string,
    rate?: string,
    currency?: string,
    semanticChoices?: SemanticChoice[],
  ) => void;
  pendingId: string | null;
  locked: boolean;
}

/**
 * The AI web-verify record for one line.
 *
 * Rendered as the lead it is: `ai_estimate` is generated market knowledge,
 * not an observed price, so the card carries its range and provenance and
 * the only action is a human "use this figure" - which files a `manual`
 * ruling, the same flow a hand-typed price takes. An ineligible record is
 * the model saying no market price exists, shown for honesty, not hidden.
 */
function WebEstimateCard({
  result,
  onApply,
  busy,
}: {
  result: MatchResult;
  onApply: (rate: string, currency: string) => void;
  busy: boolean;
}) {
  const { t } = useTranslation();
  const estimate = result.web_estimate;
  const [open, setOpen] = useState(false);
  /* The model's confidence band is an enum (`high`/`medium`/`low`) - map it
   * like every other code; an unknown word renders nothing. */
  const aiBand =
    estimate && estimate.ai_confidence
      ? {
          high: t('cost_match.web_conf_high', { defaultValue: 'high confidence' }),
          medium: t('cost_match.web_conf_medium', { defaultValue: 'medium confidence' }),
          low: t('cost_match.web_conf_low', { defaultValue: 'low confidence' }),
        }[estimate.ai_confidence] ?? ''
      : '';
  if (!estimate) return null;

  if (!estimate.eligible) {
    return (
      <p className="mt-2.5 flex items-start gap-1.5 text-sm text-content-tertiary">
        <Sparkles size={14} className="mt-0.5 shrink-0" />
        {t('cost_match.web_estimate_none', {
          defaultValue: 'AI verify found no market price for this line.',
        })}
        {estimate.reason && <span className="italic"> {estimate.reason}</span>}
      </p>
    );
  }

  return (
    <div className="mt-2.5 rounded-lg border border-oe-blue/40 bg-oe-blue-subtle/40 p-3.5">
      {/* Same rhythm as the offer box: label left, figure right. */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-sm font-medium text-content-primary">
          <Sparkles size={14} />
          {estimate.source === 'web_verified'
            ? t('cost_match.web_estimate_web', { defaultValue: 'Web-verified' })
            : t('cost_match.web_estimate_title', { defaultValue: 'AI estimate' })}
          {aiBand && <span className="font-normal text-content-tertiary">({aiBand})</span>}
        </span>
        <span className="text-base font-semibold tabular-nums text-content-primary">
          {estimate.price_median} {estimate.currency}
          <span className="ml-1 text-xs font-normal text-content-tertiary">
            ({estimate.price_min}–{estimate.price_max})
          </span>
        </span>
      </div>
      {estimate.reason && (
        <p className="mt-1 text-sm text-content-tertiary">{estimate.reason}</p>
      )}
      {estimate.sources.length > 0 && (
        <div className="mt-1.5 space-y-1 text-sm">
          {estimate.sources.slice(0, 4).map((s, i) => (
            <a
              key={i}
              href={s.url}
              target="_blank"
              rel="noreferrer"
              className="block truncate text-oe-blue-text hover:underline"
            >
              {s.title || s.url}
            </a>
          ))}
        </div>
      )}
      {(estimate.breakdown.length > 0 || estimate.variants.length > 0) && (
        <button
          type="button"
          className="mt-1.5 text-sm text-oe-blue-text hover:underline"
          onClick={() => setOpen((v) => !v)}
        >
          {open
            ? t('cost_match.web_estimate_hide', { defaultValue: 'Hide breakdown' })
            : t('cost_match.web_estimate_detail', { defaultValue: 'Breakdown and variants' })}
        </button>
      )}
      {open && (
        <div className="mt-1.5 space-y-1 text-sm text-content-secondary">
          {estimate.breakdown.map((b, i) => (
            <div key={i} className="flex justify-between gap-2">
              <span>
                {b.component}: {b.label}
              </span>
              <span className="tabular-nums">
                {b.min}–{b.max}
              </span>
            </div>
          ))}
          {estimate.variants.map((v, i) => (
            <div key={`v${i}`} className="flex justify-between gap-2">
              <span>+ {fmtList(v.modifier ?? [])}</span>
              <span className="tabular-nums">
                {v.price_delta ? `+${v.price_delta[0]}–${v.price_delta[1]}` : v.note}
              </span>
            </div>
          ))}
        </div>
      )}
      <div className="mt-2">
        <Button
          variant="secondary"
          size="sm"
          disabled={busy}
          icon={<Check size={14} />}
          onClick={() => estimate.price_median && onApply(estimate.price_median, estimate.currency)}
        >
          {t('cost_match.web_estimate_apply', {
            defaultValue: 'Use {{rate}} {{currency}}',
            rate: estimate.price_median,
            currency: estimate.currency,
          })}
        </Button>
      </div>
    </div>
  );
}

/** Every clickable word of the line - the reviewer picks which ones the
 * corpus has to literally contain, alongside the confirmed role pairs. */
function lineTerms(description: string): string[] {
  const seen = new Map<string, string>();
  for (const raw of description.split(/[\s,;:()/\\]+/)) {
    const term = raw.replace(/^[-–—.'"*]+|[-–—.'"*]+$/g, '');
    if (term.length >= 2 || /\d/.test(term)) {
      const key = term.toLocaleLowerCase();
      if (!seen.has(key)) seen.set(key, term);
    }
  }
  return [...seen.values()];
}

/**
 * The presented offer row's own stored rate. `suggested_rate` is the
 * decision rate — null BY CONTRACT on diverged/unmatched cards while the
 * offered corpus row still carries its price in `alternatives`. Resolve
 * through the alternatives entry for the suggested row so no surface can
 * claim "no price" next to a corpus row that has one.
 */
function offerRowRate(result: MatchResult): { rate: string | null; currency: string } {
  if (result.suggested_rate) {
    return { rate: result.suggested_rate, currency: result.suggested_currency };
  }
  const alt = (result.alternatives ?? []).find(
    (a) =>
      (result.suggested_cost_item_id !== null &&
        a.cost_item_id === result.suggested_cost_item_id) ||
      (result.suggested_code !== '' && a.code === result.suggested_code),
  );
  return {
    rate: alt?.rate ?? null,
    currency: result.suggested_currency || alt?.currency || '',
  };
}

/**
 * Web-check query contract lives in shared/lib/websearch — one builder for
 * every surface (this link, the BOQ candidates drawer, future doors).
 */
function webSearchQuery(result: MatchResult): string {
  return buildWebSearchQuery(result.source_description, result.source_unit);
}

/**
 * "Search by selected criteria" — the reviewer's confirmed word-pairs and the
 * line words they clicked become hard constraints on a fresh whole-corpus
 * scan, and the ranked survivors are offered as pickable override targets.
 * Each pick re-runs the word-pair panel against the chosen row so the ruling
 * carries its own links, the same shape an ordinary override records.
 */
function CriteriaSearchPanel({
  result,
  links,
  choices,
  pending,
  onDecide,
}: {
  result: MatchResult;
  links: SemanticLink[];
  choices: SemanticChoice[];
  pending: boolean;
  onDecide: ResultRowProps['onDecide'];
}) {
  const { t } = useTranslation();
  const [hits, setHits] = useState<CriteriaSearchHit[] | null>(null);
  const [scanned, setScanned] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [pick, setPick] = useState<CriteriaSearchHit | null>(null);
  const [pickChoices, setPickChoices] = useState<SemanticChoice[]>([]);
  const [selectedTerms, setSelectedTerms] = useState<string[]>([]);
  const [customTerm, setCustomTerm] = useState('');
  const terms = useMemo(() => lineTerms(result.source_description), [result.source_description]);
  const customTerms = useMemo(
    () => selectedTerms.filter((term) => !terms.includes(term)),
    [selectedTerms, terms],
  );
  const preview = useQuery({
    queryKey: ['cost-match', 'semantic-preview', result.id, pick?.cost_item_id],
    queryFn: () => previewSemanticLinks(result.id, pick!.cost_item_id),
    enabled: !!pick,
  });

  const sameLinks = links.filter((link) =>
    choices.some((c) => c.link_id === link.id && c.verdict === 'same'));
  const sameRoles = sameLinks.map((link) => link.role);
  const ready = sameLinks.length > 0 || selectedTerms.length > 0;

  const toggleTerm = (term: string) => {
    setSelectedTerms((current) =>
      current.includes(term) ? current.filter((t2) => t2 !== term) : [...current, term]);
  };

  // The chips only offer words the line happens to contain - the corpus row
  // the reviewer is looking for may name the work differently, so any word
  // (or row code, like "СМР-0242") can be typed in as an extra constraint.
  const addCustomTerm = () => {
    const term = customTerm.trim();
    if (!term) return;
    setSelectedTerms((current) =>
      current.some((t2) => t2.toLocaleLowerCase() === term.toLocaleLowerCase())
        ? current
        : [...current, term]);
    setCustomTerm('');
  };

  const runSearch = async () => {
    setBusy(true);
    setError('');
    setPick(null);
    try {
      const offer = offerRowRate(result);
      const targetRate =
        offer.currency === 'EUR' && offer.rate ? Number(offer.rate) : undefined;
      const response = await criteriaSearch(result.id, {
        links: sameLinks.map((link) => ({
          role: link.role,
          query: link.query,
          candidate: link.candidate,
        })),
        terms: selectedTerms,
        unit: result.source_unit,
        ...(Number.isFinite(targetRate) ? { target_rate_eur: targetRate } : {}),
      });
      setHits(response.items);
      setScanned(response.scanned);
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const criteriaLabel = fmtList([...sameRoles, ...selectedTerms]);

  return (
    <div className="mt-2.5 rounded-md border border-oe-blue/30 bg-oe-blue-subtle/20 p-3">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="mr-1 text-sm text-content-tertiary">
          {t('cost_match.criteria_terms_hint', { defaultValue: 'Line words:' })}
        </span>
        {terms.map((term) => {
          const active = selectedTerms.includes(term);
          return (
            <button
              key={term}
              type="button"
              disabled={pending}
              onClick={() => toggleTerm(term)}
              className={`rounded border px-2 py-1 text-sm disabled:opacity-50 ${
                active
                  ? 'border-oe-blue bg-oe-blue-subtle text-content-primary'
                  : 'border-border bg-surface-primary text-content-secondary hover:bg-surface-secondary'
              }`}
            >
              {term}
            </button>
          );
        })}
        {customTerms.map((term) => (
          <button
            key={term}
            type="button"
            disabled={pending}
            onClick={() => toggleTerm(term)}
            title={t('cost_match.criteria_custom_term_hint', {
              defaultValue: 'Typed constraint - click to remove',
            })}
            className="rounded border border-oe-blue bg-oe-blue-subtle px-2 py-1 text-sm font-medium text-content-primary"
          >
            {term} ×
          </button>
        ))}
        <input
          className="w-40 rounded border border-dashed border-border bg-surface-primary px-2 py-1 text-sm text-content-primary placeholder:text-content-tertiary"
          value={customTerm}
          disabled={pending}
          placeholder={t('cost_match.criteria_add_term', {
            defaultValue: '+ word or code',
          })}
          onChange={(e) => setCustomTerm(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              addCustomTerm();
            }
          }}
          onBlur={addCustomTerm}
        />
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <Button
          variant="secondary"
          size="sm"
          loading={busy}
          disabled={!ready}
          icon={<Search size={14} />}
          onClick={runSearch}
        >
          {t('cost_match.criteria_search', { defaultValue: 'Search by selected criteria' })}
        </Button>
        <span className="text-sm text-content-tertiary">
          {t('cost_match.criteria_hint', {
            defaultValue: 'Confirmed pairs and clicked words become constraints against the whole corpus.',
          })}
        </span>
      </div>
      {error && (
        <p role="alert" className="mt-2 text-sm text-semantic-error">
          {error}
        </p>
      )}
      {hits !== null && (
        <div className="mt-2.5">
          <p className="text-sm text-content-tertiary">
            {t('cost_match.criteria_scanned', {
              defaultValue: '{{hits}} rows from {{scanned}} corpus candidates satisfy the criteria',
              hits: hits.length,
              scanned,
            })}
          </p>
          {hits.length === 0 ? (
            <p className="mt-1.5 text-sm text-content-tertiary">
              {t('cost_match.criteria_none', {
                defaultValue: 'Nothing in the corpus satisfies these criteria together.',
              })}
            </p>
          ) : (
            <ul className="mt-1.5 max-h-56 space-y-1.5 overflow-y-auto">
              {hits.map((hit) => (
                <li key={hit.cost_item_id}>
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => {
                      setPick(pick?.cost_item_id === hit.cost_item_id ? null : hit);
                      setPickChoices([]);
                    }}
                    className={`w-full rounded-md border px-2.5 py-2 text-left text-sm hover:bg-surface-secondary disabled:opacity-50 ${
                      pick?.cost_item_id === hit.cost_item_id
                        ? 'border-oe-blue bg-oe-blue-subtle'
                        : 'border-border bg-surface-primary'
                    } ${hit.matched === false ? 'opacity-60' : ''}`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-content-secondary">{hit.code}</span>
                      <span className="flex items-center gap-2">
                        <Badge variant="neutral" size="sm">{hit.cost_source}</Badge>
                        {hit.matched === false && (
                          <Badge variant="neutral" size="sm">
                            {t('cost_match.criteria_unit_mismatch', {
                              defaultValue: 'different unit',
                            })}
                          </Badge>
                        )}
                        <Badge
                          variant={confidenceBand(hit.confidence) === 'high' ? 'blue' : 'neutral'}
                          size="sm"
                        >
                          {confidencePercent(hit.confidence)}%
                        </Badge>
                        <Rate value={hit.rate} currency={hit.currency} />
                      </span>
                    </div>
                    <div className="mt-0.5 text-content-primary">{hit.description}</div>
                    {hit.unit && (
                      <div
                        className={
                          hit.matched === false
                            ? 'font-medium text-semantic-warning'
                            : 'text-content-tertiary'
                        }
                      >
                        {hit.unit}
                      </div>
                    )}
                  </button>
                </li>
              ))}
            </ul>
          )}
          {pick && (
            <div className="mt-2.5 rounded-md border border-border bg-surface-primary p-3">
              <p className="text-sm font-medium text-content-primary">
                {pick.code}: {pick.description}
              </p>
              {preview.isError && (
                <p role="alert" className="text-sm text-semantic-error">
                  {t('cost_match.override_links_error', {
                    defaultValue: 'Could not load the word links for this item.',
                  })}
                </p>
              )}
              {preview.data && (
                <SemanticLinkReview
                  links={preview.data}
                  choices={pickChoices}
                  onChange={setPickChoices}
                  disabled={pending}
                />
              )}
              <Button
                variant="primary"
                size="sm"
                disabled={pending || !preview.data}
                onClick={() =>
                  onDecide(
                    result,
                    'overridden',
                    pick.cost_item_id,
                    t('cost_match.criteria_pick_note', {
                      defaultValue: 'picked from criteria search ({{roles}})',
                      roles: criteriaLabel,
                    }),
                    undefined,
                    undefined,
                    pickChoices.map((choice) => ({ ...choice, cost_item_id: pick.cost_item_id })),
                  )
                }
              >
                {t('cost_match.override_confirm', { defaultValue: 'Price against this item' })}
              </Button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/** The bill's repeated lines, clustered identical / similar / variant.
 * Selecting members and one rate writes the price on every selected row -
 * each line goes through the ordinary update path, so each earns its own
 * audit entry and corpus-learned evidence. */
function DuplicateGroupsPanel({
  boqId,
  onApplied,
}: {
  boqId: string;
  onApplied: () => void;
}) {
  const { t } = useTranslation();
  const groupsQuery = useQuery({
    queryKey: ['cost-match', 'duplicate-groups', boqId],
    queryFn: () => getDuplicateGroups(boqId),
  });
  const [expanded, setExpanded] = useState(false);
  const [openGroups, setOpenGroups] = useState<Set<number>>(new Set());
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [rate, setRate] = useState('');
  const [error, setError] = useState('');
  const applyMutation = useMutation({
    mutationFn: ({ ids, value }: { ids: string[]; value: string }) =>
      bulkRatePositions(boqId, ids, value),
    onSuccess: (result, variables) => {
      setSelected((current) => {
        const next = new Set(current);
        variables.ids.forEach((id) => next.delete(id));
        return next;
      });
      onApplied();
      if (result.failed_ids.length) {
        setError(
          t('cost_match.duplicates_partial', {
            defaultValue: '{{count}} lines could not be priced.',
            count: result.failed_ids.length,
          }),
        );
      }
    },
    onError: (err) => setError(getErrorMessage(err)),
  });

  const groups = groupsQuery.data ?? [];
  if (!groupsQuery.isLoading && !groups.length) return null;
  const memberCount = groups.reduce((sum, group) => sum + group.members.length, 0);

  const kindLabel = (kind: DuplicateGroup['kind']) =>
    kind === 'identical'
      ? t('cost_match.duplicates_identical', { defaultValue: 'identical' })
      : kind === 'similar'
        ? t('cost_match.duplicates_similar', { defaultValue: 'similar' })
        : t('cost_match.duplicates_variant', { defaultValue: 'variant' });

  const toggleMember = (id: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleGroup = (group: DuplicateGroup) => {
    setSelected((current) => {
      const next = new Set(current);
      const unpriced = group.members.filter((m) => !m.priced);
      const allIn = unpriced.every((m) => next.has(m.position_id));
      unpriced.forEach((m) => (allIn ? next.delete(m.position_id) : next.add(m.position_id)));
      return next;
    });
  };

  const apply = (ids: string[], value: string) => {
    setError('');
    if (!value.trim()) {
      setError(t('cost_match.duplicates_need_rate', { defaultValue: 'Enter a rate first.' }));
      return;
    }
    applyMutation.mutate({ ids, value: value.trim() });
  };

  return (
    <div className="rounded-md border border-border bg-surface-secondary/40">
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="flex w-full items-center justify-between px-3.5 py-2.5 text-left text-sm text-content-secondary hover:bg-surface-secondary"
      >
        <span>
          {t('cost_match.duplicates_title', {
            defaultValue: 'Repeating lines: {{groups}} groups covering {{lines}} lines',
            groups: groups.length,
            lines: memberCount,
          })}
        </span>
        <Badge variant="neutral" size="sm">{expanded ? '−' : '+'}</Badge>
      </button>
      {expanded && (
        <div className="border-t border-border px-3 py-2">
          {error && (
            <p role="alert" className="mb-2 text-sm text-semantic-error">{error}</p>
          )}
          <div className="mb-2 flex flex-wrap items-center gap-2">
            <input
              type="text"
              inputMode="decimal"
              value={rate}
              onChange={(e) => setRate(e.target.value)}
              placeholder={t('cost_match.duplicates_rate_ph', { defaultValue: 'Rate to apply' })}
              className="w-28 rounded-md border border-border bg-surface-primary px-2.5 py-1.5 text-sm"
            />
            <Button
              variant="secondary"
              size="sm"
              loading={applyMutation.isPending}
              disabled={!selected.size}
              onClick={() => apply([...selected], rate)}
            >
              {t('cost_match.duplicates_apply_selected', {
                defaultValue: 'Apply to {{count}} selected',
                count: selected.size,
              })}
            </Button>
          </div>
          <ul className="max-h-80 space-y-1.5 overflow-y-auto">
            {groups.map((group, index) => {
              const unpriced = group.members.filter((m) => !m.priced);
              const pricedMember = group.members.find((m) => m.priced);
              const open = openGroups.has(index);
              return (
                <li key={index} className="rounded border border-border bg-surface-primary">
                  <div className="flex items-center gap-2 px-2.5 py-2">
                    <button
                      type="button"
                      onClick={() =>
                        setOpenGroups((current) => {
                          const next = new Set(current);
                          if (next.has(index)) next.delete(index);
                          else next.add(index);
                          return next;
                        })
                      }
                      className="min-w-0 flex-1 text-left"
                    >
                      <span className="block truncate text-sm text-content-primary">
                        {group.members[0]?.description ?? ''}
                      </span>
                    </button>
                    <Badge
                      variant={group.kind === 'identical' ? 'blue' : 'neutral'}
                      size="sm"
                    >
                      {kindLabel(group.kind)} ×{group.members.length}
                    </Badge>
                    <button
                      type="button"
                      onClick={() => toggleGroup(group)}
                      className="text-sm text-oe-blue hover:underline"
                    >
                      {t('cost_match.duplicates_select', { defaultValue: 'select' })}
                    </button>
                  </div>
                  {group.kind === 'identical' && pricedMember && unpriced.length > 0 && (
                    <div className="border-t border-border px-2.5 py-2">
                      <button
                        type="button"
                        disabled={applyMutation.isPending}
                        onClick={() => apply(unpriced.map((m) => m.position_id), pricedMember.unit_rate)}
                        className="text-sm text-oe-blue hover:underline disabled:opacity-50"
                      >
                        {t('cost_match.duplicates_apply_sibling', {
                          defaultValue: 'Apply {{rate}} to the {{count}} identical lines',
                          rate: pricedMember.unit_rate,
                          count: unpriced.length,
                        })}
                      </button>
                    </div>
                  )}
                  {open && (
                    <ul className="space-y-1 border-t border-border px-2.5 py-2">
                      {group.members.map((member) => (
                        <li key={member.position_id} className="flex items-center gap-2 text-sm">
                          {!member.priced && (
                            <input
                              type="checkbox"
                              checked={selected.has(member.position_id)}
                              onChange={() => toggleMember(member.position_id)}
                            />
                          )}
                          <span className="w-10 shrink-0 font-mono text-content-tertiary">
                            {member.source_ref}
                          </span>
                          <span className="min-w-0 flex-1 truncate text-content-secondary">
                            {member.description}
                          </span>
                          <span className="shrink-0 text-content-tertiary">
                            {member.quantity} {member.unit}
                          </span>
                          {member.priced && (
                            <span className="shrink-0 text-content-primary">
                              <Rate value={member.unit_rate} currency="EUR" />
                            </span>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </div>
  );
}

/**
 * One alternative the matcher kept on the result - a runner-up corpus row,
 * rendered as evidence: its rate, its band, which line words it answered,
 * whether it voted in the median, and its reason codes as phrases (never
 * raw - the same `reasonPhrases` map the verdict uses).
 */
function AlternativeRow({ alt }: { alt: MatchCandidate }) {
  const { t } = useTranslation();
  const phrases = reasonPhrases(t, alt.reason_codes, 2);
  /* `band` is the matcher's own traffic light, resolved server-side -
   * shown beside the percent so both read at a glance. An unknown band
   * word drops out of the label rather than rendering raw. */
  const bandLabel =
    alt.band === 'high'
      ? t('cost_match.band_high', { defaultValue: 'high' })
      : alt.band === 'medium'
        ? t('cost_match.band_medium', { defaultValue: 'medium' })
        : alt.band === 'low'
          ? t('cost_match.band_low', { defaultValue: 'low' })
          : '';
  return (
    <li className="rounded-md border border-border bg-surface-primary px-3 py-2.5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          {/* head_match leads - the same-work-phrase marker comes first. */}
          {alt.head_match && (
            <Badge variant="blue" size="sm" className="mr-1.5 align-middle">
              {t('cost_match.head_match', { defaultValue: 'same work phrase' })}
            </Badge>
          )}
          <span className="text-sm font-medium leading-snug text-content-primary">
            {alt.description}
          </span>
        </div>
        <span className="shrink-0 text-right text-base font-semibold text-content-primary">
          <Rate value={alt.rate} currency={alt.currency} />
        </span>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-content-tertiary">
        <span className="font-mono">{alt.code || '—'}</span>
        {alt.unit && <span>{alt.unit}</span>}
        <Badge
          variant={confidenceBand(alt.confidence) === 'high' ? 'blue' : 'neutral'}
          size="sm"
        >
          {confidencePercent(alt.confidence)}%{bandLabel ? ` · ${bandLabel}` : ''}
        </Badge>
        {alt.in_pool && (
          <Badge variant="blue" size="sm">
            {t('cost_match.in_pool', { defaultValue: 'counted in median' })}
          </Badge>
        )}
        {phrases.map((phrase) => (
          <span key={phrase}>{phrase}</span>
        ))}
      </div>
      {!!alt.matched_tokens?.length && (
        <div
          className="mt-1.5 flex flex-wrap gap-1"
          title={t('cost_match.matched_tokens_hint', {
            defaultValue: 'Line words this row answered',
          })}
        >
          {alt.matched_tokens.map((token) => (
            <span
              key={token}
              className="rounded bg-oe-blue-subtle px-1.5 py-px text-xs text-content-secondary"
            >
              {token}
            </span>
          ))}
        </div>
      )}
      {!!alt.unmatched_tokens?.length && (
        <div
          className="mt-1.5 flex flex-wrap gap-1"
          title={t('cost_match.unmatched_tokens_hint', {
            defaultValue: 'Line words this row never answered',
          })}
        >
          {alt.unmatched_tokens.map((token) => (
            <span
              key={token}
              className="rounded bg-surface-secondary px-1.5 py-px text-xs text-content-tertiary"
            >
              {token}
            </span>
          ))}
        </div>
      )}
    </li>
  );
}

/* Exported so the no-jargon render contract can be tested directly. */
export function ResultRow({ run, result, onDecide, pendingId, locked }: ResultRowProps) {
  const { t } = useTranslation();
  const tierLabels = tierLabelMap(t);
  const decisionLabels = decisionLabelMap(t);
  const [overriding, setOverriding] = useState(false);
  const [manualOpen, setManualOpen] = useState(false);
  const [manualRate, setManualRate] = useState('');
  const [manualCurrency, setManualCurrency] = useState('EUR');
  const [semanticChoices, setSemanticChoices] = useState<SemanticChoice[]>([]);
  /* Evidence is what a pending line is judged on, so the drawer starts
   * open while the line still waits for a ruling and folds away behind
   * the record once decided. */
  const [evidenceOpen, setEvidenceOpen] = useState(decisionStateOf(result) === 'pending');
  const semanticLinks = (Array.isArray(result.factors?.semantic_links)
    ? result.factors.semantic_links : []) as SemanticLink[];
  const confirmedLinks = (Array.isArray(result.factors?.human_semantic_links)
    ? result.factors.human_semantic_links : []) as SemanticLink[];
  useEffect(() => setSemanticChoices([]), [result.id, result.updated_at]);

  /* Every verdict click is logged server-side as a review event, so the
   * review pass can be replayed afterwards. Fire-and-forget: telemetry must
   * never break or hold up the review it records. */
  const recordChoices = (next: SemanticChoice[]) => {
    const before = new Map(semanticChoices.map((c) => [c.link_id, c.verdict]));
    for (const link of semanticLinks) {
      const was = before.get(link.id);
      const now = next.find((c) => c.link_id === link.id)?.verdict;
      if (was === now) continue;
      postReviewEvent(result.id, {
        event_type: 'verdict',
        payload: {
          link_id: link.id,
          role: link.role,
          verdict: now ?? null,
          query: link.query,
          candidate: link.candidate,
        },
      }).catch(() => {});
    }
    setSemanticChoices(next);
  };

  const isPrivileged = useIsPrivileged();
  const addToast = useToastStore((s) => s.addToast);
  /* Promote = the admin lane that declares a typed ruling price as corpus
   * evidence (the deliberate counterpart of the matcher write-freeze). It
   * only appears when the line's current ruling carries a typed price —
   * `manual` state — and only for admin-grade roles. */
  const [promoted, setPromoted] = useState<{ code: string; dedupe: boolean } | null>(null);
  useEffect(() => setPromoted(null), [result.id, result.updated_at]);
  const promoteMutation = useMutation({
    mutationFn: () => promoteOperatorPrice(result.id),
    onSuccess: (r) => {
      setPromoted({
        code: r.code ?? '',
        dedupe: Boolean(r.already_promoted || r.already_evidence),
      });
      addToast({
        type: 'success',
        title: r.promoted
          ? t('cost_match.promoted_title', { defaultValue: 'Price added to corpus' })
          : t('cost_match.promote_dup_title', { defaultValue: 'Already in corpus' }),
        message: r.matcher_note,
      });
    },
    onError: (err) =>
      addToast({
        type: 'error',
        title: t('cost_match.promote_failed', { defaultValue: 'The price could not be promoted' }),
        message: getErrorMessage(err),
      }),
  });

  const tier = resultTier(result);
  const state = decisionStateOf(result);
  const adopted = adoptedItem(result);
  const manualPrice = manualPriceOf(result);
  const ruling = currentDecision(result);
  const busy = pendingId === result.id;
  const verdict = verdictFor(result, tier, t);
  const details = reasonPhrases(t, result.reason_codes, 3);
  const hint = hintText(result, t);
  const alternatives = result.alternatives ?? [];
  /* The drawer shows only while there is anything in it: alternatives or a
   * live criteria search (locked rows take no new evidence). */
  const hasEvidence = alternatives.length > 0 || !locked;
  /* An undecided line at a tier the machine does not stand behind must
   * frame the offer as the best row to judge - never as the pick. */
  const offerIsJudged = state === 'pending' && (tier === 'needs_review' || tier === 'unmatched');
  const offer = offerRowRate(result);

  /* The status cluster lives in the offer header, right-aligned and
   * capped at three: tier, confidence, ruling. The line stays a clean
   * headline and the offer carries its own provenance. */
  const statusBadges = (
    <span className="flex flex-wrap items-center justify-end gap-1.5">
      <Badge variant={toneVariant(tierTone(tier))} size="md">
        {tierLabels[tier]}
      </Badge>
      {tier !== 'unmatched' && (
        <Badge variant="neutral" size="sm">
          {t('cost_match.confidence_percent', {
            defaultValue: '{{percent}}%',
            percent: confidencePercent(result.confidence),
          })}
        </Badge>
      )}
      <Badge variant={toneVariant(decisionTone(state))} size="md">
        {decisionLabels[state]}
      </Badge>
    </span>
  );

  return (
    <li className="rounded-lg border border-border bg-surface-primary p-5">

      {/* ── The line: the description is the headline; identifiers sit
          in one quiet meta row underneath. ── */}
      <p className="text-lg font-semibold leading-snug text-content-primary">
        {result.source_description || (
          <span className="text-content-tertiary">
            {t('cost_match.blank_description', { defaultValue: 'blank line in the bill' })}
          </span>
        )}
      </p>
      <p className="mt-1.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-sm text-content-tertiary">
        <span className="tabular-nums">
          {t('cost_match.line_no', { defaultValue: 'line {{no}}', no: result.line_no })}
        </span>
        {result.position_ordinal && (
          <span className="tabular-nums">§{result.position_ordinal}</span>
        )}
        {result.source_quantity && (
          <span className="font-medium tabular-nums text-content-secondary">
            {result.source_quantity} {result.source_unit}
          </span>
        )}
        {!result.source_quantity && result.source_unit && (
          <span>{result.source_unit}</span>
        )}
        {result.source_ref && (
          <span className="font-mono">{result.source_ref}</span>
        )}
      </p>

      {/* ── The offer: the suggested item and its rate, large. ────── */}
      {result.suggested_cost_item_id ? (
        <div
          className={`mt-4 rounded-lg border p-4 ${
            offerIsJudged
              ? 'border-semantic-warning/40 bg-semantic-warning-bg/20'
              : 'border-oe-blue/40 bg-surface-secondary'
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-bold uppercase tracking-wide text-content-secondary">
              {offerIsJudged
                ? t('cost_match.offer_to_judge', {
                    defaultValue: 'The strongest offer to judge - not a decision',
                  })
                : t('cost_match.offer_title', { defaultValue: 'The offer' })}
            </span>
            {statusBadges}
          </div>
          <div className="mt-2.5 flex flex-wrap items-start justify-between gap-4">
            <div className="min-w-0 flex-1">
              <span className="font-mono text-sm font-medium text-content-secondary">
                {result.suggested_code}
              </span>
              <div className="mt-0.5 text-base font-medium leading-snug text-content-primary">
                {result.suggested_description}
              </div>
              {result.suggested_unit && (
                <div className="mt-0.5 text-sm text-content-tertiary">{result.suggested_unit}</div>
              )}
            </div>
            <div className="shrink-0 text-right">
              {offer.rate ? (
                <>
                  <span className="text-2xl font-bold leading-none tabular-nums text-content-primary">
                    {offer.rate}
                  </span>
                  <span className="ml-1.5 text-sm font-medium text-content-secondary">
                    {offer.currency}
                  </span>
                </>
              ) : (
                <span className="text-sm text-content-tertiary">
                  {t('cost_match.no_rate', { defaultValue: 'no rate' })}
                </span>
              )}
            </div>
          </div>
        </div>
      ) : (
        <div className="mt-4 rounded-lg border border-dashed border-border bg-surface-secondary/50 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-bold uppercase tracking-wide text-content-secondary">
              {t('cost_match.offer_none', { defaultValue: 'No offer' })}
            </span>
            {statusBadges}
          </div>
          <p className="mt-2 text-sm leading-relaxed text-content-secondary">
            {hint ||
              t('cost_match.no_candidate', {
                defaultValue: 'Nothing in this base was close enough to offer.',
              })}
          </p>
        </div>
      )}

      {/* ── Why: the verdict sentence, the hint, and the reason codes
          as translated chips - conflicts first, never a raw code. ── */}
      <p className={`mt-4 text-base font-semibold leading-snug ${VERDICT_TONE_CLASS[verdict.tone]}`}>
        {verdict.text}
      </p>
      {result.suggested_cost_item_id && hint && (
        <p className="mt-1 text-sm leading-relaxed text-content-tertiary">{hint}</p>
      )}
      {details.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-1.5">
          {details.map((phrase) => (
            <span
              key={phrase}
              className="rounded-md bg-surface-secondary px-2 py-0.5 text-xs font-medium text-content-secondary"
            >
              {phrase}
            </span>
          ))}
        </div>
      )}
      {result.tie && (
        <p className="mt-2 flex items-start gap-1.5 text-sm text-[#b45309]">
          <AlertTriangle size={14} className="mt-0.5 shrink-0" />
          {t('cost_match.tie_note', {
            defaultValue:
              'A second item scored exactly the same. The winner was picked by input order, which is not a judgement about which one is right.',
          })}
        </p>
      )}

      {/* What the project actually took. Never the suggestion once ruled. */}
      {adopted && (
        <div className="mt-3 rounded-md border border-semantic-success/40 bg-semantic-success-bg/40 p-3">
          <div className="flex items-center justify-between gap-2 text-sm">
            <span className="flex items-center gap-1.5 font-medium text-content-primary">
              <Check size={14} />
              {t('cost_match.adopted_title', { defaultValue: 'Priced against' })}
            </span>
            <Rate value={adopted.rate} currency={adopted.currency} />
          </div>
          <div className="mt-1 text-sm">
            <span className="font-mono text-content-secondary">{adopted.code}</span>{' '}
            <span className="text-content-primary">{adopted.description}</span>
          </div>
        </div>
      )}
      {manualPrice && (
        <div className="mt-3 rounded-md border border-semantic-success/40 bg-semantic-success-bg/40 p-3">
          <div className="flex items-center justify-between gap-2 text-sm">
            <span className="flex items-center gap-1.5 font-medium text-content-primary">
              <Check size={14} />
              {t('cost_match.adopted_manual', { defaultValue: 'Priced manually' })}
            </span>
            <Rate value={manualPrice.rate} currency={manualPrice.currency} />
          </div>
        </div>
      )}
      {state === 'rejected' && (
        <p className="mt-3 text-sm text-content-tertiary">
          {t('cost_match.rejected_note', {
            defaultValue: 'Ruled that nothing in this base fits this line.',
          })}
        </p>
      )}
      {ruling?.note && (
        <p className="mt-1.5 text-sm italic text-content-tertiary">{ruling.note}</p>
      )}

      {/* The role-by-role bridges a reviewer judges before the ruling. */}
      {!locked && result.suggested_cost_item_id && (
        <SemanticLinkReview
          links={semanticLinks}
          choices={semanticChoices}
          onChange={recordChoices}
          disabled={busy || locked}
          previouslyConfirmed={confirmedLinks.map((link) => link.id)}
        />
      )}

      {/* ── The actions: the ruling buttons, wired unchanged. Confirm
          is the one filled action; every other ruling stays ghosted
          and the web check trails last. ── */}
      {!locked && (
        <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-border pt-4">
          {canConfirm(result) && (
            <Button
              variant="primary"
              size="md"
              disabled={busy}
              icon={<Check size={14} />}
              onClick={() => onDecide(result, 'confirmed', null, '', undefined, undefined, semanticChoices)}
            >
              {t('cost_match.action_confirm', { defaultValue: 'Confirm' })}
            </Button>
          )}
          <Button
            variant="ghost"
            size="md"
            disabled={busy}
            icon={<Replace size={14} />}
            onClick={() => setOverriding((open) => !open)}
          >
            {t('cost_match.action_override', { defaultValue: 'Price against something else' })}
          </Button>
          <Button
            variant="ghost"
            size="md"
            disabled={busy}
            onClick={() => setManualOpen((open) => !open)}
          >
            {t('cost_match.action_manual', { defaultValue: 'Set price' })}
          </Button>
          <Button
            variant="ghost"
            size="md"
            disabled={busy}
            icon={<X size={14} />}
            onClick={() => onDecide(result, 'rejected', null, '', undefined, undefined, semanticChoices)}
          >
            {t('cost_match.action_reject', { defaultValue: 'Nothing here fits' })}
          </Button>
          {state === 'pending' && result.source_description && (
            <a
              href={`https://www.google.com/search?q=${encodeURIComponent(webSearchQuery(result))}`}
              target="_blank"
              rel="noreferrer"
              title={t('cost_match.websearch_hint', {
                defaultValue: 'Search the web: full line + "цена крайна евро" + unit',
              })}
              className="ml-auto inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-sm text-content-tertiary hover:bg-surface-secondary hover:text-content-primary"
            >
              <Globe size={14} />
              {t('cost_match.websearch', { defaultValue: 'Web' })}
            </a>
          )}
          {isPrivileged && state === 'manual' && !promoted && (
            <Button
              variant="ghost"
              size="md"
              disabled={busy || promoteMutation.isPending}
              icon={<ShieldCheck size={14} />}
              title={t('cost_match.promote_hint', {
                defaultValue: 'Declare this typed price as corpus evidence (operator_pricelist)',
              })}
              onClick={() => promoteMutation.mutate()}
            >
              {promoteMutation.isPending
                ? t('cost_match.promoting', { defaultValue: 'Promoting…' })
                : t('cost_match.promote', { defaultValue: 'Promote to corpus' })}
            </Button>
          )}
          {promoted && (
            <span
              className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-sm text-content-tertiary"
              title={t('cost_match.promoted_hint', {
                defaultValue: 'This ruling price is now corpus evidence — visible to the matcher after the next index bake',
              })}
            >
              <ShieldCheck size={14} className="text-success" />
              {t('cost_match.promoted_badge', {
                defaultValue: 'In corpus: {{code}}',
                code: promoted.code,
              })}
            </span>
          )}
        </div>
      )}

      {manualOpen && !locked && (
        <div className="mt-3 flex flex-wrap items-center gap-2 rounded-md bg-surface-secondary p-3">
          <input
            type="number"
            min="0"
            step="0.01"
            value={manualRate}
            onChange={(e) => setManualRate(e.target.value)}
            placeholder={t('cost_match.manual_rate_ph', { defaultValue: 'Rate' })}
            className="w-28 rounded-md border border-border bg-surface-primary px-2.5 py-1.5 text-sm"
          />
          <input
            type="text"
            value={manualCurrency}
            onChange={(e) => setManualCurrency(e.target.value.toUpperCase())}
            className="w-16 rounded-md border border-border bg-surface-primary px-2.5 py-1.5 text-sm"
          />
          <Button
            variant="primary"
            size="md"
            disabled={busy || !manualRate || Number(manualRate) <= 0}
            onClick={() => {
              onDecide(result, 'manual', null, '', manualRate, manualCurrency);
              setManualOpen(false);
            }}
          >
            {t('cost_match.manual_apply', { defaultValue: 'Apply manual price' })}
          </Button>
        </div>
      )}

      {overriding && !locked && (
        <OverridePicker
          run={run}
          result={result}
          pending={busy}
          onCancel={() => setOverriding(false)}
          onPick={(item, note, choices) => {
            onDecide(result, 'overridden', item.id, note, undefined, undefined, choices);
            setOverriding(false);
          }}
        />
      )}

      {/* ── The evidence: alternatives, criteria search, AI estimate ── */}
      {hasEvidence && (
        <div className="mt-4 rounded-md border border-border bg-surface-secondary/40">
          <button
            type="button"
            onClick={() => setEvidenceOpen((v) => !v)}
            className="flex w-full items-center gap-2 px-3.5 py-2.5 text-left hover:bg-surface-secondary"
          >
            {evidenceOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
            <span className="text-xs font-bold uppercase tracking-wide text-content-secondary">
              {t('cost_match.evidence_title', { defaultValue: 'Evidence' })}
            </span>
            {alternatives.length > 0 && (
              <span className="text-sm font-medium normal-case text-content-tertiary">
                {t('cost_match.evidence_alt_count', {
                  defaultValue: '{{count}} alternative rows',
                  count: alternatives.length,
                })}
              </span>
            )}
          </button>
          {evidenceOpen && (
            <div className="border-t border-border px-3.5 pb-3.5">
              {alternatives.length > 0 && (
                <ul className="mt-2.5 space-y-2">
                  {alternatives.map((alt, index) => (
                    <AlternativeRow key={alt.cost_item_id ?? index} alt={alt} />
                  ))}
                </ul>
              )}
              {/* Re-search the whole corpus: confirmed pairs plus clicked
                  line words, so a suggestion-less line can still be
                  searched by hand. */}
              {!locked && (
                <CriteriaSearchPanel
                  result={result}
                  links={semanticLinks}
                  choices={semanticChoices}
                  pending={busy}
                  onDecide={onDecide}
                />
              )}
              {/* The AI estimate, when a verify job produced one. */}
              {state === 'pending' && !locked && (
                <WebEstimateCard
                  result={result}
                  busy={busy}
                  onApply={(rate, currency) =>
                    onDecide(
                      result,
                      'manual',
                      null,
                      t('cost_match.web_estimate_note', {
                        defaultValue: 'adopted AI estimate ({{low}}–{{high}} {{currency}})',
                        low: result.web_estimate?.price_min,
                        high: result.web_estimate?.price_max,
                        currency,
                      }),
                      rate,
                      currency,
                    )
                  }
                />
              )}
            </div>
          )}
        </div>
      )}
    </li>
  );
}

/* ── The panel ─────────────────────────────────────────────────────────── */

export function CostMatchPanel() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const addToast = useToastStore((s) => s.addToast);
  const activeProjectId = useProjectContextStore((s) => s.activeProjectId);
  const setActiveProject = useProjectContextStore((s) => s.setActiveProject);
  const tierLabels = tierLabelMap(t);
  const decisionLabels = decisionLabelMap(t);

  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [selectedBillId, setSelectedBillId] = useState<string | null>(null);
  const [searchParams, setSearchParams] = useSearchParams();
  const urlProject = searchParams.get('project');
  const urlBoq = searchParams.get('boq');
  const urlRun = searchParams.get('run');

  /* Deep-link contract: surfaces that know which bill a run priced (the
   * corpus-match banner on the BOQ editor) navigate here carrying
   * ?project=&boq=&run=. Without this the page landed on whichever run
   * happened to be first in the project - the "not wired" defect. The URL
   * is the state of record, so a refresh or a shared link lands identically. */
  useEffect(() => {
    /* setActiveProject persists (id, name) - a deep link carries only the
     * id, so the name is resolved once rather than stored empty. A failed
     * fetch leaves the context alone: an unnamed project is worse than the
     * one the user already had. */
    if (urlProject && urlProject !== activeProjectId) {
      apiGet<{ id: string; name: string }>(`/v1/projects/${urlProject}`)
        .then((p) => setActiveProject(urlProject, p.name))
        .catch(() => undefined);
    }
    if (urlBoq) setSelectedBillId(urlBoq);
    if (urlRun) setSelectedRunId(urlRun);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [urlProject, urlBoq, urlRun]);

  /* Every selection change writes itself back into the URL: picking a bill
   * sets ?boq= and clears ?run= (the bill hub owns the queue), picking a
   * run chip does the inverse. Replace, not push - selecting a different
   * run is not a place the Back button should stop. */
  const syncSelection = (next: { boq?: string | null; run?: string | null }) => {
    setSearchParams(
      (prev) => {
        const p = new URLSearchParams(prev);
        if (activeProjectId) p.set('project', activeProjectId);
        if (next.boq === null) p.delete('boq');
        else if (next.boq) p.set('boq', next.boq);
        if (next.run === null) p.delete('run');
        else if (next.run) p.set('run', next.run);
        return p;
      },
      { replace: true },
    );
  };
  const [composing, setComposing] = useState(false);
  const [tab, setTab] = useState<'queue' | 'all'>('queue');
  const [tierFilter, setTierFilter] = useState<TierFilter | ''>('');
  const [stateFilter, setStateFilter] = useState<DecisionStateFilter | ''>('');
  const [decidingId, setDecidingId] = useState<string | null>(null);
  /* Rate propagation ask - opened when a ruling just priced a line that has
   * unpriced byte-identical siblings in the same bill. */
  const [propagatePrompt, setPropagatePrompt] = useState<{
    data: PropagationCandidatesResponse;
    rate: number;
    currency: string;
  } | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  /* A run picked for deletion from its chip - deletion must not require
   * selecting the run first. */
  const [pendingDeleteId, setPendingDeleteId] = useState<string | null>(null);
  const [report, setReport] = useState<CostMatchValidationReport | null>(null);
  const [batchProgress, setBatchProgress] = useState<{ done: number; total: number } | null>(null);
  const [verifyProgress, setVerifyProgress] = useState<{ done: number; total: number } | null>(null);
  const [verifyScope, setVerifyScope] = useState<'queue' | 'all'>('queue');

  /* Review queues go stale on rulings written from other surfaces (the grid,
   * the confirm job) and the global defaults never refocus-refetch - these
   * four queries opt back in so a badge can never claim a settled queue. */
  const runsQuery = useQuery({
    queryKey: ['cost-match', 'runs', activeProjectId],
    queryFn: () => listRuns({ projectId: activeProjectId as string, limit: 50 }),
    enabled: !!activeProjectId,
    staleTime: 15_000,
    refetchOnWindowFocus: true,
  });

  const runs = runsQuery.data ?? [];
  const selectedRun = runs.find((run) => run.id === selectedRunId) ?? runs[0] ?? null;
  const runId = selectedRun?.id ?? null;
  const locked = selectedRun?.status === 'closed';

  /* The bill-level hub: one card per bill, every unpriced line inside it -
   * the same work the per-run chips below expose split by base. */
  const billsQuery = useQuery({
    queryKey: ['cost-match', 'bills', activeProjectId],
    queryFn: () => listBills(activeProjectId as string),
    enabled: !!activeProjectId,
    staleTime: 15_000,
    refetchOnWindowFocus: true,
  });
  const bills = billsQuery.data ?? [];

  /* The page must work without a project chosen elsewhere: when the global
   * context is empty the picker below fetches the visible projects and
   * activates the one the user picks - the bills/queue queries then light
   * up against real BOQ state. */
  const projectsQuery = useQuery({
    queryKey: ['cost-match', 'projects'],
    queryFn: () => apiGet<Array<{ id: string; name: string }>>('/v1/projects?limit=500'),
    enabled: !activeProjectId,
    staleTime: 30_000,
  });
  const billQueueQuery = useQuery({
    queryKey: ['cost-match', 'bill-queue', selectedBillId, i18n.language],
    queryFn: () => getBillQueue(selectedBillId as string, { locale: i18n.language, limit: 500 }),
    enabled: !!selectedBillId,
    staleTime: 15_000,
    refetchOnWindowFocus: true,
  });
  const billQueue = billQueueQuery.data ?? null;
  const runsById = useMemo(() => new Map(runs.map((run) => [run.id, run])), [runs]);
  /* A bill row's result belongs to one of the bill's runs; when that run is
   * outside the first page of the runs list, the picker still needs a base
   * label for its free-text search, so the coverage entry supplies it. */
  const runForResult = (item: BillQueueItem): MatchRun => {
    const result = item.result;
    if (result && runsById.has(result.run_id)) return runsById.get(result.run_id) as MatchRun;
    const cover = item.coverage.find((c) => c.run_id === result?.run_id) ?? item.coverage[0];
    return {
      id: result?.run_id ?? '',
      project_id: result?.project_id ?? (activeProjectId as string),
      name: billQueue?.name ?? '',
      source_label: billQueue?.name ?? '',
      source_locale: i18n.language.split('-')[0] ?? 'bg',
      cost_source: cover?.base ?? '',
      region: null,
      catalog_id: null,
      status: 'matched',
      item_count: 0,
      candidate_limit: 0,
      created_by: null,
      tenant_id: null,
      notes: null,
      counts: {
        total: 0, exact: 0, high_confidence: 0, needs_review: 0, unmatched: 0,
        pending: 0, confirmed: 0, overridden: 0, rejected: 0, manual: 0, queue_length: 0,
      },
      created_at: '',
      updated_at: '',
    };
  };

  const resultsQuery = useQuery({
    queryKey: ['cost-match', 'results', runId, tab, tierFilter, stateFilter, i18n.language],
    queryFn: () =>
      tab === 'queue'
        ? listReviewQueue(runId as string, { locale: i18n.language, limit: PAGE_SIZE })
        : listRunResults(runId as string, {
            tier: tierFilter || undefined,
            decisionState: stateFilter || undefined,
            locale: i18n.language,
            limit: PAGE_SIZE,
          }),
    enabled: !!runId && !selectedBillId,
    staleTime: 15_000,
    refetchOnWindowFocus: true,
  });

  const results = useMemo(() => resultsQuery.data?.items ?? [], [resultsQuery.data]);
  const shownTally = useMemo(() => tallyResults(results), [results]);

  const decideMutation = useMutation({
    mutationFn: (args: {
      result: MatchResult;
      kind: DecisionKind;
      costItemId: string | null;
      note: string;
      rate?: string;
      currency?: string;
      semanticChoices?: SemanticChoice[];
    }) => {
      // An operator-precedent offer has no corpus item to confirm - the
      // ruling that ratifies it is `manual` at the offered rate, recorded
      // with the precedent's own currency so the backend's BGN/EUR bridge
      // still applies.
      const precedent =
        args.kind === 'confirmed' && isOperatorPrecedent(args.result);
      return decideResult(args.result.id, {
        decision: precedent ? 'manual' : args.kind,
        cost_item_id: args.kind === 'overridden' ? args.costItemId : null,
        note: args.note.trim() || null,
        rate: precedent
          ? args.result.suggested_rate
          : args.kind === 'manual'
            ? args.rate
            : undefined,
        currency: precedent
          ? args.result.suggested_currency
          : args.kind === 'manual'
            ? args.currency
            : undefined,
        ...(args.semanticChoices?.length ? { semantic_choices: args.semanticChoices } : {}),
      });
    },
    onSuccess: (_decision, args) => {
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'results'] });
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'runs', activeProjectId] });
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'bills', activeProjectId] });
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'bill-queue'] });
      // A ruling that committed a price asks whether identical unpriced
      // lines in the same bill take the same figure. `rejected` commits
      // nothing and is skipped; the stored unit_rate the endpoint echoes
      // is the offered figure (covers confirm/override/manual alike).
      const posId = args.result.position_id;
      if (posId && args.kind !== 'rejected') {
        void boqApi
          .propagationCandidates(posId)
          .then((resp) => {
            const rate = Number(resp.unit_rate);
            if (resp.candidates.length > 0 && Number.isFinite(rate) && rate > 0) {
              setPropagatePrompt({
                data: resp,
                rate,
                currency: args.result.suggested_currency ?? '',
              });
            }
          })
          .catch(() => {
            // Advisory prompt only - a failed lookup must not undo the ruling.
          });
      }
    },
    onError: (err) =>
      addToast({
        type: 'error',
        title: t('cost_match.decision_failed', { defaultValue: 'The ruling was not recorded' }),
        message: getErrorMessage(err),
      }),
    // This mutation reports its own contextual toast above - the global
    // MutationCache fallback would print the same failure a second time as
    // a bare "Operation failed".
    meta: { suppressGlobalErrorToast: true },
    onSettled: () => setDecidingId(null),
  });

  const validateMutation = useMutation({
    mutationFn: () => validateRun(runId as string, i18n.language),
    onSuccess: (data) => setReport(data),
    onError: (err) =>
      addToast({
        type: 'error',
        title: t('cost_match.validate_failed', { defaultValue: 'The run could not be checked' }),
        message: getErrorMessage(err),
      }),
  });

  // The verify poll stops when the panel unmounts (hunt 2026-11-23: it polled every 3 s for up
  // to 90 min after the user left). The job itself keeps running on the server.
  const verifyAbortRef = useRef<AbortController | null>(null);
  useEffect(() => () => verifyAbortRef.current?.abort(), []);
  const verifyMutation = useMutation({
    mutationFn: async () => {
      verifyAbortRef.current?.abort();
      const ctrl = new AbortController();
      verifyAbortRef.current = ctrl;
      const job = await startWebVerifyJob(runId as string, verifyScope);
      return pollWebVerifyJob(runId as string, job.job_id, {
        signal: ctrl.signal,
        onProgress: (state) => {
          if (state.lines_total) {
            setVerifyProgress({ done: state.lines_done ?? 0, total: state.lines_total });
          }
        },
      });
    },
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'results'] });
      addToast({
        type: 'success',
        title: t('cost_match.verify_done', { defaultValue: 'AI verify finished' }),
        message: t('cost_match.verify_done_detail', {
          defaultValue: '{{written}} new estimates, {{reused}} reused, {{failed}} failed.',
          written: result?.estimates_written ?? 0,
          reused: result?.estimates_reused ?? 0,
          failed: result?.failed ?? 0,
        }),
      });
    },
    onError: (err) => {
      if (err instanceof DOMException && err.name === 'AbortError') return;
      addToast({
        type: 'error',
        title: t('cost_match.verify_failed', { defaultValue: 'AI verify did not finish' }),
        message: getErrorMessage(err),
      });
    },
    onSettled: () => setVerifyProgress(null),
  });

  const lockMutation = useMutation({
    mutationFn: (status: 'matched' | 'closed') => updateRun(runId as string, { status }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['cost-match', 'runs', activeProjectId] }),
    onError: (err) =>
      addToast({
        type: 'error',
        title: t('cost_match.lock_failed', { defaultValue: 'The run was not changed' }),
        message: getErrorMessage(err),
      }),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteRun(id),
    onSuccess: (_data, deletedId) => {
      /* Chip deletes work on any run, selected or not - only the selected
       * one's disappearance clears the queue it was showing. */
      if (deletedId === runId) {
        setSelectedRunId(null);
        syncSelection({ run: null });
      }
      setConfirmDelete(false);
      setPendingDeleteId(null);
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'runs', activeProjectId] });
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'bills', activeProjectId] });
    },
    onError: (err) => {
      setConfirmDelete(false);
      setPendingDeleteId(null);
      addToast({
        type: 'error',
        title: t('cost_match.delete_failed', { defaultValue: 'The run was not deleted' }),
        message: getErrorMessage(err),
      });
    },
  });

  const handleDecide = (
    result: MatchResult,
    kind: DecisionKind,
    costItemId: string | null,
    note: string,
    rate?: string,
    currency?: string,
    semanticChoices?: SemanticChoice[],
  ) => {
    setDecidingId(result.id);
    decideMutation.mutate({ result, kind, costItemId, note, rate, currency, semanticChoices });
  };

  const confirmableResults = useMemo(
    () => results.filter((r) => canConfirm(r) && decisionStateOf(r) === 'pending'),
    [results],
  );

  const batchConfirm = useMutation({
    mutationFn: async () => {
      // Confirm-all belongs to the bill, not to the page the reviewer is
      // looking at. When the run-view URL carries its ?boq= the server-side
      // lane rules every still-pending suggestion across the bill's runs -
      // pages this panel never loaded included - and it runs as a polled
      // job, so a large bill cannot die inside a request timeout. A line
      // whose declared rate disagrees with the suggestion is ratified at
      // its own rate as `manual`, never overwritten.
      if (urlBoq) {
        setBatchProgress({ done: 0, total: 0 });
        return confirmBoqPositionsAsync(urlBoq);
      }
      // No bill id in the URL: fall back to ruling the loaded page's
      // confirmables one by one, where one rejected ruling never aborts
      // the rest of the batch.
      const targets = confirmableResults;
      setBatchProgress({ done: 0, total: targets.length });
      let applied = 0;
      let failed = 0;
      for (let i = 0; i < targets.length; i++) {
        const target = targets[i];
        if (target) {
          try {
            await decideResult(
              target.id,
              isOperatorPrecedent(target)
                ? {
                    decision: 'manual',
                    rate: target.suggested_rate,
                    currency: target.suggested_currency,
                  }
                : { decision: 'confirmed' },
            );
            applied += 1;
          } catch {
            failed += 1;
          }
          setBatchProgress({ done: i + 1, total: targets.length });
        }
      }
      return { confirmed: applied, skipped: 0, learned: 0, boq_id: '', failed };
    },
    onSuccess: (counts) => {
      const confirmed = counts.confirmed;
      const skipped = counts.skipped + ('failed' in counts ? (counts as { failed?: number }).failed ?? 0 : 0);
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'results'] });
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'runs', activeProjectId] });
      queryClient.invalidateQueries({ queryKey: ['cost-match', 'bill-queue'] });
      addToast({
        type: skipped > 0 ? 'warning' : 'success',
        title: t('cost_match.batch_confirmed', { defaultValue: 'Batch confirmed' }),
        message:
          skipped > 0
            ? t('cost_match.batch_confirmed_partial', {
                defaultValue: '{{applied}} confirmed, {{failed}} skipped or rejected.',
                applied: confirmed,
                failed: skipped,
              })
            : t('cost_match.batch_confirmed_detail', {
                defaultValue: '{{count}} lines confirmed in one pass.',
                count: confirmed,
              }),
      });
    },
    onError: (err) =>
      addToast({
        type: 'error',
        title: t('cost_match.batch_failed', { defaultValue: 'Some confirmations did not go through' }),
        message: getErrorMessage(err),
      }),
    onSettled: () => setBatchProgress(null),
  });

  /* Every hook is above this line; the guards start here. */

  if (!activeProjectId) {
    const projects = projectsQuery.data ?? [];
    return (
      <div className="space-y-4">
        <EmptyState
          icon={<Layers size={28} />}
          title={t('cost_match.no_project', { defaultValue: 'Pick a project first' })}
          description={t('cost_match.no_project_hint', {
            defaultValue:
              'A run is matched against one project’s cost base and belongs to that project. Pick one below and the page wires itself to its bills.',
          })}
        />
        {projectsQuery.isLoading && (
          <p className="text-sm text-content-tertiary">
            {t('common.loading', { defaultValue: 'Loading...' })}
          </p>
        )}
        {projectsQuery.isError && (
          <p className="text-sm text-red-600">
            {getErrorMessage(projectsQuery.error)}
          </p>
        )}
        {projects.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            {projects.map((project) => (
              <button
                key={project.id}
                type="button"
                onClick={() => setActiveProject(project.id, project.name)}
                className="rounded-md border border-border bg-surface-primary px-3 py-2 text-left text-xs text-content-secondary hover:border-oe-blue hover:bg-oe-blue-subtle hover:text-oe-blue-text"
              >
                <span className="block font-medium">{project.name}</span>
              </button>
            ))}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-xl font-semibold text-content-primary">
          {t('cost_match.runs_title', { defaultValue: 'Matched bills' })}
        </h2>
        {!composing && (
          <Button
            variant="primary"
            size="sm"
            icon={<ClipboardPaste size={14} />}
            onClick={() => setComposing(true)}
          >
            {t('cost_match.new_run', { defaultValue: 'Match a bill' })}
          </Button>
        )}
      </div>

      {composing && (
        <BillComposer
          projectId={activeProjectId}
          onClose={() => setComposing(false)}
          onCreated={(run) => {
            setComposing(false);
            setSelectedRunId(run.id);
            syncSelection({ run: run.id, boq: null });
            setTab('queue');
          }}
        />
      )}

      {runsQuery.isLoading && (
        <p className="text-sm text-content-tertiary">
          {t('common.loading', { defaultValue: 'Loading...' })}
        </p>
      )}

      {!runsQuery.isLoading && runs.length === 0 && !composing && (
        <EmptyState
          icon={<Layers size={28} />}
          title={t('cost_match.empty_title', { defaultValue: 'No bill has been matched yet' })}
          description={t('cost_match.empty_description', {
            defaultValue:
              'Paste a subcontractor’s bill and it is scored line by line against your cost base. Nothing is applied: every line waits for a person.',
          })}
          action={{
            label: t('cost_match.new_run', { defaultValue: 'Match a bill' }),
            onClick: () => setComposing(true),
          }}
        />
      )}

      {bills.length > 0 && (
        <div>
          <p className="mb-1.5 text-sm font-semibold uppercase tracking-wide text-content-secondary">
            {t('cost_match.bills_title', { defaultValue: 'Bills pending review' })}
          </p>
          <div className="flex flex-wrap gap-1.5">
            {bills.map((bill) => (
              <button
                key={bill.boq_id}
                type="button"
                onClick={() => {
                  setSelectedBillId(bill.boq_id);
                  setSelectedRunId(null);
                  syncSelection({ boq: bill.boq_id, run: null });
                  setReport(null);
                }}
                className={
                  'rounded-md border px-3 py-2 text-left text-sm ' +
                  (bill.boq_id === selectedBillId
                    ? 'border-oe-blue bg-oe-blue-subtle text-oe-blue-text'
                    : 'border-border bg-surface-primary text-content-secondary hover:bg-surface-secondary')
                }
              >
                <span className="block font-medium">{bill.name}</span>
                <span className="block text-xs text-content-tertiary">
                  {t('cost_match.bill_summary', {
                    defaultValue: '{{unpriced}} of {{total}} lines still unpriced',
                    unpriced: bill.unpriced,
                    total: bill.positions_total,
                  })}
                  {bill.pending_results > 0 && (
                    <span className="text-amber-600">
                      {' · '}
                      {t('cost_match.bill_pending', {
                        defaultValue: '{{count}} awaiting a ruling',
                        count: bill.pending_results,
                      })}
                    </span>
                  )}
                </span>
              </button>
            ))}
          </div>
        </div>
      )}

      {runs.length > 0 && (
        <div>
          <p className="mb-1.5 text-xs font-bold uppercase tracking-wide text-content-primary">
            {t('cost_match.runs_subtitle', { defaultValue: 'Per-base runs' })}
          </p>
          <div className="flex flex-wrap gap-2">
            {runs.map((run) => (
              <div key={run.id} className="group relative">
                <button
                  type="button"
                  onClick={() => {
                    setSelectedRunId(run.id);
                    setSelectedBillId(null);
                    syncSelection({ run: run.id, boq: null });
                    setReport(null);
                  }}
                  className={
                    'rounded-lg border-2 px-3 py-2 text-left text-sm transition-all duration-150 hover:scale-[1.02] ' +
                    (run.id === runId && !selectedBillId
                      ? 'border-oe-blue bg-oe-blue-subtle text-oe-blue-text font-bold shadow-sm'
                      : 'border-border bg-surface-primary text-content-primary hover:border-oe-blue/60 hover:bg-surface-secondary font-semibold')
                  }
                >
                  <span className="block pr-5 font-bold">{run.name}</span>
                  <span className="block text-xs font-medium text-content-secondary mt-0.5">
                    {t('cost_match.run_summary', {
                      defaultValue: '{{queue}} of {{total}} still need a person',
                      queue: run.counts.queue_length,
                      total: run.counts.total,
                    })}
                  </span>
                </button>
                <button
                  type="button"
                  aria-label={t('cost_match.delete_title', { defaultValue: 'Delete this run?' })}
                  title={t('cost_match.delete_title', { defaultValue: 'Delete this run?' })}
                  onClick={(e) => {
                    e.stopPropagation();
                    setPendingDeleteId(run.id);
                  }}
                  className="absolute right-1.5 top-1.5 rounded p-0.5 text-content-tertiary opacity-0 transition-opacity hover:bg-surface-tertiary hover:text-semantic-error group-hover:opacity-100"
                >
                  <Trash2 size={13} />
                </button>
              </div>
            ))}
          </div>
        </div>
      )}

      {selectedBillId && billQueue && (
        <div className="space-y-4 rounded-lg border border-border bg-surface-primary p-5">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <h3 className="text-lg font-semibold text-content-primary">{billQueue.name}</h3>
              <p className="mt-0.5 text-sm text-content-tertiary">
                {t('cost_match.bill_queue_subtitle', {
                  defaultValue:
                    'Every unpriced line, whatever base was tried - the strongest open offer is shown.',
                })}
              </p>
            </div>
            <Badge variant="neutral" size="md">
              {t('cost_match.bill_queue_count', {
                defaultValue: '{{total}} waiting',
                total: billQueue.total,
              })}
            </Badge>
          </div>
          <DuplicateGroupsPanel
            boqId={selectedBillId}
            onApplied={() =>
              Promise.all([
                billQueueQuery.refetch(),
                billsQuery.refetch(),
                queryClient.invalidateQueries({
                  queryKey: ['cost-match', 'duplicate-groups', selectedBillId],
                }),
              ]).then(() => undefined)
            }
          />
          {billQueueQuery.isLoading && (
            <p className="text-sm text-content-tertiary">
              {t('common.loading', { defaultValue: 'Loading...' })}
            </p>
          )}
          {!billQueueQuery.isLoading && billQueue.items.length === 0 && (
            <p className="rounded-md bg-surface-secondary px-3 py-4 text-center text-xs text-content-tertiary">
              {t('cost_match.bill_queue_clear', {
                defaultValue: 'Every line of this bill carries a rate.',
              })}
            </p>
          )}
          <ul className="space-y-4">
            {billQueue.items.map(
              (item) =>
                item.result && (
                  <li key={item.position_id} className="space-y-2">
                    {item.sibling && (
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-oe-blue/30 bg-oe-blue-subtle/20 px-3 py-2">
                        <span className="text-sm text-content-secondary">
                          {t('cost_match.sibling_priced', {
                            defaultValue: '{{kind}} twin {{ref}} was priced {{rate}}',
                            /* `kind` is a cluster enum - translated, never raw. */
                            kind:
                              item.sibling.kind === 'identical'
                                ? t('cost_match.duplicates_identical', { defaultValue: 'identical' })
                                : item.sibling.kind === 'similar'
                                  ? t('cost_match.duplicates_similar', { defaultValue: 'similar' })
                                  : t('cost_match.duplicates_variant', { defaultValue: 'variant' }),
                            ref: item.sibling.source_ref,
                            rate: item.sibling.unit_rate,
                          })}
                        </span>
                        <button
                          type="button"
                          disabled={decidingId === item.result!.id}
                          onClick={() =>
                            handleDecide(
                              item.result!,
                              'manual',
                              null,
                              t('cost_match.sibling_note', {
                                defaultValue: 'adopted twin price from line {{ref}}',
                                ref: item.sibling!.source_ref,
                              }),
                              item.sibling!.unit_rate,
                              'EUR',
                            )
                          }
                          className="text-sm text-oe-blue hover:underline disabled:opacity-50"
                        >
                          {t('cost_match.sibling_use', { defaultValue: 'Use this price' })}
                        </button>
                      </div>
                    )}
                    <ResultRow
                      run={runForResult(item)}
                      result={item.result}
                      onDecide={handleDecide}
                      pendingId={decidingId}
                      locked={runForResult(item).status === 'closed'}
                    />
                  </li>
                ),
            )}
          </ul>
        </div>
      )}

      {selectedRun && !selectedBillId && (
        <div className="space-y-3.5 rounded-lg border-2 border-border bg-surface-primary p-4">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <h3 className="text-base font-bold text-content-primary">{selectedRun.name}</h3>
              <p className="mt-0.5 text-sm font-medium text-content-secondary">
                {t('cost_match.run_base', {
                  defaultValue: 'Matched against {{source}}{{region}} in {{locale}}',
                  source: selectedRun.cost_source,
                  region: selectedRun.region ? `, ${selectedRun.region}` : '',
                  locale: selectedRun.source_locale,
                })}
              </p>
              {selectedRun.source_label && (
                <p className="text-sm font-semibold text-content-primary">{selectedRun.source_label}</p>
              )}
            </div>
            <div className="flex flex-wrap gap-1.5">
              <select
                className="rounded-md border border-border bg-surface-primary px-1.5 py-1 text-xs text-content-secondary"
                value={verifyScope}
                onChange={(e) => setVerifyScope(e.target.value as 'queue' | 'all')}
                title={t('cost_match.verify_scope_hint', {
                  defaultValue: 'Queue: unpriced lines only. All: re-check priced lines too.',
                })}
              >
                <option value="queue">
                  {t('cost_match.verify_scope_queue', { defaultValue: 'queue' })}
                </option>
                <option value="all">
                  {t('cost_match.verify_scope_all', { defaultValue: 'all lines' })}
                </option>
              </select>
              <Button
                variant="secondary"
                size="sm"
                icon={<Sparkles size={13} />}
                loading={verifyMutation.isPending}
                onClick={() => verifyMutation.mutate()}
              >
                {t('cost_match.action_verify_ai', { defaultValue: 'Verify with AI' })}
              </Button>
              <Button
                variant="secondary"
                size="sm"
                icon={<ShieldCheck size={13} />}
                loading={validateMutation.isPending}
                onClick={() => validateMutation.mutate()}
              >
                {t('cost_match.action_validate', { defaultValue: 'Check this run' })}
              </Button>
              <Button
                variant="secondary"
                size="sm"
                icon={locked ? <Unlock size={13} /> : <Lock size={13} />}
                loading={lockMutation.isPending}
                onClick={() => lockMutation.mutate(locked ? 'matched' : 'closed')}
              >
                {locked
                  ? t('cost_match.action_reopen', { defaultValue: 'Re-open for review' })
                  : t('cost_match.action_close', { defaultValue: 'Close review' })}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                icon={<Trash2 size={13} />}
                onClick={() => setConfirmDelete(true)}
              >
                {t('common.delete', { defaultValue: 'Delete' })}
              </Button>
            </div>
          </div>

          {locked && (
            <p className="flex items-center gap-1.5 rounded-md bg-surface-secondary px-2 py-1.5 text-xs text-content-secondary">
              <Lock size={12} />
              {t('cost_match.closed_note', {
                defaultValue:
                  'This run is closed and takes no further rulings. Re-open it to change one.',
              })}
            </p>
          )}

          {verifyProgress && (
            <div className="rounded-md bg-surface-secondary px-3 py-2">
              <div className="flex items-center justify-between text-xs text-content-secondary">
                <span className="flex items-center gap-1.5">
                  <Sparkles size={12} />
                  {t('cost_match.verify_progress', {
                    defaultValue: 'AI verify: {{done}} / {{total}} lines',
                    done: verifyProgress.done,
                    total: verifyProgress.total,
                  })}
                </span>
                <span className="tabular-nums">
                  {verifyProgress.total > 0
                    ? Math.round((verifyProgress.done / verifyProgress.total) * 100)
                    : 0}
                  %
                </span>
              </div>
              <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-surface-primary">
                <div
                  className="h-full rounded-full bg-oe-blue transition-all"
                  style={{
                    width: `${
                      verifyProgress.total > 0
                        ? Math.round((verifyProgress.done / verifyProgress.total) * 100)
                        : 0
                    }%`,
                  }}
                />
              </div>
            </div>
          )}

          <CountsStrip run={selectedRun} />

          {(confirmableResults.length > 0 || selectedRun.counts.pending > 0) && !locked && (
            <div className="flex items-center gap-2">
              <Button
                variant="secondary"
                size="sm"
                icon={<ListChecks size={13} />}
                loading={batchConfirm.isPending}
                onClick={() => batchConfirm.mutate()}
              >
                {batchProgress
                  ? batchProgress.total > 0
                    ? t('cost_match.batch_progress', {
                        defaultValue: 'Confirming {{done}} / {{total}}...',
                        done: batchProgress.done,
                        total: batchProgress.total,
                      })
                    : t('cost_match.batch_progress_running', {
                        defaultValue: 'Confirming all pending suggestions on the bill...',
                      })
                  : t('cost_match.batch_confirm', {
                      defaultValue: 'Confirm all pending suggestions on this bill',
                    })}
              </Button>
            </div>
          )}

          {report && (
            <div className="rounded-md border border-border bg-surface-secondary p-3">
              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5 text-xs font-medium text-content-primary">
                  <ShieldCheck size={13} />
                  {t('cost_match.report_title', { defaultValue: 'What the check found' })}
                </span>
                <Button variant="ghost" size="sm" onClick={() => setReport(null)}>
                  {t('common.close', { defaultValue: 'Close' })}
                </Button>
              </div>
              <div className="mt-1.5 flex flex-wrap gap-1.5">
                <Badge variant="error" size="sm">
                  {t('cost_match.report_errors', {
                    defaultValue: '{{count}} errors',
                    count: report.error_count,
                  })}
                </Badge>
                <Badge variant="warning" size="sm">
                  {t('cost_match.report_warnings', {
                    defaultValue: '{{count}} warnings',
                    count: report.warning_count,
                  })}
                </Badge>
                <Badge variant="success" size="sm">
                  {t('cost_match.report_passed', {
                    defaultValue: '{{count}} passed',
                    count: report.passed_count,
                  })}
                </Badge>
              </div>
              {report.findings.length > 0 && (
                <ul className="mt-2 space-y-1">
                  {report.findings.slice(0, 20).map((finding, index) => (
                    <li key={`${finding.rule_id}-${index}`} className="text-xs">
                      <span className="font-mono text-content-tertiary">{finding.rule_id}</span>{' '}
                      <span className="text-content-primary">{finding.message}</span>
                      {finding.suggestion && (
                        <span className="block text-content-tertiary">{finding.suggestion}</span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {/* Tabs. The queue is the work; all lines is the record. */}
          <div className="flex gap-1 border-b border-border">
            <button
              type="button"
              onClick={() => setTab('queue')}
              className={
                'flex items-center gap-1.5 px-3 py-1.5 text-xs ' +
                (tab === 'queue'
                  ? 'border-b-2 border-oe-blue text-oe-blue-text'
                  : 'text-content-secondary hover:text-content-primary')
              }
            >
              <ListChecks size={13} />
              {t('cost_match.tab_queue', { defaultValue: 'Waiting for a person' })}
              <span className="tabular-nums">({selectedRun.counts.queue_length})</span>
            </button>
            <button
              type="button"
              onClick={() => setTab('all')}
              className={
                'flex items-center gap-1.5 px-3 py-1.5 text-xs ' +
                (tab === 'all'
                  ? 'border-b-2 border-oe-blue text-oe-blue-text'
                  : 'text-content-secondary hover:text-content-primary')
              }
            >
              <FileSearch size={13} />
              {t('cost_match.tab_all', { defaultValue: 'Every line' })}
              <span className="tabular-nums">({selectedRun.counts.total})</span>
            </button>
          </div>

          {tab === 'all' && (
            <div className="flex flex-wrap gap-2">
              <select
                className="rounded-md border border-border bg-surface-primary px-2 py-1 text-xs"
                value={tierFilter}
                onChange={(e) => setTierFilter(e.target.value as TierFilter | '')}
              >
                <option value="">
                  {t('cost_match.filter_tier_any', { defaultValue: 'Any tier' })}
                </option>
                {TIER_ORDER.map((tier) => (
                  <option key={tier} value={tier}>
                    {tierLabels[tier]}
                  </option>
                ))}
              </select>
              <select
                className="rounded-md border border-border bg-surface-primary px-2 py-1 text-xs"
                value={stateFilter}
                onChange={(e) => setStateFilter(e.target.value as DecisionStateFilter | '')}
              >
                <option value="">
                  {t('cost_match.filter_state_any', { defaultValue: 'Any ruling' })}
                </option>
                {DECISION_STATE_ORDER.map((state) => (
                  <option key={state} value={state}>
                    {decisionLabels[state]}
                  </option>
                ))}
              </select>
            </div>
          )}

          {results.length > 0 && (
            <div className="flex justify-end">
              <Button
                variant="ghost"
                size="sm"
                icon={<ClipboardCopy size={13} />}
                onClick={() => {
                  const header = ['Line', 'Description', 'Qty', 'Unit', 'Ref', 'Tier', 'Status', 'Matched code', 'Matched rate', 'Currency'].join('\t');
                  const rows = results.map((r) => {
                    const adopted2 = adoptedItem(r);
                    return [
                      r.line_no,
                      r.source_description || '',
                      r.source_quantity || '',
                      r.source_unit || '',
                      r.source_ref || '',
                      resultTier(r),
                      decisionStateOf(r),
                      adopted2?.code || r.suggested_code || '',
                      adopted2?.rate || offerRowRate(r).rate || '',
                      adopted2?.currency || offerRowRate(r).currency || '',
                    ].join('\t');
                  });
                  navigator.clipboard.writeText([header, ...rows].join('\n'));
                  addToast({
                    type: 'success',
                    title: t('cost_match.copied', { defaultValue: 'Copied to clipboard' }),
                    message: t('cost_match.copied_detail', {
                      defaultValue: '{{count}} lines ready to paste into a spreadsheet.',
                      count: results.length,
                    }),
                  });
                }}
              >
                {t('cost_match.copy_results', { defaultValue: 'Copy to clipboard' })}
              </Button>
            </div>
          )}

          {resultsQuery.isLoading && (
            <p className="text-sm text-content-tertiary">
              {t('common.loading', { defaultValue: 'Loading...' })}
            </p>
          )}

          {!resultsQuery.isLoading && results.length === 0 && (
            <p className="rounded-md bg-surface-secondary px-3 py-4 text-center text-xs text-content-tertiary">
              {tab === 'queue'
                ? t('cost_match.queue_clear', {
                    defaultValue:
                      'Nothing here is waiting on a person. Confident and exact lines are under "Every line" and still need confirming.',
                  })
                : t('cost_match.no_lines_match', {
                    defaultValue: 'No line in this run matches that filter.',
                  })}
            </p>
          )}

          {results.length > 0 && (
            <>
              <ul className="space-y-4">
                {results.map((result) => (
                  <ResultRow
                    key={result.id}
                    run={selectedRun}
                    result={result}
                    onDecide={handleDecide}
                    pendingId={decidingId}
                    locked={locked}
                  />
                ))}
              </ul>
              <p className="text-xs text-content-tertiary">
                {t('cost_match.page_note', {
                  defaultValue:
                    'Showing {{shown}} of {{total}}, {{queue}} of them still waiting on a person.',
                  shown: results.length,
                  total: resultsQuery.data?.total ?? results.length,
                  queue: shownTally.queueLength,
                })}
              </p>
            </>
          )}
        </div>
      )}

      <ConfirmDialog
        open={confirmDelete || pendingDeleteId !== null}
        onCancel={() => {
          setConfirmDelete(false);
          setPendingDeleteId(null);
        }}
        onConfirm={() => {
          const target = pendingDeleteId ?? runId;
          if (target) deleteMutation.mutate(target);
        }}
        title={t('cost_match.delete_title', { defaultValue: 'Delete this run?' })}
        message={t('cost_match.delete_message', {
          defaultValue:
            'The matched lines go with it, and so does every ruling anybody made on them. That history is not kept anywhere else.',
        })}
        confirmLabel={t('common.delete', { defaultValue: 'Delete' })}
        variant="danger"
      />

      {propagatePrompt && (
        <PropagateRateModal
          data={propagatePrompt.data}
          rate={propagatePrompt.rate}
          currencyCode={propagatePrompt.currency}
          onClose={() => setPropagatePrompt(null)}
        />
      )}
    </div>
  );
}

