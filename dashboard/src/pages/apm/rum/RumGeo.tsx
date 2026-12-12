import { useEffect, useMemo, useState } from 'react'
import ReactECharts from 'echarts-for-react'
import * as echarts from 'echarts'
import { cn } from '@/lib/utils'
import { fmtPct } from '@/components/apm/shared'
import { fmtCount } from '@/components/apm/viz'
import { useTheme } from '@/stores/theme'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/Select'
import type { RumFilters, RumGeo, RumGeoClient, RumGeoCountry } from '@/types/apm'
import { QueryErrorPanel, RumCoverageNotice } from './RumUi'
import { isPrivateAddress, networkOf } from './insights'
import { BTN, Col, DASHED, EYEBROW, H2, MONO, MiniBar, PANEL, Pill, ROW_INTERACTIVE, SUB, ShareBar, TABLE, TBODY, TD, ToggleGroup, VitalPill, onRowKey, pct, plural } from './RumKit'
import { countryFlag, countryLabel, countryMapName } from './countries'
import { chartFont, chartTheme } from '@/lib/chartTheme'

type GeoMetric = 'sessions' | 'error_session_rate' | 'lcp_p75' | 'lcp_poor_pct'
const METRICS: Array<{ value: GeoMetric; label: string; fmt: (row: RumGeoCountry) => string; lowerIsBetter: boolean }> = [
  { value: 'sessions', label: 'Sessions', fmt: (row) => fmtCount(row.sessions), lowerIsBetter: false },
  { value: 'error_session_rate', label: 'Errored sessions', fmt: (row) => fmtPct(row.error_session_rate), lowerIsBetter: true },
  { value: 'lcp_p75', label: 'LCP p75', fmt: (row) => (row.lcp_p75 == null ? '—' : `${(row.lcp_p75 / 1000).toFixed(2)} s`), lowerIsBetter: true },
  { value: 'lcp_poor_pct', label: 'Poor LCP share', fmt: (row) => (row.lcp_poor_pct == null ? '—' : `${row.lcp_poor_pct.toFixed(0)}%`), lowerIsBetter: true },
]

let worldRegistered: Promise<boolean> | null = null
/** Registers the bundled world GeoJSON once per page load. */
function ensureWorldMap(): Promise<boolean> {
  if (!worldRegistered) {
    worldRegistered = fetch('/geo/world.json')
      .then((response) => response.json())
      .then((geo) => { echarts.registerMap('world', geo); return true })
      .catch(() => false)
  }
  return worldRegistered
}

type NetworkMeasure = 'events' | 'sessions' | 'lcp' | 'errors'

