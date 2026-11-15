// DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
// PriceRadarPage — median market prices over imported КСС evidence.
//
// Observed median unit prices grouped by folded description + unit +
// currency, with breadth (catalogs/tenders) on the row tooltip, observed
// min/max. Filterable by description, unit and tender. Prices are
// observed bids only — unpriced rows are counted separately and never
// enter the price columns.
import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Search, ArrowUpDown, ArrowUp, ArrowDown } from 'lucide-react';
import { Breadcrumb, Card } from '@/shared/ui';
import { PageHeader } from '@/shared/ui/PageHeader';
import { useAuthStore } from '@/stores/useAuthStore';
import { getNumberLocale } from '@/stores/usePreferencesStore';

interface RadarRow {
  desc: string;
  unit: string | null;
  currency: string;
  median_price: number | null;
  min_price: number | null;
  max_price: number | null;
  priced_rows: number;
  unpriced_rows: number;
  obs: number;
  catalogs: number;
  tenders: number;
  variants: number;
  tender_ids: string[];
  regions: string[];
  first_seen: string | null;
  last_seen: string | null;
  catalog_names: string[];
}

interface FunnelStage {
  token: string;
  items: number;
  median_price: number | null;
  min_price: number | null;
  max_price: number | null;
  tenders: number;
}

interface RadarResponse {
  rows: RadarRow[];
  facets: { units: string[]; domains: { id: string; label: string; count: number }[] };
  funnel: FunnelStage[];
  count: number;
}

const SORTS = [
  { id: 'obs', label: 'Rows' },
  { id: 'median', label: 'Median' },
  { id: 'min', label: 'Min' },
  { id: 'max', label: 'Max' },
  { id: 'last_seen', label: 'Latest' },
  { id: 'first_seen', label: 'Earliest' },
  { id: 'tenders', label: 'Tenders' },
  { id: 'catalogs', label: 'Catalogs' },
] as const;

function authHeaders(): Record<string, string> {
  const token = useAuthStore.getState().accessToken;
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  return headers;
}

