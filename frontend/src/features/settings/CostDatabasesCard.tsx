// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
/**
 * Cost Databases card — the admin on/off switch for loaded regional cost
 * bases. Each row is one ``oe_costs_item.region``; toggling calls
 * ``PUT /v1/costs/region-gate/{region}`` which flips that region's items
 * inactive (hide, never delete) or restores exactly the rows the gate hid.
 * The local Bulgarian corpus (BG / Bulgaria, plus region-less learned
 * rows) is pinned on and cannot be gated off.
 */
import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Database, Loader2 } from 'lucide-react';
import { Card, CardHeader, CardContent, Badge, InfoHint, CountryFlag } from '@/shared/ui';
import { Toggle } from '@/shared/ui/Toggle';
import { apiGet, apiPut } from '@/shared/lib/api';
import { useToastStore } from '@/stores/useToastStore';
import { REGION_MAP } from '@/stores/useCostDatabaseStore';

interface RegionGateRow {
  region: string;
  count: number;
  catalog_resources: number;
  resource_prices: number;
  hidden: number;
  enabled: boolean;
  locked: boolean;
}

export function CostDatabasesCard() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const addToast = useToastStore((s) => s.addToast);
  const [busyRegion, setBusyRegion] = useState<string | null>(null);

  const { data, isLoading } = useQuery({
    queryKey: ['cost-region-gate'],
    queryFn: () => apiGet<RegionGateRow[]>('/v1/costs/region-gate/'),
    staleTime: 30_000,
  });

  const setEnabled = async (row: RegionGateRow, enabled: boolean) => {
    setBusyRegion(row.region);
    try {
      await apiPut(`/v1/costs/region-gate/${encodeURIComponent(row.region)}`, { enabled });
      // The gate hides via is_active flips, so every cost surface that
      // caches (search, regions, autocomplete, matcher) must refetch.
      queryClient.invalidateQueries({ queryKey: ['cost-region-gate'] });
      queryClient.invalidateQueries({ queryKey: ['cost-search'] });
      queryClient.invalidateQueries({ queryKey: ['cost-regions'] });
      addToast({
        type: 'success',
        title: enabled
          ? t('settings.cost_db_enabled', { defaultValue: 'Cost database enabled' })
          : t('settings.cost_db_disabled', { defaultValue: 'Cost database disabled' }),
        message: t('settings.cost_db_toggled', {
          defaultValue: '{{region}} is now {{state}} everywhere - search, matching, BOQ, assemblies.',
          region: REGION_MAP[row.region]?.name || row.region,
          state: enabled
            ? t('settings.cost_db_state_on', { defaultValue: 'active' })
            : t('settings.cost_db_state_off', { defaultValue: 'hidden' }),
        }),
      });
    } catch (err) {
      addToast({
        type: 'error',
        title: t('settings.cost_db_toggle_failed', { defaultValue: 'Could not change database state' }),
        message: err instanceof Error ? err.message : '',
      });
    } finally {
      setBusyRegion(null);
    }
  };

  return (
    <Card>
      <CardHeader
        title={t('settings.cost_db_title', { defaultValue: 'Cost databases' })}
        subtitle={t('settings.cost_db_desc', {
          defaultValue: 'Regional cost bases loaded on this server. A hidden base disappears from search, matching, the BOQ picker and assemblies - nothing is deleted.',
        })}
      />
      <CardContent>
        <InfoHint
          className="mb-3"
          text={t('settings.cost_db_hint', {
            defaultValue: 'The local Bulgarian corpus always stays on. Newly imported foreign bases appear here and can be switched off. Admin role required to change.',
          })}
        />
        {isLoading ? (
          <Loader2 size={16} className="animate-spin text-content-tertiary" />
        ) : (
          <ul className="divide-y divide-border-light">
            {(data ?? []).map((row) => {
              const info = REGION_MAP[row.region];
              const busy = busyRegion === row.region;
              return (
                <li key={row.region} className="flex items-center gap-3 py-2.5">
                  {info?.flag && info.flag !== 'custom' ? (
                    <CountryFlag code={info.flag} size={16} />
                  ) : (
                    <Database size={14} className="text-content-tertiary" />
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-medium text-content-primary truncate">
                      {info?.name || row.region}
                      {row.locked && (
                        <Badge variant="blue" size="sm" className="ms-2 text-2xs">
                          {t('settings.cost_db_local', { defaultValue: 'local corpus' })}
                        </Badge>
                      )}
                    </div>
                    <div className="text-2xs text-content-tertiary">
                      {[
                        row.count > 0 && `${row.count.toLocaleString()} ${t('settings.cost_db_positions', { defaultValue: 'items' })}`,
                        row.catalog_resources > 0 && `${row.catalog_resources.toLocaleString()} ${t('settings.cost_db_resources', { defaultValue: 'resources' })}`,
                        row.resource_prices > 0 && `${row.resource_prices.toLocaleString()} ${t('settings.cost_db_prices', { defaultValue: 'resource prices' })}`,
                      ].filter(Boolean).join(' · ') || t('settings.cost_db_empty', { defaultValue: 'no data' })}
                      {row.hidden > 0 && (
                        <>{' · '}{row.hidden.toLocaleString()} {t('settings.cost_db_hidden', { defaultValue: 'hidden' })}</>
                      )}
                      {' · '}{row.region}
                    </div>
                  </div>
                  {busy ? (
                    <Loader2 size={16} className="animate-spin text-content-tertiary" />
                  ) : (
                    <Toggle
                      checked={row.enabled}
                      disabled={row.locked}
                      onChange={(next) => void setEnabled(row, next)}
                      label={row.locked
                        ? t('settings.cost_db_always_on', { defaultValue: 'Always on' })
                        : row.enabled
                          ? t('settings.cost_db_on', { defaultValue: 'Active' })
                          : t('settings.cost_db_off', { defaultValue: 'Hidden' })}
                    />
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

export default CostDatabasesCard;
