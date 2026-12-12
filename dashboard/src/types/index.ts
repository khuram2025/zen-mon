export interface Device {
  id: string
  hostname: string
  // null for controller-reported children with no reachable IP of their own
  ip_address: string | null
  device_type: string
  location: string | null
  group_id: string | null
  group_name: string | null
  tags: string[]
  ping_enabled: boolean
  ping_interval: number
  status: DeviceStatus
  last_seen: string | null
  last_rtt_ms: number | null
  description: string | null
  created_at: string
  updated_at: string
  // Controller-managed children (migrate-069)
  poll_mode?: 'direct' | 'via_controller'
  managed_by_device_id?: string | null
  managed_by_hostname?: string | null
  serial_number?: string | null
  managed_ip?: string | null
  managed_source?: string | null
  managed_last_seen?: string | null
  promote_managed?: boolean
  managed_children_count?: number
}

export type DeviceStatus = 'up' | 'down' | 'degraded' | 'unknown' | 'maintenance'

export interface DeviceSummary {
  total: number
  up: number
  down: number
  degraded: number
  unknown: number
  maintenance: number
}

export interface DeviceGroup {
  id: string
  name: string
  description: string | null
  color: string | null
  device_count: number
}

export interface Alert {
  id: string
  rule_id: string | null
  device_id: string | null
  device_hostname: string | null
  device_ip: string | null
  service_check_id: string | null
  service_check_name: string | null
  status: 'active' | 'acknowledged' | 'resolved'
  severity: 'info' | 'warning' | 'critical'
  message: string
  triggered_at: string
  acknowledged_at: string | null
  resolved_at: string | null
}

export interface AlertStats {
  active: number
  acknowledged: number
  resolved_today: number
  critical: number
  warning: number
  info: number
}

export interface MetricPoint {
  timestamp: string
  rtt_ms: number | null
  packet_loss: number | null
  jitter_ms: number | null
  min_rtt_ms: number | null
  max_rtt_ms: number | null
  is_up: boolean | null
}

export interface MetricResponse {
  device_id: string
  granularity: string
  from_time: string
  to_time: string
  points: MetricPoint[]
}

export interface PaginatedResponse<T> {
  data: T[]
  meta: {
    total: number
    skip: number
    limit: number
  }
}

export interface User {
  id: string
  username: string
  email: string | null
  full_name: string | null
  role: string
  is_active?: boolean
  auth_source?: 'local' | 'ldap' | 'radius' | 'oidc'
  /** Who decides the role: a local account ('local'), the provider's role mapping at every sign-in
   *  ('directory'), or an administrator who set it by hand on a directory account ('manual'). */
  role_source?: 'local' | 'directory' | 'manual'
  /** Directory accounts: the role the provider's mapping gave at the last sign-in (null = not seen yet). */
  directory_role?: string | null
  /** Visibility scope: the user's own tag names. Their role's tags add to these. */
  scope_tags?: string[]
  /** Scope inherited from the role (roles.scope_tags). */
  role_scope_tags?: string[]
  last_login: string | null
  created_at?: string
  updated_at?: string
  must_change_password?: boolean
  mfa_enabled?: boolean
  locked?: boolean
  locked_until?: string | null
  password_changed_at?: string | null
}

/** A role's page limit (roles.page_access): sidebar pages by address and network map ids; null in a field = no limit. */
export interface PageAccess {
  pages: string[] | null
  maps: string[] | null
}

export interface Role {
  id: string
  name: string
  display_name: string
  description: string
  permissions: string[]
  /** Visibility scope every member inherits (any-of tag match); empty = no role-level limit. */
  scope_tags?: string[]
  /** Pages / network maps members are limited to; null = every page the permissions allow. */
  page_access?: PageAccess | null
  is_system: boolean
  user_count: number
  /** Optimistic-concurrency token; send it back as expected_revision on save. */
  revision?: number
  /** True when the role can change other people's access. */
  privileged?: boolean
  created_at?: string | null
  updated_at?: string | null
  updated_by?: string | null
}

export type PermissionRisk = 'standard' | 'sensitive' | 'privileged' | 'critical'

export interface PermissionCatalogPermission {
  id: string
  label: string
  description: string
  risk?: PermissionRisk
  /** Permissions the editor offers to add together with this one. */
  implies?: string[]
}

export interface PermissionCatalogModule {
  module: string
  label: string
  /** Product area for grouping (Network, Systems, Applications, …). */
  area?: string
  permissions: PermissionCatalogPermission[]
}

export interface SubscriptionInfo {
  id: string
  plan: string
  status: string
  started_at: string
  expires_at: string
  max_devices: number
  max_service_checks: number
  max_users: number
  license_key: string | null
  activated_by: string | null
  days_remaining: number
  usage: {
    devices: number
    service_checks: number
    users: number
  }
  features: string[]
}

