import { useEffect, lazy, Suspense } from 'react'
import { Routes, Route, Navigate, useParams } from 'react-router-dom'
import { useAuth } from '@/stores/auth'
import { AccountGate } from '@/components/security/AccountGate'
import { Layout } from '@/components/Layout'
import { LoginPage } from '@/pages/LoginPage'
import { ModuleTagsPage } from '@/pages/ModuleTagsPage'
import { BaselineDetailPage } from '@/pages/servers/BaselineDetailPage'
import { DashboardPage } from '@/pages/DashboardPage'
import { NetworkSecurityDashboard } from '@/pages/dashboards/NetworkSecurityDashboard'
import { ServerTeamDashboard } from '@/pages/dashboards/ServerTeamDashboard'
import { ApplicationTeamDashboard } from '@/pages/dashboards/ApplicationTeamDashboard'
import { AvailabilityPage } from '@/pages/AvailabilityPage'
import { DevicesPage } from '@/pages/DevicesPage'
import { DeviceDetailPage } from '@/pages/DeviceDetailPage'
import { DeviceInterfacesPage } from '@/pages/DeviceInterfacesPage'
import { LinkUtilizationPage } from '@/pages/LinkUtilizationPage'
import { AlertsPage } from '@/pages/AlertsPage'
import { AlertDetailPage } from '@/pages/AlertDetailPage'
import { AlertRulesPage } from '@/pages/AlertRulesPage'
import { EscalationPage } from '@/pages/escalation/EscalationPage'
import { TrapsPage } from '@/pages/TrapsPage'
import { NetworkEventsPage } from '@/pages/NetworkEventsPage'
import { NcmPage } from '@/pages/NcmPage'
import { NcmDevicePage } from '@/pages/NcmDevicePage'
import { ServicesPage } from '@/pages/ServicesPage'
import { ServiceCheckDetailPage } from '@/pages/ServiceCheckDetail'
import { ServiceIncidentsPage } from '@/pages/ServiceIncidentsPage'
import { ServiceCheckGroupsPage } from '@/pages/ServiceCheckGroupsPage'
import { ServiceMaintenancePage } from '@/pages/ServiceMaintenancePage'
import { ServiceCheckTemplatesPage } from '@/pages/ServiceCheckTemplatesPage'
import { DeviceTemplatesPage } from '@/pages/templates/DeviceTemplatesPage'
import { TemplateDetailPage } from '@/pages/templates/TemplateDetailPage'
import { DeviceGroupsPage } from '@/pages/groups/DeviceGroupsPage'
import { GroupDetailPage } from '@/pages/groups/GroupDetailPage'
import { DependenciesPage } from '@/pages/dependencies/DependenciesPage'
import { DiscoveryLayout } from '@/pages/discovery/DiscoveryLayout'
import { ProfilesPage as DiscoveryProfilesPage } from '@/pages/discovery/ProfilesPage'
import { WizardPage as DiscoveryWizardPage } from '@/pages/discovery/WizardPage'
import { RunPage as DiscoveryRunPage } from '@/pages/discovery/RunPage'
import { ProfileDetailPage as DiscoveryProfileDetailPage } from '@/pages/discovery/ProfileDetailPage'
import { ScheduledPage as DiscoveryScheduledPage } from '@/pages/discovery/ScheduledPage'
import { ReportsPage as DiscoveryReportsPage } from '@/pages/discovery/ReportsPage'
import { ImportsPage as DiscoveryImportsPage } from '@/pages/discovery/ImportsPage'
import { IgnoredPage as DiscoveryIgnoredPage } from '@/pages/discovery/IgnoredPage'
import { CredentialsPage as DiscoveryCredentialsPage } from '@/pages/discovery/CredentialsPage'
import { RulesPage as DiscoveryRulesPage } from '@/pages/discovery/RulesPage'
import { RuleEditorPage as DiscoveryRuleEditorPage } from '@/pages/discovery/RuleEditorPage'
import { RuleRunPage as DiscoveryRuleRunPage } from '@/pages/discovery/RuleRunPage'
import { UdtLayout } from '@/pages/udt/UdtLayout'
import { EndpointSearchPage } from '@/pages/udt/EndpointSearchPage'
import { EndpointDetailPage } from '@/pages/udt/EndpointDetailPage'
import { SwitchPortsPage } from '@/pages/udt/SwitchPortsPage'
import { UserLoginsPage } from '@/pages/udt/UserLoginsPage'
import { WatchListsPage } from '@/pages/udt/WatchListsPage'
import { ProbesPage as NetPathProbesPage } from '@/pages/netpath/ProbesPage'
import { PathDetailPage as NetPathDetailPage } from '@/pages/netpath/PathDetailPage'
import { ClassificationPage as UdtClassificationPage } from '@/pages/udt/ClassificationPage'
import { ActivityPage as UdtActivityPage } from '@/pages/udt/ActivityPage'
import { SettingsPage as UdtSettingsPage } from '@/pages/udt/SettingsPage'
import { ManualMapsEntry } from '@/pages/ManualMapsEntry'
import { MapsOverview } from '@/features/maps/MapsOverview'
import { LegacyReportRedirect } from '@/features/reports/library/LegacyRedirect'
import { SensorsPage } from '@/pages/SensorsPage'
import { SensorDetailPage } from '@/pages/SensorDetailPage'
import { NetflowPage, NetflowDevicePage, NetflowSectionPage } from '@/pages/netflow'
import { ApmLayout } from '@/pages/apm/ApmLayout'
import { ApmSettingsPage } from '@/pages/apm/ApmSettingsPage'
import { TraceExplorerPage } from '@/pages/apm/TraceExplorerPage'
import { TraceWaterfallPage } from '@/pages/apm/TraceWaterfallPage'
import { ApmOverviewPage } from '@/pages/apm/ApmOverviewPage'
import { ServicesPage as ApmServicesPage } from '@/pages/apm/ServicesPage'
import { ServiceDetailPage as ApmServiceDetailPage } from '@/pages/apm/ServiceDetailPage'
import { ServiceMapPage as ApmServiceMapPage } from '@/pages/apm/ServiceMapPage'
import { ErrorsInboxPage } from '@/pages/apm/ErrorsInboxPage'
import { SlosPage } from '@/pages/apm/SlosPage'
import { SloDetailPage } from '@/pages/apm/SloDetailPage'
import { SyntheticsPage } from '@/pages/apm/SyntheticsPage'
import { SyntheticDetailPage } from '@/pages/apm/SyntheticDetailPage'
import { RumPage } from '@/pages/apm/RumPage'
import { UsagePage } from '@/pages/apm/UsagePage'
import { ErrorIssueDetailPage } from '@/pages/apm/ErrorIssueDetailPage'
import { ServersDashboardPage } from '@/pages/servers/ServersDashboardPage'
import { ServerInventoryPage } from '@/pages/servers/ServersPage'
import { VirtualizationPage } from '@/pages/VirtualizationPage'
import { ServerDetailPage } from '@/pages/servers/detail/ServerDetailPage'
import { AgentFleetPage } from '@/pages/servers/AgentFleetPage'
import { CollectionCoveragePage } from '@/pages/servers/CollectionCoveragePage'
import { AgentPoliciesPage } from '@/pages/servers/AgentPoliciesPage'
import { BaselinesPage } from '@/pages/servers/BaselinesPage'
import { NetflowForensicsPage } from '@/pages/netflow'
import { NetflowSavedViewsPage } from '@/pages/netflow'
import { NetflowCapacityPage } from '@/pages/netflow'
import { NetflowAnomaliesPage } from '@/pages/netflow'
import { NetflowHealthPage } from '@/pages/netflow/HealthPage'
import { NetflowSetupPage } from '@/pages/netflow/SetupPage'
import { NetflowSettingsPage } from '@/pages/netflow/SettingsPage'
import { NetflowHostProfilePage } from '@/pages/netflow/HostProfilePage'
import { NetflowAccessGate } from '@/components/netflow/NetflowAccess'
import { InventoryAccessGate } from '@/components/inventory/InventoryAccess'
import { InventoryLayout } from '@/pages/inventory/InventoryLayout'

