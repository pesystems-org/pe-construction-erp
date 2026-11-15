// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// A line that declares доставка (a delivered object the УСН recipe never
// prices) may not be norm-applied silently: the apply endpoint refuses 422
// with a machine flag so the UI opens the delivered-object picker — pick a
// card, or record the deliberate skip.
//
// The picker never opened. The candidates-drawer apply path read the refusal
// off `err.response?.data?.detail` — the axios error envelope — while this
// transport throws `ApiError{status, statusText, body}`. `err.response` does
// not exist, so the detail read yielded undefined forever, the 'доставка'
// check never fired, and every refused apply landed on the raw error toast.
// This pins that the same 422 body now reaches the gate through the ApiError
// body, by its `supply_missing` flag, not by axios-shaped luck.

import { describe, it, expect } from 'vitest';
import { ApiError, apiErrorDetail, getErrorMessage } from '@/shared/lib/api';
import { isSupplyMissingError } from '../api';

// The exact body the backend's доставка gate answers with.
const SUPPLY_GATE_BODY = {
  detail: {
    detail: 'line declares доставка; pick a delivered-object card or set supply_skipped',
    supply_missing: true,
  },
};

describe('the norm-apply доставка gate refusal', () => {
  it('reaches the picker through the ApiError body, not the axios shape', () => {
    const err = new ApiError(422, 'Unprocessable Content', SUPPLY_GATE_BODY);
    // The old read — the mechanism that was dead. Kept here as proof of why
    // the picker could never open: this transport has no `response` envelope.
    const axiosShaped = (
      err as unknown as { response?: { data?: { detail?: string } } }
    ).response?.data?.detail;
    expect(axiosShaped).toBeUndefined();
    expect(isSupplyMissingError(err)).toBe(true);
  });

  it('exposes the structured detail off the body for gate flags', () => {
    const err = new ApiError(422, 'Unprocessable Content', SUPPLY_GATE_BODY);
    expect(apiErrorDetail(err)).toEqual(SUPPLY_GATE_BODY.detail);
  });

  it('still fires when a sibling gate answers a plain-string detail', () => {
    const err = new ApiError(422, 'Unprocessable Content', {
      detail: 'редът задължава доставка — изберете карта',
    });
    expect(isSupplyMissingError(err)).toBe(true);
  });

  it('does not fire on unrelated refusals', () => {
    expect(
      isSupplyMissingError(
        new ApiError(422, 'Unprocessable Content', { detail: 'unpriced components need rates' }),
      ),
    ).toBe(false);
    expect(
      isSupplyMissingError(
        new ApiError(422, 'Unprocessable Content', {
          detail: [{ loc: ['body', 'rates'], msg: 'value error', type: 'value_error' }],
        }),
      ),
    ).toBe(false);
    expect(isSupplyMissingError(new Error('network down'))).toBe(false);
    expect(isSupplyMissingError(undefined)).toBe(false);
  });

  it('the error toast on a refused apply carries the real sentence', () => {
    const err = new ApiError(422, 'Unprocessable Content', SUPPLY_GATE_BODY);
    expect(getErrorMessage(err)).toBe(
      'line declares доставка; pick a delivered-object card or set supply_skipped',
    );
  });
});