export function RumGeoPanel({ data, loading, error, onRetry, onFilter }: {
  data?: RumGeo
  loading?: boolean
  error?: unknown
  onRetry?: () => void
  onFilter: (key: keyof RumFilters, value: string) => void
}) {
  const [metric, setMetric] = useState<GeoMetric>('sessions')
  const [measure, setMeasure] = useState<NetworkMeasure>('events')
  const [mapReady, setMapReady] = useState(false)
  const theme = useTheme((state) => state.theme)
  const countries = useMemo(() => data?.countries ?? [], [data])
  useEffect(() => { if (countries.length) ensureWorldMap().then(setMapReady) }, [countries.length])
  const spec = METRICS.find((item) => item.value === metric) ?? METRICS[0]

  const option = useMemo(() => {
    const values = countries
      .map((row) => ({ name: countryMapName(row.country) ?? row.country, code: row.country, value: row[metric] == null ? null : metric === 'error_session_rate' ? (row[metric] as number) * 100 : row[metric], row }))
      .filter((item) => item.value != null && Number.isFinite(item.value as number))
    // Countries sharing one polygon (Hong Kong, Macao, Taiwan → China) merge by max.
    const merged = new Map<string, typeof values[number]>()
    for (const item of values) {
      const existing = merged.get(item.name)
      if (!existing || (item.value as number) > (existing.value as number)) merged.set(item.name, item)
    }
    const points = [...merged.values()]
    const max = Math.max(1, ...points.map((item) => item.value as number))
    const dark = theme === 'dark'
    const good = spec.lowerIsBetter ? ['#10b981', '#f59e0b', '#ef4444'] : ['#1d4ed8', '#3b82f6', '#93c5fd']
    return {
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'item',
        formatter: (params: { data?: { row?: RumGeoCountry; code?: string } }) => {
          const row = params.data?.row
          if (!row) return 'No traffic'
          return `<b>${countryFlag(row.country)} ${countryLabel(row.country)}</b><br/>${fmtCount(row.sessions)} sessions · ${fmtCount(row.views)} views<br/>Errored sessions ${fmtPct(row.error_session_rate)}<br/>LCP p75 ${row.lcp_p75 == null ? '—' : `${(row.lcp_p75 / 1000).toFixed(2)} s`} · INP p75 ${row.inp_p75 == null ? '—' : `${Math.round(row.inp_p75)} ms`}`
        },
      },
      visualMap: {
        min: 0, max, left: 12, bottom: 12, orient: 'horizontal', calculable: false,
        text: [spec.label, ''], textStyle: { color: dark ? '#94a3b8' : '#475569', fontSize: chartFont(10) },
        inRange: { color: spec.lowerIsBetter ? good : [...good].reverse() },
      },
      series: [{
        type: 'map', map: 'world', roam: true, zoom: 1.15, selectedMode: false,
        itemStyle: { areaColor: dark ? '#1e293b' : '#e2e8f0', borderColor: dark ? '#0f172a' : '#ffffff', borderWidth: 0.6 },
        emphasis: { label: { show: false }, itemStyle: { areaColor: '#f59e0b' } },
        data: points,
      }],
    }
  }, [countries, metric, spec, theme])

  if (error) return <QueryErrorPanel label="geography" error={error} onRetry={onRetry} />
  const located = countries.reduce((sum, row) => sum + row.sessions, 0)
  const unlocated = data?.unresolved?.sessions ?? 0
  const sessions = located + unlocated
  const clients = data?.clients ?? []
  const totals = data?.client_totals
  const allPrivate = clients.length > 0 && clients.every((row) => isPrivateAddress(row.client_ip))
  const networks = groupNetworks(clients)
  const clientEvents = totals?.events_with_ip ?? clients.reduce((sum, row) => sum + row.events, 0)
  const measureValue = (row: { events: number; sessions: number; errors: number; lcp: number | null }) => (measure === 'lcp' ? row.lcp ?? 0 : row[measure])
  const measureTotal = measure === 'lcp' ? Math.max(1, ...networks.map((row) => row.lcp ?? 0)) : Math.max(1, networks.reduce((sum, row) => sum + measureValue(row), 0))
  return (
    <div className="flex flex-col gap-3">
      <section className="flex flex-wrap items-start gap-3">
        <div className={cn(PANEL, 'flex min-w-0 flex-[1_1_22rem] flex-col gap-3 p-[18px]')}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className={H2}>Countries</h2>
            <Pill tone={located > 0 ? 'good' : 'neutral'}>{fmtCount(located)} of {plural(sessions, 'session')} located</Pill>
          </div>
          <ShareBar label={located > 0 ? `${located} sessions located, ${unlocated} without a country` : `All ${sessions} sessions have no country`} segments={[{ value: located, className: 'bg-primary' }, { value: unlocated, className: 'bg-muted2' }]} />
          {!countries.length ? (
            <>
              <div className="text-sm text-text2">
                {loading ? 'Loading geography…'
                  : data && !data.geoip_available ? 'The GeoIP database is not installed on this appliance and no CDN country header was received, so no session has a country.'
                  : allPrivate ? 'Every session in this window came from a private or reserved address. GeoIP is active, but internal addresses have no country, so the world map would be empty.'
                  : 'No session in this window resolved to a country.'}
              </div>
              <div className="flex flex-col gap-2">
                <span className={EYEBROW}>How to get location</span>
                {data && !data.geoip_available && (
                  <div className={cn(DASHED, 'px-3 py-2.5')}>
                    <div className="font-semibold text-text">Install the GeoIP database</div>
                    <div className={SUB}>Run <span className={MONO}>scripts/fetch-geoip.py</span> on the appliance; public client addresses then resolve to a country.</div>
                  </div>
                )}
                <div className={cn(DASHED, 'px-3 py-2.5')}>
                  <div className="font-semibold text-text">Forward the country from your proxy or CDN</div>
                  <div className={SUB}>If users reach the application through an edge that knows their country, send it as <span className={MONO}>CF-IPCountry</span> or <span className={MONO}>X-Country-Code</span> on the requests to the RUM collector.</div>
                </div>
                {allPrivate && <div className={SUB}>Until then, the client networks on this page show where traffic comes from inside your network.</div>}
              </div>
            </>
          ) : (
            <>
              <div className="flex justify-end">
                <Select value={metric} onValueChange={(value) => setMetric(value as GeoMetric)}>
                  <SelectTrigger className={cn(BTN, 'h-auto w-auto py-0')} aria-label="Map metric"><span>Colour by: <b className="font-semibold text-text">{spec.label}</b></span></SelectTrigger>
                  <SelectContent>{METRICS.map((item) => <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>)}</SelectContent>
                </Select>
              </div>
              {mapReady ? <ReactECharts theme={chartTheme()} option={option} style={{ height: 320 }} notMerge lazyUpdate /> : <div className="flex h-[320px] items-center justify-center text-xs text-muted">Loading the map…</div>}
              <div className="overflow-x-auto">
                <table className={TABLE}>
                  <thead><tr><Col>Country</Col><Col right>Sessions</Col><Col right>Errored</Col><Col right>LCP p75</Col><Col right>INP p75</Col></tr></thead>
                  <tbody className={TBODY}>
                    {countries.map((row) => (
                      <tr key={row.country} tabIndex={0} className={ROW_INTERACTIVE} aria-label={`Filter by ${countryLabel(row.country)}`} onClick={() => onFilter('country', row.country)} onKeyDown={(event) => onRowKey(event, () => onFilter('country', row.country))}>
                        <th scope="row" className={TD}><span className="mr-1.5" aria-hidden>{countryFlag(row.country)}</span>{countryLabel(row.country)}</th>
                        <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.sessions)}</td>
                        <td className={cn(TD, MONO, 'text-right', (row.error_session_rate ?? 0) > 0 && 'text-danger-fg')}>{fmtPct(row.error_session_rate)}</td>
                        <td className={cn(TD, 'text-right')}><VitalPill name="lcp" value={row.lcp_p75} samples={row.lcp_samples} /></td>
                        <td className={cn(TD, 'text-right')}><VitalPill name="inp" value={row.inp_p75} samples={row.inp_samples} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </div>

        <div className="flex min-w-0 flex-[1.6_1_34rem] flex-col gap-3">
          <div className={cn(PANEL, 'min-w-0 overflow-x-auto')}>
            <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3.5">
              <div>
                <h2 className={H2}>Client networks</h2>
                <div className={SUB}>{allPrivate ? 'Private addresses' : 'Client addresses'} grouped by /24 · share of {fmtCount(clientEvents)} events{totals && totals.distinct_ips > clients.length ? ` · from the ${fmtCount(clients.length)} busiest of ${fmtCount(totals.distinct_ips)} addresses` : ''}</div>
              </div>
              <ToggleGroup label="Measure" value={measure} onChange={setMeasure} options={[{ value: 'events', label: 'Events' }, { value: 'sessions', label: 'Sessions' }, { value: 'lcp', label: 'LCP' }, { value: 'errors', label: 'Errors' }]} />
            </div>
            <table className={TABLE}>
              <thead><tr><Col>Network</Col><Col right>Clients</Col><Col right>{measure === 'lcp' ? 'Worst client LCP p75' : MEASURE_LABEL[measure]}</Col><Col style={{ width: '30%' }}>{measure === 'lcp' ? 'Against the slowest' : 'Share'}</Col></tr></thead>
              <tbody className={TBODY}>
                {!networks.length && <tr><td colSpan={4} className="px-4 py-8 text-center text-xs text-muted">{loading ? 'Loading…' : 'No client addresses in this window.'}</td></tr>}
                {networks.map((row) => {
                  const value = measureValue(row)
                  const share = (value / measureTotal) * 100
                  return (
                    <tr key={row.network}>
                      <th scope="row" className={TD}><span className={MONO}>{row.network}</span></th>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.clients)}</td>
                      <td className={cn(TD, 'text-right')}>{measure === 'lcp' ? <VitalPill name="lcp" value={row.lcp} samples={row.lcpSamples} /> : <span className={MONO}>{fmtCount(value)}</span>}</td>
                      <td className={TD}><div className="flex items-center gap-2"><MiniBar width={share} className="flex-1" /><span className={cn(MONO, 'w-14 text-right')}>{measure === 'lcp' ? '' : pct(share, 1)}</span></div></td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>

          <div className={cn(PANEL, 'min-w-0 overflow-x-auto')}>
            <div className="px-4 py-3.5">
              <h2 className={H2}>Clients</h2>
              <div className={SUB}>Select a client to filter every RUM tab</div>
            </div>
            <table className={TABLE}>
              <thead><tr><Col>Address</Col><Col>Network</Col><Col right>Events</Col><Col right>Sessions</Col><Col right>LCP p75</Col><Col style={{ width: '24%' }}>Share</Col></tr></thead>
              <tbody className={TBODY}>
                {!clients.length && <tr><td colSpan={6} className="px-4 py-8 text-center text-xs text-muted">{loading ? 'Loading…' : 'No client addresses in this window.'}</td></tr>}
                {clients.slice(0, 50).map((row) => {
                  const share = clientEvents > 0 ? (row.events / clientEvents) * 100 : 0
                  return (
                    <tr key={row.client_ip} tabIndex={0} className={ROW_INTERACTIVE} aria-label={`Filter every RUM tab by client ${row.client_ip}`} onClick={() => onFilter('client_ip', row.client_ip)} onKeyDown={(event) => onRowKey(event, () => onFilter('client_ip', row.client_ip))}>
                      <th scope="row" className={TD}><span className={MONO}>{row.client_ip}</span></th>
                      <td className={cn(TD, MONO, 'text-text2')}>{networkOf(row.client_ip)}</td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.events)}</td>
                      <td className={cn(TD, MONO, 'text-right')}>{fmtCount(row.sessions)}</td>
                      <td className={cn(TD, 'text-right')}><VitalPill name="lcp" value={row.lcp_p75} samples={row.lcp_samples} /></td>
                      <td className={TD}><div className="flex items-center gap-2"><MiniBar width={share} className="flex-1" /><span className={cn(MONO, 'w-14 text-right')}>{pct(share, 1)}</span></div></td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            {clients.length > 50 && <div className={cn(SUB, 'px-4 py-2.5')}>Showing the 50 busiest of {plural(clients.length, 'address', 'addresses')}.</div>}
          </div>
        </div>
      </section>
      <RumCoverageNotice coverage={data?.coverage} />
    </div>
  )
}

const MEASURE_LABEL: Record<Exclude<NetworkMeasure, 'lcp'>, string> = { events: 'Events', sessions: 'Sessions', errors: 'Errors' }

function groupNetworks(clients: RumGeoClient[]) {
  const groups = new Map<string, { network: string; clients: number; events: number; sessions: number; errors: number; lcp: number | null; lcpSamples: number }>()
  for (const row of clients) {
    const network = networkOf(row.client_ip)
    const group = groups.get(network) ?? { network, clients: 0, events: 0, sessions: 0, errors: 0, lcp: null, lcpSamples: 0 }
    group.clients += 1
    group.events += row.events
    group.sessions += row.sessions
    group.errors += row.errors
    if (row.lcp_p75 != null && (group.lcp == null || row.lcp_p75 > group.lcp)) { group.lcp = row.lcp_p75; group.lcpSamples = row.lcp_samples }
    groups.set(network, group)
  }
  return [...groups.values()].sort((a, b) => b.events - a.events)
}
