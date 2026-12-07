// Interface alert targets (docs/interface-alert-targets.md): the inventory selection an interface
// rule stores in `alert_rules.interface_scope`, the discovered switchport mode filter, and the words
// the editor uses for them. Pure functions: scripts/test-alert-rule-catalog.mjs runs them.

export type TargetKey = 'device_ids' | 'group_ids' | 'interface_ids' | 'tag_ids'
export type PortModeFilter = 'trunk' | 'access' | 'not_access'
export type InterfaceScope = Partial<Record<TargetKey, string[]>> & { port_mode?: PortModeFilter | null }

export const TARGET_FIELDS: { key: TargetKey; label: string; remote?: 'devices' | 'interfaces' }[] = [
  { key: 'device_ids', label: 'Devices', remote: 'devices' },
  { key: 'group_ids', label: 'Device groups' },
  { key: 'interface_ids', label: 'Individual interfaces', remote: 'interfaces' },
  { key: 'tag_ids', label: 'Interface tags' },
]

export const PORT_MODE_OPTIONS: { value: PortModeFilter; label: string; hint: string }[] = [
  { value: 'trunk', label: 'Trunk ports only', hint: 'Ports that carry tagged VLANs.' },
  { value: 'not_access', label: 'Exclude access ports', hint: 'Trunks and ports whose mode is unknown stay covered.' },
  { value: 'access', label: 'Access ports only', hint: 'Ports that carry one VLAN untagged.' },
]
const PORT_MODE_SHORT: Record<PortModeFilter, string> = {
  trunk: 'Trunk ports', not_access: 'Not access ports', access: 'Access ports',
}

export function portModeLabel(mode?: string | null): string {
  return mode && mode in PORT_MODE_SHORT ? PORT_MODE_SHORT[mode as PortModeFilter] : 'Any port mode'
}

/** "Devices (2) · Trunk ports" — empty when nothing narrows the rule. */
export function selectionSummary(scope: InterfaceScope | null | undefined): string {
  const s = scope || {}
  const parts = TARGET_FIELDS.filter((f) => s[f.key]?.length).map((f) => `${f.label} (${s[f.key]!.length})`)
  if (s.port_mode) parts.push(portModeLabel(s.port_mode))
  return parts.join(' · ')
}

/** What the payload stores: list fields with values, the port mode when set, else null. */
export function storedScope(scope: InterfaceScope | null | undefined): InterfaceScope | null {
  const s = scope || {}
  const out: InterfaceScope = {}
  for (const f of TARGET_FIELDS) if (s[f.key]?.length) out[f.key] = s[f.key]
  if (s.port_mode) out.port_mode = s.port_mode
  return Object.keys(out).length ? out : null
}

export type DeviceScopeDraft = {
  device_id?: string; group_id?: string; device_type?: string; location?: string; scope_tag?: string; profile_id?: string
}

/** The device scope in words, naming what it can: "Device group Core", "Device type switch". */
export function deviceScopeText(s: DeviceScopeDraft, names: { device?: string | null; group?: string | null; template?: string | null } = {}): string {
  const parts: string[] = []
  if (s.device_id) parts.push(`Device ${names.device || s.device_id.slice(0, 8)}`)
  if (s.group_id) parts.push(`Device group ${names.group || s.group_id.slice(0, 8)}`)
  if (s.device_type) parts.push(`Device type ${s.device_type}`)
  if (s.location) parts.push(`Location matching “${s.location}”`)
  if (s.scope_tag) parts.push(`Tag ${s.scope_tag}`)
  if (s.profile_id) parts.push(`Template ${names.template || 'selected'}`)
  return parts.length ? parts.join(' · ') : 'All devices'
}

export type ScopePreview = {
  applies: boolean
  devices?: number
  interfaces?: number
  not_watched?: number
  port_mode?: PortModeFilter | null
  port_modes?: { trunk: number; access: number; unknown: number }
  filtered_by_port_mode?: number
  gap_devices?: number
  gap_interfaces?: number
  gaps?: { code: string; label: string; devices: number }[]
  rows?: {
    device_id: string; hostname: string; ip: string; interfaces: number; not_watched: number; status?: string
    modes: { trunk: number; access: number; unknown: number }; gaps: { code: string; label: string }[]; data_since?: string | null
  }[]
  truncated?: boolean
}

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`

/** "Matches 12 interfaces on 3 devices" — the count shown before saving. */
export function previewHeadline(p: ScopePreview | null | undefined): string {
  if (!p || !p.applies) return ''
  if (!p.interfaces) return 'Matches no interfaces'
  return `Matches ${plural(p.interfaces, 'interface')} on ${plural(p.devices || 0, 'device')}`
}

/** "2 devices (5 interfaces) have monitoring gaps" — empty without gaps. */
export function previewGapText(p: ScopePreview | null | undefined): string {
  if (!p?.applies || !p.gap_devices) return ''
  return `${plural(p.gap_devices, 'device')} (${plural(p.gap_interfaces || 0, 'interface')}) cannot be fully monitored right now`
}

/** "Trunk 40 · Access 280 · Unknown 20" over the interfaces the other filters match. */
export function portModeBreakdown(p: ScopePreview | null | undefined): string {
  const m = p?.port_modes
  if (!m) return ''
  return `Trunk ${m.trunk.toLocaleString()} · Access ${m.access.toLocaleString()} · Unknown ${m.unknown.toLocaleString()}`
}
