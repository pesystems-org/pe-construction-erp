// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * The bulk "Find price with AI" run ends in one review surface, not ten
 * separate copilot docks.
 *
 * These tests pin the drawer's contract: every position's proposals render
 * together, nothing is applied on open (every action stays ``needs_review``
 * until a person decides), confident suggestions arrive preselected, and an
 * accept routes through the very same ``copilot/review`` endpoint the
 * per-position dock uses - same message id, same index lists, same weight.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { createElement } from 'react';

import { BulkAIReviewDrawer } from '../BulkAIReviewDrawer';
import { boqApi, type CopilotAction, type Position } from '../api';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function position(id: string, ordinal: string, description: string): Position {
  return {
    id,
    boq_id: 'boq-1',
    ordinal,
    description,
    unit: 'm3',
    quantity: 10,
    unit_rate: 0,
    total: 0,
    metadata: {},
  } as unknown as Position;
}

function action(
  action_type: CopilotAction['action_type'],
  payload: Record<string, unknown>,
  confidence: number,
): CopilotAction {
  return { action_type, payload, before: {}, confidence, source: null, status: 'needs_review' };
}

const ENTRIES = [
  {
    position: position('pos-1', '01.001', 'Concrete wall'),
    messageId: 'msg-1',
    actions: [
      action('set_unit_rate', { unit_rate: 161.27, currency: 'BGN' }, 0.95),
      action('set_quantity', { quantity: 42 }, 0.6),
    ],
  },
  {
    position: position('pos-2', '01.002', 'Masonry wall'),
    messageId: 'msg-2',
    actions: [action('set_unit_rate', { unit_rate: 88.5, currency: 'BGN' }, 0.9)],
  },
];

function renderDrawer(onReviewApplied = vi.fn(), onClose = vi.fn()) {
  render(
    createElement(BulkAIReviewDrawer, {
      entries: ENTRIES,
      onReviewApplied,
      onClose,
    }),
  );
  return { onReviewApplied, onClose };
}

describe('bulk AI review drawer', () => {
  it('lists every position proposal, preselects confident ones, applies nothing', () => {
    const review = vi.spyOn(boqApi, 'positionCopilotReview');
    const { onReviewApplied } = renderDrawer();

    // Both positions render with their suggestion cards (2 + 1).
    expect(screen.getByText('Concrete wall')).toBeTruthy();
    expect(screen.getByText('Masonry wall')).toBeTruthy();
    expect(screen.getAllByTestId('copilot-action-card')).toHaveLength(3);

    // Only pos-1's multi-action group renders checkboxes (single-action
    // groups show no box); its confident suggestion starts checked.
    const boxes = screen.getAllByRole('checkbox') as HTMLInputElement[];
    expect(boxes.map((b) => b.checked)).toEqual([true, false]);

    // Nothing applied, nothing mirrored: all three stay needs_review.
    expect(review).not.toHaveBeenCalled();
    expect(onReviewApplied).not.toHaveBeenCalled();
  });

  it('apply selected sends one review call per position with checked indices', async () => {
    const review = vi.spyOn(boqApi, 'positionCopilotReview').mockImplementation(
      async (positionId, messageId) => ({
        position: ENTRIES.find((e) => e.position.id === positionId)!.position,
        message: {
          id: messageId,
          role: 'assistant' as const,
          content: '',
          actions: [],
          created_at: '2026-10-12T00:00:00Z',
        },
      }),
    );
    const { onReviewApplied } = renderDrawer();

    // pos-1's group also shows "Apply selected" - the LAST match is the
    // drawer footer's global apply.
    const applyButtons = screen.getAllByRole('button', { name: /Apply selected/ });
    fireEvent.click(applyButtons[applyButtons.length - 1]!);

    await waitFor(() => expect(review).toHaveBeenCalledTimes(2));
    // pos-1: index 0 checked (0.95), index 1 unchecked (0.6) -> only [0].
    expect(review).toHaveBeenCalledWith('pos-1', 'msg-1', [0], []);
    // pos-2: its single 0.9 suggestion checked -> [0].
    expect(review).toHaveBeenCalledWith('pos-2', 'msg-2', [0], []);
    await waitFor(() => expect(onReviewApplied).toHaveBeenCalledTimes(2));
  });

  it('reject all dismisses open suggestions on every position', async () => {
    const review = vi.spyOn(boqApi, 'positionCopilotReview').mockImplementation(
      async (positionId, messageId) => ({
        position: ENTRIES.find((e) => e.position.id === positionId)!.position,
        message: {
          id: messageId,
          role: 'assistant' as const,
          content: '',
          actions: [],
          created_at: '2026-10-12T00:00:00Z',
        },
      }),
    );
    renderDrawer();

    // The drawer footer also has "Reject all" - the LAST match is the global one.
    const rejectAllButtons = screen.getAllByRole('button', { name: 'Reject all' });
    fireEvent.click(rejectAllButtons[rejectAllButtons.length - 1]!);

    await waitFor(() => expect(review).toHaveBeenCalledTimes(2));
    expect(review).toHaveBeenCalledWith('pos-1', 'msg-1', [], [0, 1]);
    expect(review).toHaveBeenCalledWith('pos-2', 'msg-2', [], [0]);
  });
});