// The shell (layout, access gate) stays in the main bundle; the eight pages load on first visit, so a role that
// cannot open Inventory never downloads it (review finding RG-09). InventoryLayout owns the Suspense boundary.
const InventoryOverviewPage = lazy(() => import('@/pages/inventory/InventoryOverviewPage').then((m) => ({ default: m.InventoryOverviewPage })))
const InventoryAssetsPage = lazy(() => import('@/pages/inventory/InventoryAssetsPage').then((m) => ({ default: m.InventoryAssetsPage })))
const InventoryOsPage = lazy(() => import('@/pages/inventory/InventoryOsPage').then((m) => ({ default: m.InventoryOsPage })))
const InventorySoftwarePage = lazy(() => import('@/pages/inventory/InventorySoftwarePage').then((m) => ({ default: m.InventorySoftwarePage })))
const InventoryPatchesPage = lazy(() => import('@/pages/inventory/InventoryPatchesPage').then((m) => ({ default: m.InventoryPatchesPage })))
const FleetSearchPage = lazy(() => import('@/pages/servers/FleetSearchPage').then((m) => ({ default: m.FleetSearchPage })))
const InventoryServicesPage = lazy(() => import('@/pages/inventory/InventoryServicesPage').then((m) => ({ default: m.InventoryServicesPage })))
const InventoryProductPage = lazy(() => import('@/pages/inventory/InventoryProductPage').then((m) => ({ default: m.InventoryProductPage })))
const InventoryHardwarePage = lazy(() => import('@/pages/inventory/InventoryHardwarePage').then((m) => ({ default: m.InventoryHardwarePage })))
const InventoryChangesPage = lazy(() => import('@/pages/inventory/InventoryChangesPage').then((m) => ({ default: m.InventoryChangesPage })))
const InventorySettingsPage = lazy(() => import('@/pages/inventory/InventorySettingsPage').then((m) => ({ default: m.InventorySettingsPage })))

