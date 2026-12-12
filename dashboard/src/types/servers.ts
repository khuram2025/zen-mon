/** Types for the Servers monitoring module (/servers, /agent-fleet, /agent-policies, /server-baselines). */

export type ServerStatus = 'healthy' | 'warning' | 'critical' | 'unknown' | 'stale' | 'disabled' | 'monitoring_interrupted'
export type AgentStatus = 'enrolling' | 'online' | 'stale' | 'offline' | 'disabled' | 'updating' | 'error'
export type OsType = 'windows' | 'linux' | 'macos' | 'bsd' | 'other' | 'unknown'
export type CollectionMode = 'agent' | 'agentless_wmi' | 'agentless_winrm' | 'snmp' | 'ssh' | 'none'
export type UpdateRing = 'canary' | 'beta' | 'stable' | 'pinned'
export type Severity = 'info' | 'warning' | 'critical'

export interface ServerItem {
  id: string
  display_name: string
  hostname: string | null
  fqdn: string | null
  primary_ip: string | null
  site_id: string | null
  site_name: string | null
  device_id: string | null
  os_type: OsType
  os_name: string | null
  os_version: string | null
  kernel_or_build: string | null
  architecture: string | null
  cpu_model?: string | null
  /** Logical processors reported by the host. */
  cpu_cores?: number | null
  cpu_physical_cores?: number | null
  memory_total_bytes?: number | null
  physical_disks?: ServerPhysicalDisk[]
  collection_mode: CollectionMode
  windows_credential_id: string | null
  snmp_credential_id: string | null
  ncm_credential_id: string | null
  status: ServerStatus
  environment: string | null
  owner: string | null
  tags: string[]
  last_seen: string | null
  /** Host boot time from the agent inventory; uptime is derived from it. */
  boot_time?: string | null
  description: string | null
  status_reasons: string[]
  agent_id: string | null
  agent_status: AgentStatus | null
  agent_version: string | null
  /** Feature flags advertised by the installed agent. */
  agent_capabilities?: string[]
  agent_last_heartbeat_at: string | null
  agent_last_metric_at?: string | null
  /** Agent clock offset from the controller, in seconds. A non-zero value
   *  on every agent points at the controller's clock, not the hosts'. */
  agent_clock_skew_s?: number | null
  /** When the offset was last measured; null = never measured (the offset reads 0 then). */
  agent_clock_skew_at?: string | null
  created_at: string
  updated_at: string
}

export interface ServerListResponse {
  items: ServerItem[]
  total: number
  page: number
  page_size: number
}

export interface FacetValue { value: string; count: number }
export interface ServerFacets {
  status: FacetValue[]
  os_type: FacetValue[]
  collection_mode: FacetValue[]
  environment: FacetValue[]
  tags: FacetValue[]
  sites: { id: string; name: string; count: number }[]
}

export interface ServerLiveMetrics {
  cpu_pct?: number
  memory_pct?: number
  disk_max_pct?: number
  net_bps?: number
}

export interface ServerMonitoringOverview {
  total: number
  status_counts: Partial<Record<ServerStatus, number>>
  os_counts: Partial<Record<OsType, number>>
  agent_counts: Partial<Record<AgentStatus, number>>
  sites: { id: string; name: string; server_count: number }[]
  top_cpu: TopPressureItem[]
  top_memory: TopPressureItem[]
  top_disk: TopPressureItem[]
  top_network: TopPressureItem[]
}

export interface TopPressureItem {
  server_id: string
  value: number
  display_name?: string
  hostname?: string | null
}

/** One part of an agent's collection (app.services.agent_collection). */
export interface AgentCollector {
  collector: 'metrics' | 'processes' | 'services' | 'events' | 'inventory'
  label: string
  /** error: the agent reports an error; late: nothing past its horizon while online;
   *  off: turned off in the policy; none: never delivered. */
  state: 'ok' | 'error' | 'late' | 'off' | 'none'
  since: string | null
  last_received_at: string | null
  error: string | null
  late_after_s: number
}

