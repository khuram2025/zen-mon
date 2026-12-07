import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, ChevronDown, ChevronRight, Loader2 } from 'lucide-react'
import { api } from '@/lib/api'
import { cn } from '@/lib/utils'
import {
  portModeBreakdown, portModeLabel, previewGapText, previewHeadline, type ScopePreview,
} from './interfaceTargetsModel'

/** The draft fields the server's interface preview takes (POST /alert-rules/interface-preview). */
export type InterfacePreviewDraft = {
  metrics: string[]
  rule_id?: string | null
  device_id?: string | null; group_id?: string | null; device_type?: string | null; location?: string | null
  scope_tag?: string | null; profile_id?: string | null; if_role?: string | null; target?: string | null
  interface_scope?: Record<string, unknown> | null
}

/** Debounced, read-only fetch of what an interface rule draft matches. */
export function useInterfacePreview(draft: InterfacePreviewDraft, enabled: boolean) {
  const key = JSON.stringify(draft)
  const [debounced, setDebounced] = useState(key)
  useEffect(() => {
    const t = setTimeout(() => setDebounced(key), 400)
    return () => clearTimeout(t)
  }, [key])
  return useQuery<ScopePreview>({
    queryKey: ['alert-rules', 'interface-preview', debounced],
    queryFn: async () => (await api.post('/alert-rules/interface-preview', JSON.parse(debounced))).data,
    enabled,
    staleTime: 30_000,
    retry: false,
  })
}

/**
 * "Matches N interfaces on M devices" with the port mode breakdown and the devices that cannot be
 * judged right now (no SNMP data, polls failing, down, maintenance …). Those interfaces are in the
 * rule, but a link change on them cannot be seen until telemetry returns.
 */
export function InterfaceScopePreview({ query, compact }: { query: ReturnType<typeof useInterfacePreview>; compact?: boolean }) {
  const [open, setOpen] = useState(false)
  const p = query.data
  if (query.isError) {
    return <p className="text-xs text-muted" role="status">Match count unavailable.</p>
  }
  if (!p) {
    return <p className="flex items-center gap-1.5 text-xs text-muted" role="status"><Loader2 className="h-3 w-3 animate-spin" />Counting matching interfaces…</p>
  }
  if (!p.applies) return null
  const gaps = previewGapText(p)
  const rows = p.rows || []
  return (
    <div className={cn('rounded-lg border px-3 py-2 text-xs', gaps ? 'border-warning/40 bg-warning/5' : 'border-border bg-surface2/40')}
      role="status" aria-live="polite">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="font-semibold text-text">{previewHeadline(p)}</span>
        {query.isFetching && <Loader2 className="h-3 w-3 animate-spin text-muted" aria-label="Updating" />}
        {!!p.not_watched && <span className="text-muted">· {p.not_watched.toLocaleString()} admin-down or never-up, not watched for Down</span>}
      </div>
      {!compact && (
        <div className="mt-1 text-muted">
          Port mode of the interfaces the other filters match: {portModeBreakdown(p)}
          {p.port_mode && <> · <span className="text-text">{portModeLabel(p.port_mode)}</span> leaves out {(p.filtered_by_port_mode || 0).toLocaleString()}</>}
        </div>
      )}
      {gaps && (
        <div className="mt-1 flex items-start gap-1.5 text-warning">
          <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" aria-hidden />
          <span>
            {gaps}: they stay in the rule, but interface changes cannot be verified until telemetry returns.
            {p.gaps?.length ? ` ${p.gaps.map((g) => `${g.label} (${g.devices})`).join(' · ')}` : ''}
          </span>
        </div>
      )}
      {rows.length > 0 && (
        <button type="button" className="mt-1 inline-flex items-center gap-1 font-medium text-primary hover:underline"
          aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
          {open ? 'Hide devices' : `Show ${rows.length.toLocaleString()} device${rows.length === 1 ? '' : 's'}`}
        </button>
      )}
      {open && (
        <ul className="mt-1 max-h-56 space-y-0.5 overflow-auto">
          {rows.map((r) => (
            <li key={r.device_id} className="flex flex-wrap items-baseline gap-x-2">
              <span className="font-medium text-text">{r.hostname}</span>
              {r.ip && <span className="text-muted">{r.ip}</span>}
              <span className="text-muted">
                {r.interfaces.toLocaleString()} interface{r.interfaces === 1 ? '' : 's'}
                {r.interfaces > 0 && <>{' '}(trunk {r.modes.trunk}, access {r.modes.access}, unknown {r.modes.unknown})</>}
              </span>
              {r.gaps.map((g) => (
                <span key={g.code} className="rounded border border-warning/40 px-1 text-2xs text-warning"
                  title={[g.hint, r.data_since ? `Since ${new Date(r.data_since).toLocaleString()}` : ''].filter(Boolean).join(' ') || undefined}>{g.label}</span>
              ))}
              {r.note && <span className="rounded border border-border px-1 text-2xs text-muted">{r.note.label}</span>}
              {r.gaps.find((g) => g.hint) && <span className="basis-full text-2xs text-muted">{r.gaps.find((g) => g.hint)!.hint}</span>}
            </li>
          ))}
          {p.truncated && <li className="text-muted">First {rows.length} devices shown.</li>}
        </ul>
      )}
    </div>
  )
}
