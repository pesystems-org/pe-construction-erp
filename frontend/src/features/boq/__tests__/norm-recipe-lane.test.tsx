// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
//
// Assembly picker's "Норми анализи" lane — regression guard.
//
// The picker used to list only the 14 hand-made `oe_assemblies` rows while
// the real recipe libraries (awarded анализи + УСН norms) sat invisible.
// The lane browses both through `boqApi.searchNormRecipes` and applies via
// `boqApi.applyNormRecipe` - the server creates the position and runs the
// canonical norm-analysis apply, so a refused apply (missing component
// prices) must surface the gate's 422 detail, not a generic toast.

import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

vi.mock('@/stores/useCostDatabaseStore', async () => {
  const actual = await vi.importActual<
    typeof import('@/stores/useCostDatabaseStore')
  >('@/stores/useCostDatabaseStore');
  return {
    ...actual,
    useCostDatabaseStore: { getState: () => ({ activeRegion: undefined }) },
  };
});

vi.mock('../api', async () => {
  const actual = await vi.importActual<typeof import('../api')>('../api');
  return {
    ...actual,
    boqApi: {
      ...actual.boqApi,
      searchNormRecipes: vi.fn(),
      applyNormRecipe: vi.fn(),
    },
  };
});

vi.mock('@/shared/lib/api', () => ({
  apiGet: vi.fn(async () => ({ items: [], total: 0 })),
  apiPost: vi.fn(async () => ({})),
  apiErrorDetail: vi.fn((err: unknown) =>
    err && typeof err === 'object' && 'body' in err
      ? (err as { body?: { detail?: unknown } }).body?.detail
      : undefined,
  ),
  getErrorMessage: vi.fn((err: unknown) =>
    err instanceof Error ? err.message : 'error',
  ),
  triggerDownload: vi.fn(),
}));

import { AssemblyPickerModal } from '../BOQModals';
import { boqApi } from '../api';

const PRECEDENT = {
  id: 'prec-0001',
  anchor: null,
  jifwr: '64.001',
  resolved_jifwr: '64.001',
  resolve_score: null,
  name: 'Доставка и полагане на пясък за пясъчна възглавница',
  unit: 'м3',
  unit_compatible: true,
  recipe_complete: true,
  resource_count: 3,
  direct_total: '45.00',
  total: '53.690000',
  observed_rate: null,
  instance_count: 2,
  bill_refs_ok: 2,
  source_doc: 'bill-7',
};

const NORM = {
  jifwr: '63.305',
  name: 'Пълнена пясъчна възглавница',
  unit: 'м3',
  book_id: 1,
  group_id: 1,
  score: 12.5,
  unit_compatible: true,
  book_name: 'ТНС 63 - Земни работи',
};

function renderModal() {
  (boqApi.searchNormRecipes as ReturnType<typeof vi.fn>).mockResolvedValue({
    precedents: [PRECEDENT],
    norms: [NORM],
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <AssemblyPickerModal
          boqId="boq-1"
          onClose={vi.fn()}
          onApplied={vi.fn()}
        />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('AssemblyPickerModal - Норми анализи lane', () => {
  it('defaults to the norms lane and queries both libraries', async () => {
    renderModal();
    await waitFor(() =>
      expect(boqApi.searchNormRecipes).toHaveBeenCalled(),
    );
    expect(await screen.findByText(PRECEDENT.name)).toBeInTheDocument();
    expect(await screen.findByText(NORM.name)).toBeInTheDocument();
    expect(screen.getByText('АНАЛИЗ')).toBeInTheDocument();
    expect(screen.getByText('УСН')).toBeInTheDocument();
  });

  it('applies a precedent through the recipe endpoint with precedent_id', async () => {
    (boqApi.applyNormRecipe as ReturnType<typeof vi.fn>).mockResolvedValue({
      position_id: 'pos-1',
      ordinal: 'АНА-prec-00',
      applied: {},
    });
    renderModal();
    await screen.findByText(PRECEDENT.name);
    const applyButtons = screen.getAllByRole('button', { name: 'Apply' });
    fireEvent.click(applyButtons[0] as Element);
    await waitFor(() =>
      expect(boqApi.applyNormRecipe).toHaveBeenCalledWith(
        'boq-1',
        expect.objectContaining({ precedent_id: 'prec-0001' }),
      ),
    );
  });

  it('surfaces the 422 missing_rates detail instead of a generic error', async () => {
    (boqApi.applyNormRecipe as ReturnType<typeof vi.fn>).mockRejectedValue({
      status: 422,
      body: {
        detail: {
          detail: 'missing_rates',
          missing: [{ name: 'пясък ф0-2' }, { name: 'валяк 10т' }],
          created_ordinal: 'У-63.305',
        },
      },
    });
    renderModal();
    await screen.findByText(NORM.name);
    const applyButtons = screen.getAllByRole('button', { name: 'Apply' });
    fireEvent.click(applyButtons[1] as Element);
    await waitFor(() =>
      expect(boqApi.applyNormRecipe).toHaveBeenCalledWith(
        'boq-1',
        expect.objectContaining({ jifwr: '63.305' }),
      ),
    );
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('пясък ф0-2');
    expect(alert.textContent).toContain('валяк 10т');
    expect(alert.textContent).toContain('У-63.305');
  });
});