export interface AgentItem {
  id: string
  server_id: string | null
  server_name: string | null
  site_id: string | null
  site_name: string | null
  agent_uid: string
  hostname: string | null
  platform: string
  version: string | null
  status: AgentStatus
  api_key_prefix: string | null
  authorization_state: 'pending' | 'authorized' | 'revoked'
  authorization_source: string | null
  enrollment_token_prefix: string | null
  authorized_at: string | null
  revoked_at: string | null
  registration_conflict: boolean
  registration_conflict_revision: string | null
  registration_conflict_at: string | null
  registration_conflict_ip: string | null
  registration_conflict_attempts: number
  registration_conflict_install_id: string | null
  registration_conflict_hostname: string | null
  registration_conflict_version: string | null
  /** Set when this entry is a cloned installation that reported another agent's identity. */
  clone_of_agent_id?: string | null
  clone_of_hostname?: string | null
  last_heartbeat_at: string | null
  last_metric_at: string | null
  last_config_hash: string | null
  queue_depth: number
  spool_bytes: number
  clock_skew_s: number
  update_ring: UpdateRing
  desired_version: string | null
  current_version: string | null
  certificate_expires_at: string | null
  last_ip: string | null
  policy_id: string | null
  policy_name: string | null
  config_apply_error: string | null
  apm_status?: {
    enabled?: boolean
    profile?: string
    environment?: string
    state?: string
    gateway?: {
      listening?: boolean
      healthy?: boolean
      managed?: boolean
      version?: string
      grpc_port?: number
      http_port?: number
    }
    discovered?: number
    instrumented?: number
    failed?: number
    spans_forwarded_1m?: number
    export_errors_1m?: number
    spool_depth_spans?: number
    spool_bytes?: number
    dropped_spans_total?: number
    bundles?: Record<string, string>
    checked_at?: string | null
    last_error?: string | null
  }
  /** Feature flags the agent advertises, e.g. monitoring_profile_v1. */
  capabilities?: string[]
  // Progress of an upgrade requested from Agent Fleet, reported by agents
  // 1.14.1+. Empty when none has been reported.
  update_status?: AgentUpdateStatus
  // Installed package (core: server monitoring; full: with APM) and effective
  // monitoring profile, reported by agents 1.14.2+.
  package_flavor?: 'core' | 'full' | null
  monitoring_profile?: MonitoringProfile | null
  /** When clock_skew_s was last measured; null = never measured. */
  clock_skew_at?: string | null
  /** When the agent entered (or last progressed in) enrolment; null unless Enrolling. */
  enrolling_since?: string | null
  /** Authorized, still Enrolling 15 minutes after its last enrolment step. */
  enrolment_stalled?: boolean
  /** Against the newest stable package for its platform; unknown without a version or package. */
  version_state?: 'latest' | 'outdated' | 'unknown'
  latest_version?: string | null
  /** Collection health of the agent's server, one entry per collector. */
  collectors?: AgentCollector[]
  tags: string[]
  created_at: string
  updated_at: string
}

export interface AgentPolicy {
  id: string
  name: string
  description: string | null
  platform: 'windows' | 'linux' | 'any'
  metric_interval_s: number
  upload_interval_s: number
  process_top_n: number
  service_watchlist: string[]
  process_watchlist: string[]
  event_log_filters: Record<string, unknown>[]
  disk_ignore: string[]
  network_ignore: string[]
  cardinality_limits: Record<string, unknown>
  update_ring: UpdateRing
  feature_flags: Record<string, unknown>
  config_version: number
  is_builtin: boolean
  agent_count: number
  created_at: string
  updated_at: string
}

export interface InstallToken {
  token_id: string
  enrollment_token: string
  token_prefix: string
  expires_at: string
  max_uses: number
  server_url: string
  platform: string
  site_id: string | null
  policy_id: string | null
  install_command: string
  msi_download_url: string | null
}

export interface MetricPoint { timestamp: string; value: number | null }
export interface MetricSeries {
  metric: string
  unit: string | null
  label: string | null
  points: MetricPoint[]
}
export interface ServerMetricsResponse {
  server_id: string
  from: string
  to: string
  interval_s: number
  series: MetricSeries[]
}

export interface ServerProcess {
  pid: number
  name: string
  cmdline: string | null
  user_name: string | null
  cpu_pct: number | null
  memory_bytes: number | null
  started_at: string | null
  state?: string | null
  running?: boolean
  watchlisted?: boolean
  updated_at: string
}

export interface ServerPhysicalDisk {
  index: number
  device_id: string
  model: string
  manufacturer: string
  interface_type: string
  media_type: string
  size_bytes: number
  status: string
}

export interface ServerService {
  is_stale?: boolean
  service_name: string
  display_name: string | null
  start_mode: string | null
  state: string | null
  pid: number | null
  description: string | null
  updated_at: string
}

export interface ServerFilesystem {
  /** Inventory row older than the freshness window — the agent has not
   *  re-reported this volume, so treat the numbers as last-known. */
  is_stale?: boolean
  mount: string
  fs_type: string | null
  device: string | null
  total_bytes: number | null
  used_bytes: number | null
  free_bytes: number | null
  used_pct: number | null
  updated_at: string
}

export interface ServerNetworkInterface {
  if_name: string
  mac_address: string | null
  ip_addresses: string[]
  speed_mbps: number | null
  is_up: boolean | null
  mtu: number | null
  updated_at: string
}

