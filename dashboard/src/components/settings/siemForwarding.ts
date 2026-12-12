// SIEM forwarding (docs/siem-forwarding.md; server/app/services/siem_forwarding.py). Pure helpers for the
// Security & TLS card: the form's checks refuse what the appliance refuses, the payload never sends a token the
// administrator did not type, and the status line says what the sender last did.

export type SiemStream = 'alerts' | 'file_changes' | 'process_executions' | 'windows_event_matches'
export type SiemKind = 'syslog' | 'splunk_hec'
export type SiemTransport = 'udp' | 'tcp' | 'tls'

export interface SiemDestinationStatus {
  queued: number
  oldest_queued_at: string | null
  sent: number
  dropped: number
  last_success_at: string | null
  last_error: string | null
  last_error_at: string | null
  failures: number
  next_attempt_at: string | null
}

export interface SiemDestination {
  id: string
  name: string
  type: SiemKind
  enabled: boolean
  streams: SiemStream[]
  host: string | null
  port: number | null
  transport: SiemTransport | null
  facility: number
  url: string | null
  index: string | null
  ca_pem: string | null
  token_set: boolean
  status?: SiemDestinationStatus
}

export interface SiemForwardingDoc {
  destinations: SiemDestination[]
  queue: { queued: number; dropped: number }
  streams: { key: SiemStream; label: string }[]
  limits: { max_destinations: number; max_queue: number; max_age_hours: number }
}

export const SIEM_STREAMS: { key: SiemStream; label: string; hint: string }[] = [
  { key: 'alerts', label: 'Alerts', hint: 'Trigger, repeat, recovery and resolution of every alert.' },
  { key: 'file_changes', label: 'File changes', hint: 'What file integrity monitoring found, with hashes.' },
  { key: 'process_executions', label: 'Process executions', hint: 'Image, parent, account, SHA-256 and signature. Never the command line.' },
  { key: 'windows_event_matches', label: 'Windows event rule matches', hint: 'Events that matched a Windows event rule. No message text for process creation (4688/4689, Sysmon 1), service installs (4697, 7045), scheduled tasks (4698, 4702) or PowerShell script events (4103/4104).' },
]

export const DEFAULT_PORTS: Record<SiemTransport, number> = { udp: 514, tcp: 514, tls: 6514 }
export const FACILITIES = [16, 17, 18, 19, 20, 21, 22, 23].map((n) => ({ value: n, label: `local${n - 16}` }))

export interface SiemForm {
  id?: string
  name: string
  type: SiemKind
  enabled: boolean
  streams: SiemStream[]
  host: string
  port: string
  transport: SiemTransport
  facility: number
  url: string
  index: string
  token: string          // only what the administrator typed: empty keeps the stored token
  ca_pem: string
  token_set: boolean
}

export type SiemField = 'name' | 'host' | 'port' | 'url' | 'index' | 'token' | 'ca_pem' | 'streams'
export type SiemErrors = Partial<Record<SiemField, string>>

export const EMPTY_SIEM_FORM: SiemForm = {
  name: '', type: 'syslog', enabled: false, streams: ['alerts'], host: '', port: '', transport: 'tls', facility: 16,
  url: '', index: '', token: '', ca_pem: '', token_set: false,
}

export function formFromDestination(d: SiemDestination): SiemForm {
  return {
    id: d.id, name: d.name, type: d.type, enabled: d.enabled, streams: [...d.streams], host: d.host ?? '',
    port: d.port != null ? String(d.port) : '', transport: d.transport ?? 'tls', facility: d.facility || 16,
    url: d.url ?? '', index: d.index ?? '', token: '', ca_pem: d.ca_pem ?? '', token_set: d.token_set,
  }
}

const LABEL = /^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$/
const IPV4 = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/
const IPV6 = /^[0-9A-Fa-f:.]+$/

