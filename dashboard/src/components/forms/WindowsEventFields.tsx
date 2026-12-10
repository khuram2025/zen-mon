import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, ChevronDown, ChevronRight, Loader2 } from 'lucide-react'
import { api } from '@/lib/api'
import { cn } from '@/lib/utils'
import { FormField } from '@/components/ui/FormField'
import { Input } from '@/components/ui/Input'
import {
  COMMON_EVENT_CHANNELS, eventMatchLabel, eventMatchPayload, eventMatchProblem,
  type EventMatch, type EventMatchDraft,
} from './serverAlertRule'

/** POST /host-alert-rules/windows-event-coverage (windows_event_alerts.coverage). */
export type EventCoverage = {
  label: string
  servers: number
  counts: Record<CoverageState, number>
  items: { server_id: string; name: string; state: CoverageState; label: string; policy: string | null }[]
  truncated: boolean
}
export type CoverageState = 'yes' | 'level' | 'narrower' | 'partly' | 'no' | 'unsupported' | 'not_windows' | 'no_agent'

/** "3 of 5 Windows servers collect it; 2 do not (agent policy), 1 agent too old." */
export function coverageHeadline(c: EventCoverage): string {
  const n = c.counts
  const windows = n.yes + n.level + n.partly + n.no + n.unsupported
  if (!c.servers) return 'No server in this scope.'
  if (!windows) return 'No Windows server with an agent in this scope.'
  const parts = [`${n.yes} of ${windows} Windows server${windows === 1 ? '' : 's'} collect${n.yes === 1 ? 's' : ''} it`]
  if (n.level) parts.push(`${n.level} only if the event's level is collected`)
  if (n.narrower) parts.push(`${n.narrower} only when the event also meets a filter's provider, field or message condition`)
  if (n.partly) parts.push(`${n.partly} only some of the IDs`)
  if (n.no) parts.push(`${n.no} not at all (agent policy)`)
  if (n.unsupported) parts.push(`${n.unsupported} agent${n.unsupported === 1 ? '' : 's'} too old`)
  return `${parts.join('; ')}.`
}

/** Whether servers in scope would never send the events (the rule would stay silent there). */
export function coverageGap(c: EventCoverage): boolean {
  return c.counts.no + c.counts.partly + c.counts.unsupported > 0 || c.counts.yes + c.counts.level === 0
}

type Scope = { server_id?: string | null; scope_tag?: string | null; group_id?: string | null }

function useCoverage(match: EventMatch | null, scope: Scope) {
  const key = JSON.stringify({ event_match: match, ...scope })
  const [debounced, setDebounced] = useState(key)
  useEffect(() => {
    const t = setTimeout(() => setDebounced(key), 400)
    return () => clearTimeout(t)
  }, [key])
  return useQuery<EventCoverage>({
    queryKey: ['host-alert-rules', 'windows-event-coverage', debounced],
    queryFn: async () => (await api.post('/host-alert-rules/windows-event-coverage', JSON.parse(debounced))).data,
    enabled: !!match,
    staleTime: 30_000,
    retry: false,
  })
}

const STATE_TONE: Record<CoverageState, string> = {
  yes: 'text-success', level: 'text-muted', narrower: 'text-warning', partly: 'text-warning', no: 'text-danger',
  unsupported: 'text-warning', not_windows: 'text-muted', no_agent: 'text-muted',
}