export interface ServerSoftware {
  package_name: string
  version: string | null
  vendor: string | null
  install_date: string | null
  updated_at: string
  /** The Inventory catalog's address of the product (`/inventory/software/<product_key>`); null while the row is not normalised. */
  product_key: string | null
  /** The normaliser's category (browser, security, ...); null while the row is not normalised. */
  category: string | null
}

export interface ServerEventRow {
  timestamp: string
  log_name: string
  level: string
  count: number
}

export interface ServerEventsResponse {
  items: ServerEventRow[]
  /** Channels the agent actually checked in the window, so an empty list
   *  can be shown as "clean" rather than "nothing collected". */
  channels: string[]
  hours: number
  truncated: boolean
}

export interface ServerSoftwareResponse {
  items: ServerSoftware[]
  total: number
  /** This response was cut at its `limit`: `total` is larger than `items`. */
  truncated: boolean
  /** The agent itself stopped at its cap (1,000 titles): the stored list is incomplete however much is requested. */
  agent_truncated: boolean
}

export interface ServerCommand {
  id: string
  command: string
  params: Record<string, unknown>
  status: string
  created_at: string
  sent_at: string | null
  completed_at: string | null
  expires_at: string | null
  success: boolean | null
  error_message: string | null
  requested_by_name: string | null
}

// ── Baselines ────────────────────────────────────────────────────────

export type BaselineRuleType = 'required' | 'prohibited' | 'required_kb'
export type BaselineMatchType = 'exact' | 'contains' | 'regex'
export type ComplianceStatus = 'compliant' | 'missing' | 'outdated' | 'prohibited'

export interface BaselineRule {
  id: string
  baseline_id: string
  rule_type: BaselineRuleType
  package_match: string
  match_type: BaselineMatchType
  min_version: string | null
  severity: Severity
  notes: string | null
  created_at: string
}

export interface BaselineRuleInput {
  rule_type: BaselineRuleType
  package_match: string
  match_type: BaselineMatchType
  min_version?: string | null
  severity: Severity
  notes?: string | null
}

export interface Baseline {
  id: string
  name: string
  description: string | null
  enabled: boolean
  os_type: string | null
  site_id: string | null
  site_name: string | null
  match_tags: string[]
  alerting: boolean
  rule_count: number
  servers_evaluated: number
  servers_compliant: number
  violations: number
  rules: BaselineRule[]
  created_at: string
  updated_at: string
}

export interface ComplianceResult {
  rule_id: string
  baseline_id: string
  status: ComplianceStatus
  found_package: string | null
  found_version: string | null
  expected: string | null
  severity: Severity
  first_failed_at: string | null
  evaluated_at: string
  baseline_name?: string
  server_id?: string
  server_name?: string
  hostname?: string | null
  os_type?: string
  rule_type: BaselineRuleType
  package_match: string
  match_type: BaselineMatchType
  min_version: string | null
  notes?: string | null
}

export interface ComplianceSummary {
  total: number
  compliant: number
  missing: number
  outdated: number
  prohibited: number
}

export type BaselineServerStatus = 'compliant' | 'violated' | 'not_evaluated'

export interface BaselineServerCoverage {
  server_id: string
  server_name: string
  hostname: string | null
  primary_ip: string | null
  os_type: string
  server_status: string
  last_seen: string | null
  compliance_status: BaselineServerStatus
  inventory_updated_at: string | null
  checked: number
  compliant: number
  violations: number
  critical: number
  missing: number
  outdated: number
  prohibited: number
  not_evaluated: number
  evaluated_at: string | null
  first_failed_at: string | null
}

export interface BaselineCoverageReport {
  baseline: Baseline
  summary: {
    servers_in_scope: number
    compliant: number
    violated: number
    not_evaluated: number
    evaluated: number
    violations: number
    last_evaluated: string | null
  }
  items: BaselineServerCoverage[]
  rule_summary: { rule_id: string; compliant: number; violated: number; not_evaluated: number }[]
  total: number
  page: number
  page_size: number
}

export type BaselineRuleCheck = Omit<ComplianceResult, 'status' | 'evaluated_at'> & {
  status: ComplianceStatus | 'not_evaluated'
  evaluated_at: string | null
}

export type MonitoringProfile = 'infrastructure' | 'apm' | 'combined'

export interface AgentUpdateStatus {
  // "profile" for a monitoring-profile change; absent or "upgrade" otherwise.
  kind?: 'upgrade' | 'profile'
  target_flavor?: 'core' | 'full' | null
  target_profile?: MonitoringProfile | null
  state?: 'requested' | 'downloading' | 'installing' | 'succeeded' | 'failed'
  target_version?: string
  from_version?: string | null
  error?: string | null
  updated_at?: string | null
}