/** The appliance's host check (siem_forwarding.host_error): a name or address, never a URL or a port. */
export function siemHostError(host: string): string | null {
  const h = host.trim()
  if (!h) return 'Enter the host name or address of the receiver'
  if (h.length > 253) return 'The host name is too long'
  if (IPV4.test(h)) return null
  if (h.includes(':') && IPV6.test(h) && (h.match(/:/g) || []).length >= 2) return null
  if (/[/:@?#[\]\\ ]/.test(h) || /[\x00-\x1f\x7f]/.test(h)) return 'Enter a host name or address only, not a URL or a port'
  const labels = (h.endsWith('.') ? h.slice(0, -1) : h).split('.')
  if (!labels.every((l) => LABEL.test(l))) return 'Enter a valid host name (letters, digits, hyphens and dots)'
  return null
}

/** The appliance's HEC URL check (siem_forwarding.parse_hec_url). */
export function hecUrlError(url: string): string | null {
  const u = url.trim()
  if (!u) return 'Enter the HTTP Event Collector URL'
  if (u.length > 512 || /\s/.test(u)) return 'The URL is too long or contains spaces'
  if (!/^https:\/\//i.test(u)) return 'The URL must start with https:// (TLS is required)'
  let parsed: URL
  try {
    parsed = new URL(u)
  } catch {
    return 'Enter a valid URL, for example https://splunk.example.local:8088'
  }
  if (parsed.username || parsed.password) return 'Put the token in the token field, not in the URL'
  if (parsed.search || parsed.hash) return 'The URL must not carry a query or fragment (put the token in the token field)'
  const host = parsed.hostname.replace(/^\[|\]$/g, '')
  const why = siemHostError(host)
  if (why) return why
  const path = parsed.pathname
  if (path && path !== '/' && !/^\/[A-Za-z0-9._~/-]{0,255}$/.test(path)) return 'The URL path may contain only letters, digits and . _ ~ / -'
  return null
}

export function validateSiemForm(form: SiemForm, others: SiemForm[] = []): SiemErrors {
  const errors: SiemErrors = {}
  const name = form.name.trim()
  if (!name || name.length > 64) errors.name = 'The name must be 1-64 characters'
  else if (others.some((o) => o.id !== form.id && o.name.trim().toLowerCase() === name.toLowerCase())) {
    errors.name = 'Another destination has this name'
  }
  if (form.enabled && form.streams.length === 0) errors.streams = 'Choose at least one stream to forward'
  if (form.type === 'syslog') {
    const why = siemHostError(form.host)
    if (why) errors.host = why
    if (form.port.trim()) {
      const n = Number(form.port)
      if (!Number.isInteger(n) || n < 1 || n > 65535) errors.port = 'The port must be a whole number from 1 to 65535'
    }
  } else {
    const why = hecUrlError(form.url)
    if (why) errors.url = why
    if (form.index.trim() && !/^[a-z0-9][a-z0-9_-]{0,79}$/.test(form.index.trim())) {
      errors.index = 'The index must be lower-case letters, digits, _ and - (at most 80)'
    }
    if (form.token && (/\s/.test(form.token.trim()) || form.token.trim().length > 256)) errors.token = 'The token must be 1-256 characters without spaces'
    if (form.enabled && !form.token.trim() && !form.token_set) errors.token = 'Enter the HTTP Event Collector token'
  }
  if (form.ca_pem.trim()) {
    if (form.ca_pem.includes('PRIVATE KEY')) errors.ca_pem = 'Paste the CA certificate only, never a private key'
    else if (!form.ca_pem.includes('-----BEGIN CERTIFICATE-----')) errors.ca_pem = 'The CA certificate must be in PEM form (-----BEGIN CERTIFICATE-----)'
  }
  return errors
}

/** One destination as PUT sends it. A token goes only when typed; otherwise the stored one is kept. */
export function payloadFromForm(form: SiemForm): Record<string, unknown> {
  const base: Record<string, unknown> = {
    ...(form.id ? { id: form.id } : {}), name: form.name.trim(), type: form.type, enabled: form.enabled,
    streams: SIEM_STREAMS.map((s) => s.key).filter((k) => form.streams.includes(k)),
    ca_pem: form.ca_pem.trim() || null,
  }
  if (form.type === 'syslog') {
    return { ...base, host: form.host.trim(), transport: form.transport, facility: form.facility,
      port: form.port.trim() ? Number(form.port) : DEFAULT_PORTS[form.transport] }
  }
  const out: Record<string, unknown> = { ...base, url: form.url.trim(), index: form.index.trim() || null }
  if (form.token.trim()) out.token = form.token.trim()
  return out
}

export function payloadFromDestinations(list: SiemDestination[]): Record<string, unknown>[] {
  return list.map((d) => payloadFromForm(formFromDestination(d)))
}

export function targetText(d: SiemDestination): string {
  if (d.type === 'splunk_hec') return `Splunk HEC ${d.url ?? ''}`.trim()
  return `syslog ${(d.transport ?? 'tls').toUpperCase()} ${d.host ?? ''}:${d.port ?? ''}`
}

/** What the sender last did: never "working" without a success, never silent about an error or drops. */
export function statusText(d: SiemDestination): { tone: 'muted' | 'success' | 'warning' | 'danger'; text: string } {
  const s = d.status
  if (!d.enabled) return { tone: 'muted', text: 'Off' }
  if (!s) return { tone: 'muted', text: 'Unknown' }
  const lastError = s.last_error_at && (!s.last_success_at || s.last_error_at > s.last_success_at)
  if (lastError) return { tone: 'danger', text: `Failing: ${s.last_error ?? 'unknown error'}` }
  if (s.dropped > 0 && s.queued > 0) return { tone: 'warning', text: `${s.queued} queued, ${s.dropped} dropped` }
  if (!s.last_success_at) return { tone: 'muted', text: s.queued ? `${s.queued} queued, nothing sent yet` : 'Nothing sent yet' }
  return { tone: 'success', text: s.queued ? `Sending (${s.queued} queued)` : 'Sending' }
}
