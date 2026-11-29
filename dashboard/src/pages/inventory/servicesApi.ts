import { api } from '@/lib/api'

/** GET /inventory/services (server_service_catalog.catalog). */
export interface ServiceCatalogRow {
  /** The name in lower case (a per-user family: its template name). */
  key: string
  name: string
  display_name: string | null
  description: string | null
  category: ServiceCategory
  category_label: string
  /** A Windows per-user service family (CDPUserSvc_4f3a1, ...): no rule can name it. */
  per_user: boolean
  platforms: string[]
  servers: number
  running: number
  stopped: number
  other_state: number
  automatic: number
  /** Servers where it starts automatically and is stopped now. */
  auto_stopped: number
  last_seen: string | null
  /** Enabled "Service stopped" rules that name it. */
  rules: number
}

export type ServiceCategory =
  | 'database' | 'web-server' | 'directory' | 'security' | 'backup' | 'monitoring' | 'virtualization'
  | 'messaging' | 'remote-access' | 'network' | 'file-print' | 'update' | 'os-component' | 'other'

export interface ServiceCatalogResponse {
  items: ServiceCatalogRow[]
  total: number
  page: number
  page_size: number
  /** Rows left out because the operating system's own services are hidden (include_os=false). */
  hidden_os: number
  categories: { key: ServiceCategory; label: string; count: number }[]
  servers_reporting: number
  totals: { services: number; stopped_automatic: number; watched: number }
  scope: { restricted: boolean; tags: string[] }
}

export type ServiceState = 'running' | 'stopped' | 'auto_stopped'
export type ServicePlatform = 'windows' | 'linux' | 'other'
export const SERVICE_SORTS = ['name', 'display_name', 'category', 'servers', 'running', 'stopped', 'auto_stopped', 'rules'] as const
export type ServiceSort = typeof SERVICE_SORTS[number]

export interface ServiceCatalogQuery {
  q?: string
  category?: string
  platform?: ServicePlatform | ''
  state?: ServiceState | ''
  include_os?: boolean
  sort: ServiceSort
  order: 'asc' | 'desc'
  page: number
  page_size: number
}

/** GET /inventory/services/servers (server_service_catalog.servers_of). */
export interface ServiceServerRow {
  server_id: string
  server_name: string
  ip_address: string | null
  os_type: string
  os_name: string | null
  service_name: string
  display_name: string | null
  state: string | null
  start_mode: string | null
  pid: number | null
  updated_at: string | null
  state_class: 'running' | 'stopped' | 'other'
  start_class: 'automatic' | 'manual' | 'disabled' | 'other'
}

export interface ServiceServersResponse {
  name: string
  display_name: string | null
  category: ServiceCategory
  items: ServiceServerRow[]
  total: number
  page: number
  page_size: number
}

/** Counts read high to low by default, words A to Z (the API's own default). */
export function defaultOrder(sort: ServiceSort): 'asc' | 'desc' {
  return sort === 'name' || sort === 'display_name' || sort === 'category' ? 'asc' : 'desc'
}

export const servicesKeys = {
  catalog: (params: string) => ['inventory', 'services', params] as const,
  servers: (name: string, state: string) => ['inventory', 'services', 'servers', name, state] as const,
}

export const servicesApi = {
  async catalog(query: ServiceCatalogQuery): Promise<ServiceCatalogResponse> {
    const params: Record<string, string | number | boolean> = {
      sort: query.sort, order: query.order, page: query.page, page_size: query.page_size,
    }
    if (query.q) params.q = query.q
    if (query.category) params.category = query.category
    if (query.platform) params.platform = query.platform
    if (query.state) params.state = query.state
    if (query.include_os) params.include_os = true
    return (await api.get<ServiceCatalogResponse>('/inventory/services', { params })).data
  },
  async servers(name: string, state: ServiceState | '' = ''): Promise<ServiceServersResponse> {
    return (await api.get<ServiceServersResponse>('/inventory/services/servers', {
      params: { name, page_size: 500, ...(state ? { state } : {}) },
    })).data
  },
}
