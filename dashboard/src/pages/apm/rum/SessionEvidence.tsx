import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { useAuth, hasPermission } from '@/stores/auth'
import type { RumSession, RumTimelineEvent } from '@/types/apm'
import { udtApi } from '../../udt/api'
import { netpathApi } from '../../netpath/api'

function MaskedReplay({ events }: { events: RumTimelineEvent[] }) {
  const frames = events.filter(e => e.action_type === 'click' && /^(?:[a-f0-9]{4}){1,25}$/.test(e.attributes?.['zp.frame'] || ''))
  const [index,seek] = useState(0)
  const [playing,play] = useState(false)
  const frame = frames[index]
  useEffect(() => {
    if (!playing) return
    const timer = setTimeout(() => index+1 < frames.length ? seek(index+1) : play(false), 900)
    return () => clearTimeout(timer)
  },[index,playing,frames.length])
  if (!frame) return null
  const [click,...boxes] = frame.attributes!['zp.frame'].match(/.{4}/g)!.map(box => [...box].map(v => parseInt(v,16)))
  return <section className="rounded-xl border border-border p-4 text-sm">
    <h3 className="font-semibold">Masked click replay · {index+1} of {frames.length}</h3>
    <p className="text-xs text-muted">Approximate regions at each consented click · {new Date(frame.timestamp).toLocaleString()}</p>
    <svg aria-label="Masked viewport and click" viewBox="0 0 160 100" className="mx-auto my-3 w-full max-w-md rounded-lg border border-border bg-surface">
      {boxes.map(([x,y,right,bottom],i) => <rect key={i} x={10*x} y={6.25*y} width={10*Math.max(1,right-x+1)} height={6.25*Math.max(1,bottom-y+1)} className="fill-primary/10 stroke-primary/30" strokeWidth=".5"/>)}
      <circle cx={10*click[0]+5} cy={6.25*click[1]+3} r="3" className="fill-primary"/>
    </svg>
    <div className="flex gap-4"><button className="text-primary" onClick={() => {if (!playing && index===frames.length-1) seek(0);play(!playing)}}>{playing?'Pause':'Play'}</button>
      <input className="grow" type="range" aria-label="Click frame" max={frames.length-1} value={index} onChange={e => seek(Number(e.target.value))} /></div>
  </section>
}

export function SessionEvidence({session,events}:{session:RumSession; events:RumTimelineEvent[]}) {
  const user = useAuth(s => s.user)
  const ip = session.client_ip
  const hosts = new Set<string>()
  for (const event of events) {
    try {if (event.event_type==='view') hosts.add(new URL(event.url || event.page_url || '').hostname)} catch { /* relative URL */ }
  }
  const devices = useQuery({
    queryKey:['udt','rum-match',ip], queryFn:() => udtApi.endpoints({q:ip,limit:25}),
    enabled:!!ip && hasPermission(user,'udt.view'), staleTime:60000,
  })
  const probes = useQuery({
    queryKey:['netpath','rum-probes'], queryFn:() => netpathApi.probes(),
    enabled:!!hosts.size && hasPermission(user,'netpath.view'), staleTime:60000,
  })
  const matches = devices.data?.data.filter(e => e.ip === ip) || []
  const from = new Date(Date.parse(session.started_at)-60000).toISOString()
  const to = new Date(Date.parse(session.last_seen)+60000).toISOString()
  return <>
    <MaskedReplay events={events} />
    <section className="space-y-2 rounded-xl border border-border p-4 text-xs">
      <h3 className="text-sm font-semibold">Network evidence</h3>
      {ip && hasPermission(user,'udt.view') && <>
        <Link className="text-primary" to={'/udt?q='+encodeURIComponent(ip)}>Check address history and switch ports for {ip}</Link>
        {matches.map(e => <p key={e.id}><Link className="text-primary" to={'/udt/endpoints/'+e.id}>{e.hostname || e.mac}</Link> · {e.switch_hostname || e.gateway_hostname || 'Unknown switch'} · {e.if_name || e.if_index || 'Port unknown'} · {e.is_direct ? 'direct' : 'indirect or unverified'} · observed {e.last_seen || 'time unknown'}</p>)}
        <p className="text-muted">Low confidence · {matches.length} current IP matches. Check observation times, address reuse and shared gateways before attributing this session.</p>
      </>}
      {ip && hasPermission(user,'netflow.view') && <Link className="block text-primary" to={'/netflow/forensics?' + new URLSearchParams({talker:ip,from,to})}>Inspect traffic for this IP within one minute of the session</Link>}
      {hasPermission(user,'netpath.view') && <>
        {probes.data?.data.filter(p => hosts.has(p.target_host.toLowerCase()) || hosts.has(p.target_ip || '')).map(p =>
          <p key={p.id}><Link className="text-primary" to={'/netpath/probes/'+p.id}>{p.target_host}</Link> · {p.last_rtt_ms ?? '—'} ms · {p.last_loss_pct ?? '—'}% loss · {p.last_run_at} · Host match only, probe path may differ</p>)}
        <Link className="block text-primary" to="/netpath">Review WAN probes</Link>
      </>}
      {(devices.isError || probes.isError) && <p>Some network evidence could not be loaded.</p>}
      <p className="text-muted">Trace IDs link browser requests to backend spans. Confirm server and database timings in the trace.</p>
    </section>
  </>
}