/** The editor of a Windows event rule: channel, event IDs, optional provider and field, and the coverage check. */
export function WindowsEventFields({ value, onChange, scope }: {
  value: EventMatchDraft
  onChange: (next: EventMatchDraft) => void
  scope: Scope
}) {
  const set = (patch: Partial<EventMatchDraft>) => onChange({ ...value, ...patch })
  const match = eventMatchPayload(value)
  const problem = eventMatchProblem(value)
  const coverage = useCoverage(match, scope)
  const [open, setOpen] = useState(false)
  const c = coverage.data
  return (
    <div className="space-y-3">
      <div className="grid gap-2 sm:grid-cols-2">
        <FormField label="Channel" required hint="The event log, as Windows names it.">
          <Input list="zp-event-channels" value={value.channel} onChange={(e) => set({ channel: e.target.value })}
            placeholder="Security" aria-label="Event log channel" />
        </FormField>
        <FormField label="Event IDs" required hint={'One or more, comma separated (e.g. 4697, 4698). Each ID is its own alert per server.'}>
          <Input value={value.event_ids} onChange={(e) => set({ event_ids: e.target.value })} placeholder="1102"
            inputMode="numeric" aria-label="Event IDs" />
        </FormField>
      </div>
      <datalist id="zp-event-channels">
        {COMMON_EVENT_CHANNELS.map((ch) => <option key={ch} value={ch} />)}
      </datalist>
      <div className="grid gap-2 sm:grid-cols-3">
        <FormField label="Provider (optional)" hint="Only events from this source.">
          <Input value={value.provider} onChange={(e) => set({ provider: e.target.value })}
            placeholder="Microsoft-Windows-Security-Auditing" aria-label="Event provider" />
        </FormField>
        <FormField label="Event field (optional)" hint="Name of one event data field.">
          <Input value={value.field_name} onChange={(e) => set({ field_name: e.target.value })} placeholder="ServiceName"
            aria-label="Event field name" />
        </FormField>
        <FormField label="Field value" hint="Exact value, case-insensitive.">
          <Input value={value.field_value} onChange={(e) => set({ field_value: e.target.value })} placeholder="PSEXESVC"
            aria-label="Event field value" />
        </FormField>
      </div>
      {problem ? (
        <p className="text-xs text-warning" role="status">{problem}</p>
      ) : (
        <p className="text-xs text-muted">
          Fires on <span className="text-text">{eventMatchLabel(match)}</span> collected from a server. One alert per server and
          event ID; a repeat updates it and pages again only after the cooldown. The alert closes by itself after the event
          expiry window without a new event. The rule matches what the agent sends: it does not make the agent collect more.
        </p>
      )}
      {match && (
        coverage.isError ? (
          <p className="text-xs text-muted" role="status">Collection check unavailable.</p>
        ) : !c ? (
          <p className="flex items-center gap-1.5 text-xs text-muted" role="status"><Loader2 className="h-3 w-3 animate-spin" />Checking which servers collect it…</p>
        ) : (
          <div className={cn('rounded-lg border px-3 py-2 text-xs', coverageGap(c) ? 'border-warning/40 bg-warning/5' : 'border-border bg-surface2/40')}
            role="status" aria-live="polite">
            <div className="flex items-start gap-1.5">
              {coverageGap(c) && <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0 text-warning" aria-hidden />}
              <span className="text-text">{coverageHeadline(c)}</span>
              {coverage.isFetching && <Loader2 className="h-3 w-3 animate-spin text-muted" aria-label="Updating" />}
            </div>
            {coverageGap(c) && (
              <p className="mt-1 text-muted">
                Add the channel and IDs to the server&apos;s agent policy (Servers › Agent Policies › Event log) for the rule to fire there.
                Security audit events also need the matching Windows audit policy on the server.
              </p>
            )}
            {c.items.length > 0 && (
              <button type="button" className="mt-1 inline-flex items-center gap-1 font-medium text-primary hover:underline"
                aria-expanded={open} onClick={() => setOpen(!open)}>
                {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
                {open ? 'Hide servers' : `Show ${c.items.length.toLocaleString()} server${c.items.length === 1 ? '' : 's'}`}
              </button>
            )}
            {open && (
              <ul className="mt-1 max-h-48 space-y-0.5 overflow-y-auto">
                {c.items.map((i) => (
                  <li key={i.server_id} className="flex flex-wrap gap-x-2">
                    <span className="text-text">{i.name}</span>
                    <span className={STATE_TONE[i.state]}>{i.label}</span>
                    {i.policy && <span className="text-muted">· policy {i.policy}</span>}
                  </li>
                ))}
                {c.truncated && <li className="text-muted">Only the first {c.items.length} are listed.</li>}
              </ul>
            )}
          </div>
        )
      )}
    </div>
  )
}