const ReportLibrary = lazy(() => import('@/pages/reports/ReportLibrary'))
const SectionReportViewer = lazy(() => import('@/pages/reports/SectionReportViewer'))
const ReportBuilder = lazy(() => import('@/pages/reports/ReportBuilder'))
const ReportSchedulesPage = lazy(() => import('@/pages/reports/SchedulesPage'))

function ReportTabFallback() {
  return <div className="py-10 text-center text-sm text-muted">Loading report…</div>
}
import { ChannelsPage } from '@/pages/ChannelsPage'
import { GatewaysPage } from '@/pages/GatewaysPage'
import { CredentialsPage } from '@/pages/CredentialsPage'
import { SubscriptionPage } from '@/pages/SubscriptionPage'
import { GeneralSettingsPage } from '@/pages/GeneralSettingsPage'
import { NotFoundPage } from '@/pages/NotFoundPage'

function Protected({ children }: { children: React.ReactNode }) {
  const token = useAuth((s) => s.token)
  if (!token) return <Navigate to="/login" replace />
  // Forced password change / required MFA enrolment come before anything else.
  return <AccountGate>{children}</AccountGate>
}

/* Redirect old /settings/:tab to new routes */
const tabRedirects: Record<string, string> = {
  company: '/settings/general',
  channels: '/channels',
  gateways: '/gateways',
  users: '/settings/general?tab=users',
  sensors: '/sensors',
  snmp: '/credentials?tab=snmp',
  subscription: '/subscription',
  // Settings → System status (the tab that was Storage) keeps `storage` as its address.
  'system-status': '/settings/general?tab=storage',
  system: '/settings/general?tab=storage',
}
/** Old /settings/<tab> addresses of tabs that still exist under the same name on Settings → General.
 *  They used to fall through to Company, so a bookmark for Security or a "profile" link opened the wrong tab. */
const GENERAL_TABS = new Set(['monitoring', 'smtp', 'appearance', 'licenses', 'updates', 'storage', 'security', 'mibs', 'support', 'profile'])

function SettingsRedirect() {
  const { tab } = useParams()
  const target = !tab ? '/settings/general'
    : tabRedirects[tab] || (GENERAL_TABS.has(tab) ? `/settings/general?tab=${tab}` : '/settings/general')
  return <Navigate to={target} replace />
}