export interface LoginResponse {
  access_token?: string
  token_type: string
  expires_in: number | null
  user?: User
  /** Set (instead of a token) when the account needs a second factor. */
  mfa_required?: boolean
  challenge?: string | null
}

export type ServiceCheckType = 'http' | 'tcp' | 'tls' | 'icmp' | 'dns'
export type ServiceStatus = 'up' | 'down' | 'degraded' | 'warning' | 'unknown'
export type ServiceLevel = 1 | 2 | 3

export interface ServiceCredential {
  id: string
  name: string
  auth_type: 'basic' | 'bearer' | 'form' | 'ntlm'
  username: string | null
  description: string | null
  has_secret: boolean
  used_by: number
  created_at: string
  updated_at: string | null
}

export interface ServiceWorkflowStep {
  name: string
  url: string
  method: 'GET' | 'POST' | 'HEAD' | 'PUT'
  headers: Record<string, string>
  body: string | null
  expected_statuses: string
  content_match: string | null
  follow_redirects: boolean
}

export interface ServiceCheckGroup {
  id: string
  name: string
  description: string | null
  color: string | null
  check_count: number
  created_at: string
  updated_at: string | null
}

export interface ServiceCheckTemplate {
  id: string
  name: string
  description: string | null
  check_type: ServiceCheckType
  level: ServiceLevel
  config: Record<string, unknown>
  tags: string[]
  default_interval: number
  default_timeout: number
  default_retry_count: number
  default_retry_delay_s: number
  target_url_template: string | null
  target_port_default: number | null
  http_method: string | null
  http_expected_status: number | null
  http_expected_statuses: string | null
  http_content_match: string | null
  http_follow_redirects: boolean | null
  tls_warn_days: number | null
  tls_critical_days: number | null
  created_at: string
  updated_at: string | null
}

export interface ServiceMaintenanceWindow {
  id: string
  scope_type: 'check' | 'group' | 'tag' | 'all'
  scope_check_id: string | null
  scope_group_id: string | null
  scope_tag: string | null
  scope_label: string | null
  starts_at: string
  ends_at: string
  reason: string | null
  active: boolean
  created_at: string
  /** Lifecycle (newer appliances): ending early records ended_at; a window
   *  that never started is cancelled. Records are kept for SLA history. */
  ended_at?: string | null
  ended_by_name?: string | null
  end_reason?: string | null
  cancelled_at?: string | null
  effective_ends_at?: string | null
  state?: 'scheduled' | 'active' | 'ended' | 'cancelled' | 'expired'
  created_by_name?: string | null
}

export interface ServiceCheck {
  id: string
  device_id: string | null
  device_hostname: string | null
  group_id: string | null
  group_name: string | null
  parent_check_id?: string | null
  parent_check_name?: string | null
  name: string
  check_type: ServiceCheckType
  level: ServiceLevel
  config: Record<string, unknown>
  tags: string[]
  retry_count?: number
  retry_delay_s?: number
  down_check_interval?: number
  verification_attempt?: number
  credential_id?: string | null
  credential_name?: string | null
  credential_auth_type?: 'basic' | 'bearer' | 'form' | 'ntlm' | null
  workflow_operator?: 'all' | 'any'
  workflow_steps?: ServiceWorkflowStep[]
  in_maintenance?: boolean
  enabled: boolean
  target_host: string
  target_port: number | null
  target_url: string | null
  http_method: string
  http_expected_status: number
  http_expected_statuses: string | null
  http_content_match: string | null
  http_follow_redirects: boolean
  http_ignore_tls_errors: boolean
  http_allow_insecure_auth: boolean
  tls_warn_days: number
  tls_critical_days: number
  check_interval: number
  timeout: number
  status: ServiceStatus
  last_check_at: string | null
  last_response_ms: number | null
  last_error: string | null
  tls_expiry_date: string | null
  tls_days_remaining: number | null
  tls_issuer: string | null
  tls_subject: string | null
  description: string | null
  created_at: string
  updated_at: string | null
}

export interface ServiceCheckSummary {
  total: number
  up: number
  down: number
  warning: number
  degraded: number
  unknown: number
}

export interface ServiceMetricPoint {
  network_diagnostics?: { ip_version?: string; remote_ip?: string; dns_ms?: number; connect_ms?: number; tls_ms?: number; failure_stage?: string; /** Set when the probe connected to a manual host address instead of using DNS. */ override_host?: string; override_address?: string } | null
  timestamp: string
  response_ms: number | null
  is_up: boolean | null
  status_code: number | null
  tls_days_remaining: number | null
  error_message: string | null
  /** Latest probes only: "central" (this appliance), a sensor's poller id, or "api-test" for a manual probe. */
  source?: string | null
  manual?: boolean
}

export interface ServiceMetricResponse {
  service_check_id: string
  granularity: string
  from_time: string
  to_time: string
  points: ServiceMetricPoint[]
}
