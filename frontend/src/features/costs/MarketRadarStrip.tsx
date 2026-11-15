// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// MarketRadarStrip — the country-flag region tabs' replacement.
//
// Instead of national flags this strip shows the market itself: the top
// observed median prices across imported КСС evidence. Each card is a real
// price a bidder actually submitted (percentile_disc — never an
// interpolated mean), with its evidence breadth (rows/tenders) and latest
// sighting. Click-through opens /costs/radar for the full sortable grid.
import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { TrendingUp } from 'lucide-react';
import { useAuthStore } from '@/stores/useAuthStore';
import { getNumberLocale } from '@/stores/usePreferencesStore';

interface RadarRow {
  desc: string;
  unit: string | null;
  currency: string;
  median_price: number | null;
  obs: number;
  tenders: number;
  last_seen: string | null;
}

export function MarketRadarStrip() {
  const navigate = useNavigate();
  const [rows, setRows] = useState<RadarRow[]>([]);

  useEffect(() => {
    const token = useAuthStore.getState().accessToken;
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (token) headers['Authorization'] = `Bearer ${token}`;
    fetch('/api/v1/costs/price-radar/?sort=obs&order=desc&limit=24', { headers })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => setRows(d?.rows ?? []))
      .catch(() => setRows([]));
  }, []);

  if (!rows.length) {
    return (
      <button
        onClick={() => navigate('/costs/import')}
        className="flex items-center gap-2 shrink-0 rounded-t-lg px-3.5 py-2.5 border-b-2 border-transparent text-content-tertiary hover:text-oe-blue-text hover:bg-oe-blue-subtle/10 transition-all"
      >
        <TrendingUp size={14} />
        <span className="text-sm font-medium whitespace-nowrap">Market radar — import КСС to populate</span>
      </button>
    );
  }

  return (
    <div className="flex items-stretch gap-1.5 overflow-x-auto min-w-0">
      {rows.slice(0, 12).map((r, i) => (
        <button
          key={i}
          onClick={() => navigate(`/costs/radar?q=${encodeURIComponent(r.desc.slice(0, 40))}`)}
          title={r.desc}
          className="group relative shrink-0 rounded-t-lg px-3 py-1.5 border-b-2 border-transparent hover:bg-surface-secondary transition-all text-left"
        >
          <div className="text-2xs text-content-tertiary truncate max-w-[160px]">{r.desc}</div>
          <div className="text-sm font-semibold tabular-nums text-content-primary">
            {r.median_price != null
              ? r.median_price.toLocaleString(getNumberLocale(), { maximumFractionDigits: 2 })
              : '—'}
            <span className="text-2xs font-normal text-content-tertiary"> {r.currency}/{r.unit}</span>
          </div>
          <div className="text-2xs text-content-quaternary">{r.obs} rows · {r.tenders}t</div>
        </button>
      ))}
      <button
        onClick={() => navigate('/costs/radar')}
        className="shrink-0 rounded-t-lg px-3 py-2 border-b-2 border-transparent text-oe-blue-text text-sm font-medium hover:bg-oe-blue-subtle/10 transition-all self-center"
      >
        Radar →
      </button>
    </div>
  );
}

export default MarketRadarStrip;