const fmt = (v: number | null | undefined) =>
  v == null ? '—' : v.toLocaleString(getNumberLocale(), { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export function PriceRadarPage() {
  const { t } = useTranslation();
  const [q, setQ] = useState('');
  const [unit, setUnit] = useState('');
  const [tender, setTender] = useState('');
  const [domain, setDomain] = useState('');
  const [gmode, setGmode] = useState<'exact' | 'work'>('exact');
  const [sort, setSort] = useState<string>('obs');
  const [dir, setDir] = useState<'asc' | 'desc'>('desc');
  const [data, setData] = useState<RadarResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const limit = 100;

  const seq = useRef(0);
  const load = useMemo(() => async () => {
    const my = ++seq.current;
    setLoading(true);
    setError(null);
    try {
      const p = new URLSearchParams();
      if (q) p.set('q', q);
      if (unit) p.set('unit', unit);
      if (tender) p.set('tender_id', tender);
      if (domain) p.set('work_domain', domain);
      p.set('group', gmode);
      p.set('sort', sort);
      p.set('order', dir);
      p.set('limit', String(limit));
      p.set('offset', String(offset));
      const res = await fetch(`/api/v1/costs/price-radar/?${p}`, { headers: authHeaders() });
      const body = await res.json().catch(() => null);
      if (my !== seq.current) return; // a newer request is in flight — discard this response
      if (!res.ok) throw new Error(body?.detail ?? `Radar failed (${res.status})`);
      setData(body as RadarResponse);
    } catch (e) {
      if (my === seq.current) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (my === seq.current) setLoading(false);
    }
  }, [q, unit, tender, domain, gmode, sort, dir, offset]);

  useEffect(() => { void load(); }, [load]);

  const clickSort = (id: string) => {
    if (sort === id) setDir(dir === 'asc' ? 'desc' : 'asc');
    else { setSort(id); setDir('desc'); }
    setOffset(0);
  };

  const sel = (value: string, set: (v: string) => void, opts: string[], label: string) => (
    <select
      value={value}
      onChange={(e) => { set(e.target.value); setOffset(0); }}
      className="rounded-md border border-border-light bg-surface px-2 py-1.5 text-sm"
    >
      <option value="">{label}</option>
      {opts.map((o) => <option key={o} value={o}>{o}</option>)}
    </select>
  );

  return (
    <div className="space-y-4 animate-fade-in">
      <Breadcrumb items={[{ label: t('costs.title') }, { label: 'Market radar' }]} />
      <PageHeader
        srTitle="Market radar"
        subtitle={t('radar.subtitle', { defaultValue: 'Observed median prices across imported КСС evidence — hover a line for tender/catalog breadth.' })}
      />

      <Card className="p-4 space-y-3">
        {/* Filter bar */}
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative flex-1 min-w-[180px]">
            <Search size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-content-tertiary" />
            <input
              value={q}
              onChange={(e) => { setQ(e.target.value); setOffset(0); }}
              placeholder={t('radar.search', { defaultValue: 'Search description…' })}
              className="w-full rounded-md border border-border-light bg-surface pl-8 pr-3 py-1.5 text-sm"
            />
          </div>
          {sel(unit, setUnit, data?.facets.units ?? [], 'Unit')}
          <input
            value={tender}
            onChange={(e) => { setTender(e.target.value); setOffset(0); }}
            placeholder="Tender ID"
            className="w-24 rounded-md border border-border-light bg-surface px-2 py-1.5 text-sm"
          />
          {(['exact', 'work'] as const).map((g) => (
            <button
              key={g}
              onClick={() => { setGmode(g); setOffset(0); }}
              title={g === 'exact' ? 'Group by exact wording' : 'Merge spec variants by work signature'}
              className={`flex items-center gap-1 rounded-md px-2 py-1.5 text-2xs font-medium border transition-colors ${
                gmode === g ? 'border-oe-blue bg-oe-blue-subtle/20 text-oe-blue-text' : 'border-border-light text-content-secondary'
              }`}
            >
              {g === 'exact' ? 'Exact' : 'Specs merged'}
            </button>
          ))}
          <span className="w-px h-5 bg-border-light mx-1" />
          {SORTS.map((s) => (
            <button
              key={s.id}
              onClick={() => clickSort(s.id)}
              className={`flex items-center gap-1 rounded-md px-2 py-1.5 text-2xs font-medium border transition-colors ${
                sort === s.id ? 'border-oe-blue bg-oe-blue-subtle/20 text-oe-blue-text' : 'border-border-light text-content-secondary'
              }`}
            >
              {s.label}
              {sort === s.id ? (dir === 'asc' ? <ArrowUp size={11} /> : <ArrowDown size={11} />) : <ArrowUpDown size={11} className="opacity-40" />}
            </button>
          ))}
        </div>

        {/* Search funnel — only the NARROWING stages (token 2 onward);
            a lone first word is the result set itself, not a funnel. */}
        {data && data.funnel.length > 1 && (
          <div className="flex flex-wrap items-center gap-1.5 text-2xs">
            {data.funnel.slice(1).map((f, i) => (
              <span key={i} className="inline-flex items-center gap-1.5 rounded-md border border-border-light bg-surface-secondary/40 px-2 py-1">
                <span className="font-medium text-content">{f.token}</span>
                <span className="text-content-tertiary">
                  {f.items} items · med {fmt(f.median_price)}
                  {f.max_price != null && f.max_price !== f.min_price ? ` · ${fmt(f.min_price)}–${fmt(f.max_price)}` : ''}
                  {f.tenders > 0 ? ` · ${f.tenders} tenders` : ''}
                </span>
              </span>
            ))}
          </div>
        )}

        {/* Work-domain chips — the corpus category taxonomy applied to evidence */}
        {data && data.facets.domains.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            {data.facets.domains.map((d) => (
              <button
                key={d.id}
                onClick={() => { setDomain(domain === d.id ? '' : d.id); setOffset(0); }}
                className={`rounded-full px-2.5 py-1 text-2xs font-medium border transition-colors ${
                  domain === d.id
                    ? 'border-oe-blue bg-oe-blue-subtle/20 text-oe-blue-text'
                    : 'border-border-light text-content-secondary hover:bg-surface-secondary/60'
                }`}
              >
                {d.label} {d.count}
              </button>
            ))}
          </div>
        )}

        {error && <div className="text-sm text-red-600">{error}</div>}
        {loading && <div className="text-sm text-content-tertiary">{t('common.loading', { defaultValue: 'Loading…' })}</div>}

        {data && !loading && (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-2xs text-content-tertiary border-b border-border-light">
                  <th className="py-2 pr-3 font-medium">Description</th>
                  <th className="py-2 pr-3 font-medium">Unit</th>
                  <th className="py-2 pr-3 font-medium text-right">Median</th>
                  <th className="py-2 pr-3 font-medium text-right">Min</th>
                  <th className="py-2 pr-3 font-medium text-right">Max</th>
                  <th className="py-2 pr-3 font-medium">Cur</th>
                  <th className="py-2 pr-3 font-medium text-right" title="rows with a submitted price (+rows submitted with no price — blank or 0)">Rows</th>
                </tr>
              </thead>
              <tbody>
                {data.rows.map((r, i) => (
                  <tr key={i} className="border-b border-border-light/50 hover:bg-surface-secondary/50">
                    <td
                      className="py-1.5 pr-3 max-w-[420px] truncate"
                      title={`${r.desc}\n\nVariants pooled: ${r.variants} · Observations: ${r.obs}\nTenders: ${(r.tender_ids || []).join(', ') || '—'} · Catalogs: ${r.catalogs}\nFirst: ${r.first_seen ?? '—'} · Latest: ${r.last_seen ?? '—'}\n${(r.catalog_names || []).join('\n')}`}
                    >
                      {r.desc}
                    </td>
                    <td className="py-1.5 pr-3">{r.unit}</td>
                    <td className="py-1.5 pr-3 text-right font-medium tabular-nums">{fmt(r.median_price)}</td>
                    <td className="py-1.5 pr-3 text-right tabular-nums text-content-secondary">{fmt(r.min_price)}</td>
                    <td className="py-1.5 pr-3 text-right tabular-nums text-content-secondary">{fmt(r.max_price)}</td>
                    <td className="py-1.5 pr-3">{r.currency}</td>
                    <td
                      className="py-1.5 pr-3 text-right tabular-nums"
                      title={`${r.priced_rows} rows carry a submitted price${r.unpriced_rows > 0 ? ` · ${r.unpriced_rows} rows were submitted with no price (blank or 0)` : ''}`}
                    >
                      {r.priced_rows}
                      {r.unpriced_rows > 0 && <span className="text-content-tertiary"> +{r.unpriced_rows} no&nbsp;price</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {data.rows.length === 0 && (
              <p className="text-sm text-content-tertiary py-6 text-center">
                {(q || unit || tender || domain)
                  ? t('radar.no_match', { defaultValue: 'No rows match the current search/filters.' })
                  : t('radar.empty', { defaultValue: 'No КСС evidence imported yet — use /costs/import.' })}
              </p>
            )}
            <div className="flex items-center justify-between pt-3 text-2xs text-content-tertiary">
              <span>{data.count} groups · offset {offset}</span>
              <div className="flex gap-2">
                <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))} className="px-2 py-1 border border-border-light rounded disabled:opacity-40">Prev</button>
                <button disabled={data.rows.length < limit} onClick={() => setOffset(offset + limit)} className="px-2 py-1 border border-border-light rounded disabled:opacity-40">Next</button>
              </div>
            </div>
          </div>
        )}
      </Card>
    </div>
  );
}

export default PriceRadarPage;