export default function App() {
  const { token, hydrateUser } = useAuth()

  useEffect(() => {
    if (token) hydrateUser()
  }, [token, hydrateUser])

  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        path="/"
        element={
          <Protected>
            <Layout />
          </Protected>
        }
      >
        <Route index element={<DashboardPage />} />
        <Route path="dashboards/network" element={<NetworkSecurityDashboard />} />
        <Route path="dashboards/servers" element={<ServerTeamDashboard />} />
        <Route path="dashboards/apps" element={<ApplicationTeamDashboard />} />
        <Route path="availability" element={<AvailabilityPage />} />
        <Route path="devices" element={<DevicesPage />} />
        <Route path="devices/tags" element={<ModuleTagsPage key="network" module="network" />} />
        <Route path="devices/:id" element={<DeviceDetailPage />} />
        <Route path="devices/:id/interfaces" element={<DeviceInterfacesPage />} />
        <Route path="link-utilization" element={<LinkUtilizationPage />} />
        <Route path="servers" element={<ServersDashboardPage />} />
        <Route path="servers/tags" element={<ModuleTagsPage key="servers" module="servers" />} />
        <Route path="servers/inventory" element={<ServerInventoryPage />} />
        <Route path="virtualization" element={<VirtualizationPage />} />
        <Route path="servers/:id" element={<ServerDetailPage />} />
        <Route path="server-agents" element={<AgentFleetPage />} />
        <Route path="collection-coverage" element={<CollectionCoveragePage />} />
        <Route path="fleet-search" element={<FleetSearchPage />} />
        <Route path="agent-policies" element={<AgentPoliciesPage />} />
        <Route path="server-baselines" element={<BaselinesPage />} />
        <Route path="server-baselines/:baselineId" element={<BaselineDetailPage />} />
        {/* Inventory & Compliance: one denied state without inventory.view (InventoryAccess.tsx). */}
        <Route element={<InventoryAccessGate />}>
          <Route path="inventory" element={<InventoryLayout />}>
            <Route index element={<InventoryOverviewPage />} />
            <Route path="assets" element={<InventoryAssetsPage />} />
            <Route path="os" element={<InventoryOsPage />} />
            <Route path="software" element={<InventorySoftwarePage />} />
            <Route path="software/:productKey" element={<InventoryProductPage />} />
            <Route path="patches" element={<InventoryPatchesPage />} />
            <Route path="services" element={<InventoryServicesPage />} />
            <Route path="hardware" element={<InventoryHardwarePage />} />
            <Route path="changes" element={<InventoryChangesPage />} />
            <Route path="settings" element={<InventorySettingsPage />} />
          </Route>
        </Route>
        <Route path="services" element={<ServicesPage />} />
        <Route path="services/tags" element={<ModuleTagsPage key="services" module="services" />} />
        <Route path="services/groups" element={<ServiceCheckGroupsPage />} />
        <Route path="services/maintenance" element={<ServiceMaintenancePage />} />
        <Route path="services/templates" element={<ServiceCheckTemplatesPage />} />
        <Route path="services/:id" element={<ServiceCheckDetailPage />} />
        <Route path="services/:id/incidents" element={<ServiceIncidentsPage />} />
        <Route path="discovery" element={<DiscoveryLayout />}>
          <Route index element={<DiscoveryProfilesPage />} />
          <Route path="new" element={<DiscoveryWizardPage />} />
          <Route path="scheduled" element={<DiscoveryScheduledPage />} />
          <Route path="reports" element={<DiscoveryReportsPage />} />
          <Route path="imports" element={<DiscoveryImportsPage />} />
          <Route path="ignored" element={<DiscoveryIgnoredPage />} />
          <Route path="credentials" element={<DiscoveryCredentialsPage />} />
          <Route path="rules" element={<DiscoveryRulesPage />} />
          <Route path="rules/new" element={<DiscoveryRuleEditorPage />} />
          <Route path="rules/run" element={<DiscoveryRuleRunPage />} />
          <Route path="rules/:id" element={<DiscoveryRuleEditorPage />} />
          <Route path="profiles/:id" element={<DiscoveryProfileDetailPage />} />
          <Route path="profiles/:id/edit" element={<DiscoveryWizardPage />} />
          <Route path="runs/:id" element={<DiscoveryRunPage />} />
        </Route>
        <Route path="udt" element={<UdtLayout />}>
          <Route index element={<EndpointSearchPage />} />
          <Route path="ports" element={<SwitchPortsPage />} />
          <Route path="users" element={<UserLoginsPage />} />
          <Route path="classification" element={<UdtClassificationPage />} />
          <Route path="watch-lists" element={<WatchListsPage />} />
          <Route path="activity" element={<UdtActivityPage />} />
          <Route path="settings" element={<UdtSettingsPage />} />
          <Route path="endpoints/:id" element={<EndpointDetailPage />} />
        </Route>
        <Route path="netpath" element={<NetPathProbesPage />} />
        <Route path="netpath/probes/:id" element={<NetPathDetailPage />} />
        <Route path="maps" element={<MapsOverview />} />
        <Route path="maps/manual" element={<ManualMapsEntry />} />
        {/* One access-denied state without netflow.view; empty-scope banner (NetflowAccess.tsx). */}
        <Route element={<NetflowAccessGate />}>
          <Route path="netflow" element={<NetflowPage />} />
          <Route path="netflow/forensics" element={<NetflowForensicsPage />} />
          <Route path="netflow/saved-views" element={<NetflowSavedViewsPage />} />
          <Route path="netflow/capacity" element={<NetflowCapacityPage />} />
          <Route path="netflow/anomalies" element={<NetflowAnomaliesPage />} />
          <Route path="netflow/health" element={<NetflowHealthPage />} />
          <Route path="netflow/setup" element={<NetflowSetupPage />} />
          <Route path="netflow/settings" element={<NetflowSettingsPage />} />
          <Route path="netflow/devices/:ip" element={<NetflowDevicePage />} />
          <Route path="netflow/hosts/:ip" element={<NetflowHostProfilePage />} />
          <Route path="netflow/:section" element={<NetflowSectionPage />} />
        </Route>
        <Route path="mibs" element={<Navigate to="/settings/general?tab=mibs" replace />} />
        <Route path="templates" element={<Navigate to="/device-templates" replace />} />
        <Route path="device-templates" element={<DeviceTemplatesPage />} />
        <Route path="device-templates/:id" element={<TemplateDetailPage />} />
        <Route path="device-groups" element={<DeviceGroupsPage />} />
        <Route path="device-groups/:id" element={<GroupDetailPage />} />
        <Route path="dependencies" element={<DependenciesPage />} />
        <Route path="sensors" element={<SensorsPage />} />
        <Route path="sensors/:id" element={<SensorDetailPage />} />
        <Route path="apm" element={<ApmLayout />}>
          <Route index element={<ApmOverviewPage />} />
          <Route path="services" element={<ApmServicesPage />} />
          <Route path="tags" element={<ModuleTagsPage key="apm" module="apm" />} />
          <Route path="services/:name" element={<ApmServiceDetailPage />} />
          <Route path="service-map" element={<ApmServiceMapPage />} />
          <Route path="slos" element={<SlosPage />} />
          <Route path="slos/:id" element={<SloDetailPage />} />
          <Route path="synthetics" element={<SyntheticsPage />} />
          <Route path="synthetics/:id" element={<SyntheticDetailPage />} />
          <Route path="rum" element={<RumPage />} />
          <Route path="usage" element={<UsagePage />} />
          <Route path="errors" element={<ErrorsInboxPage />} />
          <Route path="errors/:id" element={<ErrorIssueDetailPage />} />
          <Route path="traces" element={<TraceExplorerPage />} />
          <Route path="traces/:traceId" element={<TraceWaterfallPage />} />
          <Route path="settings" element={<ApmSettingsPage />} />
        </Route>
        <Route path="alerts" element={<AlertsPage />} />
        <Route path="alerts/:id" element={<AlertDetailPage />} />
        <Route path="alert-rules" element={<AlertRulesPage />} />
        <Route path="escalation" element={<EscalationPage />} />
        <Route path="traps" element={<TrapsPage />} />
        <Route path="network-events" element={<NetworkEventsPage />} />
        <Route path="ncm" element={<NcmPage />} />
        <Route path="ncm/:deviceId" element={<NcmDevicePage />} />
        <Route path="reports">
          <Route index element={<Suspense fallback={<ReportTabFallback />}><ReportLibrary /></Suspense>} />
          {/* Legacy persona pages open their built-in templates (query string kept). */}
          <Route path="executive" element={<LegacyReportRedirect to="/reports/view/executive_overview" />} />
          <Route path="technical" element={<LegacyReportRedirect to="/reports/view/network_operations" />} />
          <Route path="business" element={<LegacyReportRedirect to="/reports/view/service_owner_sla" />} />
          <Route path="inventory" element={<LegacyReportRedirect to="/reports/view/inventory" />} />
          <Route path="apm" element={<LegacyReportRedirect to="/reports/view/apm_performance" />} />
          <Route path="view/:key" element={<Suspense fallback={<ReportTabFallback />}><SectionReportViewer /></Suspense>} />
          <Route path="builder" element={<Suspense fallback={<ReportTabFallback />}><ReportBuilder /></Suspense>} />
          <Route path="schedules" element={<Suspense fallback={<ReportTabFallback />}><ReportSchedulesPage /></Suspense>} />
        </Route>

        {/* Broken-out settings pages */}
        {/* Users now lives in Settings → Users & Access */}
        <Route path="users" element={<Navigate to="/settings/general?tab=users" replace />} />
        <Route path="channels" element={<ChannelsPage />} />
        <Route path="notifications" element={<Navigate to="/channels" replace />} />
        <Route path="gateways" element={<GatewaysPage />} />
        <Route path="credentials" element={<CredentialsPage />} />
        {/* Backwards-compat redirects so cross-links / bookmarks still work */}
        <Route path="snmp-profiles" element={<Navigate to="/credentials?tab=snmp" replace />} />
        <Route path="windows-credentials" element={<Navigate to="/credentials?tab=windows" replace />} />
        <Route path="subscription" element={<SubscriptionPage />} />
        <Route path="settings/general" element={<GeneralSettingsPage />} />

        {/* Backward-compat redirects */}
        <Route path="settings" element={<SettingsRedirect />} />
        <Route path="settings/:tab" element={<SettingsRedirect />} />

        <Route path="*" element={<NotFoundPage />} />
      </Route>
    </Routes>
  )
}
