import asyncio
import logging
import time

from fastapi import FastAPI
from app.core.route_policy import policy
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.gzip_request import GzipRequestMiddleware
from app.api.v1 import auth, devices, alerts, alert_rules, alert_engine, service_checks, reports, report_runs, report_schedules, discovery, discovery_v2, discovery_rules, users, roles, auth_settings, subscription, system_updates, snmp, snmp_credentials, windows_credentials, audit_logs, netflow, manual_maps, support, traps, ncm, ncm_compliance, host_alert_rules, link_utilization, udt, netpath, tags
from app.api.v1 import settings as settings_api
from app.api.v1 import storage_management as storage_api
from app.api.v1 import system_status as system_status_api
from app.api.v1 import appliance_restart as appliance_restart_api
from app.api.v1 import security_settings as security_api
from app.api.v1.probe_trust import router as probe_trust_router
from app.api.v1.host_overrides import router as host_overrides_router
from app.api.v1.siem_forwarding import router as siem_forwarding_router
from app.api.v1.ssh_terminal import router as ssh_terminal_router
from app.api.v1 import management_access
from app.api.v1 import network_events
from app.api.v1 import virtualization
from app.api.v1 import notification_grouping as notification_grouping_api
from app.api.v1 import alert_storm as alert_storm_api
from app.api.v1 import alert_rule_recommendations as alert_rule_recommendations_api
from app.api.v1 import combined_rules as combined_rules_api
from app.api.v1 import alert_event_expiry as alert_event_expiry_api
from app.api.v1 import escalation_policies as escalation_policies_api
from app.api.v1 import oncall as oncall_api
from app.api.v1 import sensors as sensors_admin_api
from app.api.v1 import sensor_api, monitoring_sites
from app.api.v1 import agents as agents_runtime_api
from app.api.v1 import servers as servers_admin_api
from app.api.v1 import apm as apm_control_api
from app.api.v1 import apm_applications, apm_jvm
from app.api.v1 import apm_agents as apm_agents_api
from app.api.v1 import apm_ingest as apm_ingest_api
from app.api.v1 import apm_traces as apm_traces_api
from app.api.v1 import apm_services as apm_services_api
from app.api.v1 import apm_errors as apm_errors_api
from app.api.v1 import apm_slos as apm_slos_api
from app.api.v1 import apm_synthetics as apm_synthetics_api
from app.api.v1 import apm_usage as apm_usage_api
from app.api.v1 import apm_p3 as apm_p3_api
from app.api.v1 import apm_insights as apm_insights_api
from app.api.websocket import realtime
from app.api.v1 import service_checks_ops
from app.api.v1 import system_time as system_time_api
from app.api.v1 import inventory as inventory_api

settings = get_settings()


class _DynamicRumCORSMiddleware(CORSMiddleware):
    """Leave the browser intake's key-scoped CORS policy to its own route.

    Starlette normally answers every browser preflight inside CORSMiddleware.
    RUM origins are dynamic and belong to individual public ingest keys, so
    only this exact endpoint must reach the route that authenticates the key
    and checks its origin allowlist.  All other APIs retain the global policy.
    """

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") == "http"
            and scope.get("path") == "/api/v1/apm/rum/ingest"
            and scope.get("method") in {"OPTIONS", "POST"}
        ):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


class ServerTimeHeaderMiddleware:
    """Pure ASGI: add `X-Server-Time: <epoch ms>` to every HTTP response.

    Stamped when the response starts, so it reflects the appliance clock at
    the moment the data was produced (streaming responses included)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_time(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                headers.append((b"x-server-time", str(int(time.time() * 1000)).encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_time)


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.APP_NAME,
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
    )

    # Agents compress uploads once the heartbeat advertises accepts_gzip.
    app.add_middleware(GzipRequestMiddleware)

    # Appliance clock on every response (B01): the UI calibrates relative
    # ranges, freshness and countdowns against it instead of the browser clock.
    app.add_middleware(ServerTimeHeaderMiddleware)

    # CORS
    app.add_middleware(
        _DynamicRumCORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Server-Time"],
    )

    # API routes
    app.include_router(auth.router, prefix="/api/v1")
    app.include_router(monitoring_sites.router, prefix="/api/v1", dependencies=[policy("monitoring_sites")])
    app.include_router(devices.router, prefix="/api/v1", dependencies=[policy("devices")])
    app.include_router(devices.maintenance_router, prefix="/api/v1", dependencies=[policy("devices")])
    app.include_router(tags.router, prefix="/api/v1", dependencies=[policy("tags")])
    app.include_router(notification_grouping_api.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(alert_storm_api.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(alert_event_expiry_api.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(escalation_policies_api.router, prefix="/api/v1", dependencies=[policy("escalation")])
    app.include_router(oncall_api.router, prefix="/api/v1", dependencies=[policy("oncall")])
    app.include_router(alerts.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(settings_api.router, prefix="/api/v1", dependencies=[policy("settings", allow_public=True)])
    # Before alert_rules: "/alert-rules/recommended" must not reach "/alert-rules/{rule_id}".
    app.include_router(alert_rule_recommendations_api.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(combined_rules_api.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(alert_rules.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(host_alert_rules.router, prefix="/api/v1", dependencies=[policy("alerts")])
    app.include_router(alert_engine.router, prefix="/api/v1")
    app.include_router(traps.router, prefix="/api/v1", dependencies=[policy("events")])
    app.include_router(network_events.router, prefix="/api/v1", dependencies=[policy("events")])
    app.include_router(virtualization.router, prefix="/api/v1")
    app.include_router(ncm.router, prefix="/api/v1", dependencies=[policy("ncm")])
    app.include_router(ncm.device_router, prefix="/api/v1", dependencies=[policy("ncm")])
    # Fixed /service-checks/{report,bulk,import} paths must precede /{check_id}.
    app.include_router(service_checks_ops.router, prefix="/api/v1", dependencies=[policy("service_checks")])
    app.include_router(ncm_compliance.router, prefix="/api/v1", dependencies=[policy("ncm")])
    app.include_router(ncm_compliance.device_router, prefix="/api/v1", dependencies=[policy("ncm")])
    app.include_router(service_checks.router, prefix="/api/v1", dependencies=[policy("service_checks")])
    app.include_router(service_checks.groups_router, prefix="/api/v1", dependencies=[policy("service_checks")])
    app.include_router(service_checks.maintenance_router, prefix="/api/v1", dependencies=[policy("service_checks")])
    app.include_router(service_checks.templates_router, prefix="/api/v1", dependencies=[policy("service_checks")])
    app.include_router(service_checks.credentials_router, prefix="/api/v1", dependencies=[policy("service_checks")])
    # Run history and delivery settings (/reports/runs, /reports/settings) before the reports router.
    app.include_router(report_runs.router, prefix="/api/v1", dependencies=[policy("reports")])
    app.include_router(reports.router, prefix="/api/v1", dependencies=[policy("reports", allow_public=True)])
    app.include_router(report_schedules.router, prefix="/api/v1", dependencies=[policy("reports")])
    app.include_router(realtime.router, prefix="/api/v1")
    app.include_router(discovery.router, prefix="/api/v1", dependencies=[policy("discovery")])
    app.include_router(discovery_v2.router, prefix="/api/v1", dependencies=[policy("discovery")])
    app.include_router(discovery_rules.router, prefix="/api/v1", dependencies=[policy("discovery")])
    app.include_router(users.router, prefix="/api/v1", dependencies=[policy("access")])
    app.include_router(roles.router, prefix="/api/v1", dependencies=[policy("access")])
    app.include_router(auth_settings.router, prefix="/api/v1")
    app.include_router(subscription.router, prefix="/api/v1")
    app.include_router(system_updates.router, prefix="/api/v1")
    app.include_router(storage_api.router, prefix="/api/v1")
    app.include_router(system_status_api.router, prefix="/api/v1")
    app.include_router(appliance_restart_api.router, prefix="/api/v1")
    app.include_router(security_api.router, prefix="/api/v1")
    app.include_router(probe_trust_router, prefix="/api/v1")
    app.include_router(host_overrides_router, prefix="/api/v1")
    app.include_router(siem_forwarding_router, prefix="/api/v1")
    app.include_router(ssh_terminal_router, prefix="/api/v1")
    app.include_router(management_access.router, prefix="/api/v1")
    app.include_router(support.router, prefix="/api/v1")
    app.include_router(snmp.router, prefix="/api/v1", dependencies=[policy("snmp")])
    from app.api.v1 import device_templates as device_templates_api, device_types as device_types_api
    app.include_router(device_templates_api.router, prefix="/api/v1", dependencies=[policy("snmp")])
    app.include_router(device_types_api.router, prefix="/api/v1", dependencies=[policy("devices")])
    from app.api.v1 import custom_fields as custom_fields_api, device_groups as device_groups_api
    app.include_router(device_groups_api.router, prefix="/api/v1", dependencies=[policy("devices")])
    app.include_router(custom_fields_api.router, prefix="/api/v1", dependencies=[policy("devices")])
    from app.api.v1 import topology_dependencies as topology_dependencies_api
    app.include_router(topology_dependencies_api.router, prefix="/api/v1", dependencies=[policy("devices")])
    app.include_router(snmp_credentials.router, prefix="/api/v1")
    app.include_router(windows_credentials.router, prefix="/api/v1", dependencies=[policy("windows_credentials")])
    app.include_router(audit_logs.router, prefix="/api/v1")
    app.include_router(netflow.router, prefix="/api/v1", dependencies=[policy("netflow")])
    app.include_router(link_utilization.router, prefix="/api/v1", dependencies=[policy("link_utilization")])
    app.include_router(udt.router, prefix="/api/v1", dependencies=[policy("udt")])
    app.include_router(netpath.router, prefix="/api/v1", dependencies=[policy("netpath")])
    app.include_router(manual_maps.router, prefix="/api/v1", dependencies=[policy("maps")])
    app.include_router(sensors_admin_api.router, prefix="/api/v1")
    app.include_router(sensors_admin_api.sites_router, prefix="/api/v1")
    app.include_router(sensor_api.router, prefix="/api/v1")
    from app.api.v1 import collector
    app.include_router(collector.router, prefix="/api/v1")
    from app.services.site_ha import local_node
    from app.api.v1 import high_availability, ha_migration
    app.include_router(ha_migration.router, prefix="/api/v1")
    app.include_router(high_availability.router, prefix="/api/v1")
    app.include_router(agents_runtime_api.router, prefix="/api/v1")
    app.include_router(servers_admin_api.router, prefix="/api/v1", dependencies=[policy("servers")])
    app.include_router(servers_admin_api.policies_router, prefix="/api/v1", dependencies=[policy("servers")])
    app.include_router(servers_admin_api.fleet_router, prefix="/api/v1", dependencies=[policy("servers")])
    app.include_router(servers_admin_api.overview_router, prefix="/api/v1", dependencies=[policy("servers")])
    app.include_router(servers_admin_api.baselines_router, prefix="/api/v1", dependencies=[policy("servers")])
    # Agent APM enrollment/discovery; host route uses the existing agent credential.
    app.include_router(apm_agents_api.router, prefix="/api/v1")
    app.include_router(apm_agents_api.admin_router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM control plane (ingest keys, enrollment tokens) under /api/v1/apm/*
    app.include_router(apm_applications.router, prefix="/api/v1", dependencies=[policy("apm")])
    app.include_router(apm_control_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM trace explorer + waterfall under /api/v1/apm/traces
    app.include_router(apm_traces_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM services RED + service map under /api/v1/apm/services|service-map
    app.include_router(apm_services_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM error tracking / issues under /api/v1/apm/errors
    app.include_router(apm_errors_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM SLOs (CRUD + error-budget status) under /api/v1/apm/slos
    app.include_router(apm_slos_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM synthetic user scenarios under /api/v1/apm/synthetics
    app.include_router(apm_synthetics_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM usage analytics (pages/operations/users) under /api/v1/apm/usage
    app.include_router(apm_usage_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM deep-dive (heatmap, exemplars, facets, deployments, hosts, logs)
    app.include_router(apm_insights_api.router, prefix="/api/v1", dependencies=[policy("apm")])
    # APM OTLP receiver mounted at ROOT so the path is exactly /v1/traces.
    app.include_router(apm_ingest_api.router, dependencies=[policy("apm", allow_public=True)])
    app.include_router(apm_jvm.router)
    app.include_router(apm_p3_api.router, dependencies=[policy("apm", allow_public=True)])

    app.include_router(system_time_api.router, prefix="/api/v1")
    app.include_router(inventory_api.router, prefix="/api/v1", dependencies=[policy("inventory")])

    @app.get("/api/v1/system/health")
    async def health_check():
        return {"status": "ok", "service": "zenplus-api"}

    @app.on_event("startup")
    async def _refuse_placeholder_secrets():
        # Runs first: never serve requests with the published placeholders.
        from app.core import secret_policy
        secret_policy.enforce(get_settings())

    @app.on_event("startup")
    async def _start_loop_watchdog():
        # Logs any stall of this worker's event loop with the blocking stack.
        from app.core.loop_watchdog import LoopWatchdog
        app.state.loop_watchdog = LoopWatchdog(asyncio.get_running_loop())
        app.state.loop_watchdog.start()

    @app.on_event("startup")
    async def _start_background_tasks():
        if local_node():
            # Collection and ingestion run on each node. A separately supervised
            # process owns the background jobs for the entire pair.
            from app.services.site_ha import heartbeat
            await apm_ingest_api.start_batch_writer()
            app.state.ha_loop = asyncio.create_task(heartbeat())
            return
        await _start_jobs()

    async def _start_jobs():
        from app.services.virtualization_service import polling_loop
        app.state.virtualization_poller = asyncio.create_task(polling_loop())
        from app.services import controller_recovery
        # Persist the interruption before any absence-based evaluator starts.
        await controller_recovery.startup(ready=False)
        # Built-in roles: reconcile persisted definitions with the code (versioned).
        try:
            from app.core.database import AsyncSessionLocal as _RoleSession
            from app.services.role_service import reconcile_builtin_roles
            async with _RoleSession() as _db:
                await reconcile_builtin_roles(_db)
        except Exception:
            logging.getLogger(__name__).exception("built-in role reconciliation skipped")
        # Agent/server staleness sweep (online → stale → offline + alerts).
        from app.services.server_health_service import health_sweeper_loop
        app.state.health_sweeper = asyncio.create_task(health_sweeper_loop())
        # Remote probes: online -> degraded -> offline, lifecycle events and
        # one site-level alert instead of a storm of dependent device alerts.
        from app.services.sensor_health_service import (
            sensor_health_sweeper_loop,
            sensor_transition_outbox_loop,
        )
        app.state.sensor_health_sweeper = asyncio.create_task(sensor_health_sweeper_loop())
        app.state.sensor_transition_outbox = asyncio.create_task(sensor_transition_outbox_loop())
        # On-demand network captures: reconcile expired commands and runs that
        # lost their final agent upload.  The loop uses a Postgres advisory
        # lock, so it is safe when every Uvicorn worker starts one.
        from app.services.network_capture_service import capture_sweeper_loop
        app.state.network_capture_sweeper = asyncio.create_task(capture_sweeper_loop())
        # On-demand file checks: expire unanswered servers, drop paths from
        # closed commands, purge by the process_executions retention days.
        from app.services.file_checks import sweeper_loop as file_check_sweeper_loop
        app.state.file_check_sweeper = asyncio.create_task(file_check_sweeper_loop())
        # SIEM forwarding (off by default): sends queued records; the pass
        # lock keeps one sender at a time across workers.
        from app.services.siem_forwarding import sender_loop as siem_sender_loop
        app.state.siem_sender = asyncio.create_task(siem_sender_loop())
        # Discovery: recover restart-stranded runs, then fire due schedules.
        from app.services.discovery_scheduler import discovery_scheduler_loop
        app.state.discovery_scheduler = asyncio.create_task(discovery_scheduler_loop())
        from app.services.discovery_scheduler import discovery_rules_loop
        app.state.discovery_rules = asyncio.create_task(discovery_rules_loop())
        # Software baselines: hourly full re-evaluation clears stale results.
        from app.services.baseline_service import baseline_repair_loop
        app.state.baseline_repair = asyncio.create_task(baseline_repair_loop())
        # Host-metric alert rules: periodic threshold evaluation against ClickHouse.
        from app.services.host_alert_service import host_alert_evaluator_loop
        app.state.host_alert_evaluator = asyncio.create_task(host_alert_evaluator_loop())
        # Network-device (SNMP) alert rules: periodic threshold evaluation against ClickHouse.
        from app.services.network_alert_service import network_alert_evaluator_loop
        app.state.network_alert_evaluator = asyncio.create_task(network_alert_evaluator_loop())
        # Certificate-expiry and response-time rules (service checks, F5 inventory).
        from app.services.service_metric_alert_service import service_metric_alert_evaluator_loop
        app.state.service_metric_alert_evaluator = asyncio.create_task(service_metric_alert_evaluator_loop())
        # Virtualisation rules: host disconnected, datastore usage, platform alarms.
        from app.services.virtualization_alert_service import virtualization_alert_evaluator_loop
        app.state.virtualization_alert_evaluator = asyncio.create_task(virtualization_alert_evaluator_loop())
        # Monitoring gaps: SNMP unanswered while ping answers, agent heartbeats without metrics.
        from app.services.monitoring_gap_alert_service import monitoring_gap_alert_evaluator_loop
        app.state.monitoring_gap_alert_evaluator = asyncio.create_task(monitoring_gap_alert_evaluator_loop())
        # Combined (multi-condition) rules on devices and service checks.
        from app.services.combined_rule_service import combined_rule_evaluator_loop
        app.state.combined_rule_evaluator = asyncio.create_task(combined_rule_evaluator_loop())
        # SLA escalation tiers: page the next on-call level for alerts that stay
        # active and unacknowledged past each level's deadline.
        from app.services.alert_escalation_service import escalation_sweeper_loop
        app.state.alert_escalation_sweeper = asyncio.create_task(escalation_sweeper_loop())
        # Scheduled reports: fire due report schedules (render + email delivery).
        from app.services.report_scheduler import report_scheduler_loop
        app.state.report_scheduler = asyncio.create_task(report_scheduler_loop())
        # APM OTLP fallback receiver: buffered batch writer to ClickHouse apm_spans.
        if not local_node():
            await apm_ingest_api.start_batch_writer()
        # APM service registry: upsert apm_services + denormalise health from RED.
        app.state.apm_service_registry = asyncio.create_task(apm_services_api.apm_service_registry_loop())
        # APM service graph: incremental parent/child rollup so the service map
        # reads a pre-aggregated table instead of self-joining raw spans.
        from app.services.apm_service_graph import apm_service_graph_loop
        app.state.apm_service_graph = asyncio.create_task(apm_service_graph_loop())
        # APM alert rules (apm_* metric keys): periodic RED-rollup evaluation.
        from app.services.apm_alert_service import apm_alert_evaluator_loop
        app.state.apm_alert_evaluator = asyncio.create_task(apm_alert_evaluator_loop())
        # ZenPlus appliance health (appliance_* rules): disk, ClickHouse,
        # backups, updates, licence, clock, failing channels, remote sensors.
        from app.services.appliance_alert_service import appliance_alert_evaluator_loop
        app.state.appliance_alert_evaluator = asyncio.create_task(appliance_alert_evaluator_loop())
        # SLO error-budget burn: multi-window multi-burn-rate evaluation.
        from app.services.apm_slo_service import apm_slo_burn_loop
        app.state.apm_slo_burn = asyncio.create_task(apm_slo_burn_loop())
        # Synthetic user scenarios: advisory-locked runner (one per tick
        # fleet-wide), raises/clears apm_synthetic_down alerts.
        from app.services.apm_synthetic_service import apm_synthetic_runner_loop
        app.state.apm_synthetic_runner = asyncio.create_task(apm_synthetic_runner_loop())
        # Storage: emergency auto-purge on disk pressure + scheduled backups.
        # Advisory-locked, so safe with multiple Uvicorn workers.
        from app.services.storage_service import storage_sweeper_loop
        app.state.storage_sweeper = asyncio.create_task(storage_sweeper_loop())
        # System status: one CPU / memory / load sample a minute, kept 24 h in
        # Redis. Every worker measures; the one that claims the minute writes.
        from app.services.appliance_health import sampler_loop as appliance_health_sampler_loop
        app.state.appliance_health_sampler = asyncio.create_task(appliance_health_sampler_loop())
        # Agent packages: reconcile the DB against the on-disk artifact store so
        # a release that shipped a new MSI is downloadable without a manual
        # publish step.
        app.state.agent_package_sync = asyncio.create_task(_sync_agent_packages_once())
        # NetFlow background loops: rollup healer, detection, TI, health, alerts, exports (each advisory-locked).
        from app.services.netflow_tasks import start_netflow_tasks
        start_netflow_tasks(app)
        # UDT: sessionize/classify/watch/rogue sweep (advisory-locked).
        from app.services.udt_sweeper import udt_sweeper_loop
        app.state.udt_sweeper = asyncio.create_task(udt_sweeper_loop())
        # UDT: event-driven + capacity alert evaluation.
        from app.services.udt_alert_service import udt_alert_evaluator_loop
        app.state.udt_alert_evaluator = asyncio.create_task(udt_alert_evaluator_loop())
        # UDT: agentless AD user-login correlation over WinRM (advisory-locked).
        from app.services.udt_ad_service import udt_ad_poller_loop
        app.state.udt_ad_poller = asyncio.create_task(udt_ad_poller_loop())
        from app.services.udt_gateway_service import udt_gateway_loop
        app.state.udt_gateway_poller = asyncio.create_task(udt_gateway_loop())
        # NetPath: per-hop enrichment (rDNS, ASN, device match) sweeper (advisory-locked).
        from app.services.netpath_enrichment import netpath_enrichment_loop
        app.state.netpath_enrichment = asyncio.create_task(netpath_enrichment_loop())
        # NetPath: path-change / latency / loss / unreachable alert evaluation.
        from app.services.netpath_alert_service import netpath_alert_evaluator_loop
        app.state.netpath_alert_evaluator = asyncio.create_task(netpath_alert_evaluator_loop())
        # Controller-managed children: materialize template-reported APs and
        # switches as child devices (advisory-locked).
        from app.services.managed_device_service import managed_sync_loop
        app.state.managed_device_sync = asyncio.create_task(managed_sync_loop())
        # Device Templates: record built-in updates shipped by a release and
        # re-resolve customised templates whose parent changed (advisory-locked).
        from app.services.device_templates.service import resync_loop as device_template_resync_loop
        app.state.device_template_resync = asyncio.create_task(device_template_resync_loop())
        # Device groups: keep dynamic group members current (advisory-locked, every minute).
        from app.services.device_groups.membership import reconcile_loop as device_group_reconcile_loop
        app.state.device_group_reconcile = asyncio.create_task(device_group_reconcile_loop())
        # Inventory & Compliance: normalise dirty/outdated identity and software rows
        # (every 2 min), and the daily snapshot + retention pass. Both take
        # transaction-scoped advisory locks, so every worker can run them.
        from app.services.inventory_service import inventory_normalize_loop, inventory_snapshot_loop
        app.state.inventory_normalize = asyncio.create_task(inventory_normalize_loop())
        app.state.inventory_snapshot = asyncio.create_task(inventory_snapshot_loop())
        # The Software catalog's whole-estate table is cached per worker process; this keeps it (and the default
        # views on it) fresh before it expires, so no request waits for the scan.
        from app.services.inventory_software_query import catalog_warmer_loop
        app.state.inventory_catalog_warmer = asyncio.create_task(catalog_warmer_loop())
        # Startup work is complete and heartbeat handlers can accept requests.
        await controller_recovery.startup(ready=True)
        app.state.controller_recovery = asyncio.create_task(controller_recovery.recovery_loop())

    async def _sync_agent_packages_once():
        _pkg_logger = logging.getLogger("zenplus.agent_packages")
        from app.api.v1.servers import sync_agent_packages
        from app.core.database import AsyncSessionLocal
        try:
            async with AsyncSessionLocal() as db:
                result = await sync_agent_packages(db)
            if any(result.values()):
                _pkg_logger.info("agent package store reconciled at startup: %s", result)
        except Exception:
            _pkg_logger.exception("agent package sync at startup failed")

    @app.on_event("shutdown")
    async def _stop_background_tasks():
        if getattr(app.state, "ha_loop", None):
            app.state.ha_loop.cancel()
            await asyncio.gather(app.state.ha_loop, return_exceptions=True)
            await apm_ingest_api.stop_batch_writer()
            if watchdog := getattr(app.state, "loop_watchdog", None):
                watchdog.stop()
            return
        watchdog = getattr(app.state, "loop_watchdog", None)
        if watchdog:
            watchdog.stop()
        for attr in ("virtualization_poller", "controller_recovery", "health_sweeper", "sensor_health_sweeper", "sensor_transition_outbox", "network_capture_sweeper", "file_check_sweeper", "siem_sender", "discovery_scheduler", "discovery_rules", "host_alert_evaluator", "network_alert_evaluator", "service_metric_alert_evaluator", "monitoring_gap_alert_evaluator", "combined_rule_evaluator", "virtualization_alert_evaluator", "appliance_alert_evaluator", "report_scheduler", "apm_service_registry", "storage_sweeper", "appliance_health_sampler", "apm_service_graph", "apm_alert_evaluator", "apm_slo_burn", "apm_synthetic_runner", "udt_sweeper", "udt_alert_evaluator", "udt_ad_poller", "udt_gateway_poller", "managed_device_sync", "netpath_enrichment", "netpath_alert_evaluator", "baseline_repair", "inventory_normalize", "inventory_snapshot", "inventory_catalog_warmer", "device_template_resync", "device_group_reconcile"):
            task = getattr(app.state, attr, None)
            if task:
                task.cancel()
        task = getattr(app.state, "virtualization_poller", None)
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await apm_ingest_api.stop_batch_writer()
        try:
            from datetime import datetime, timezone
            from app.core.database import AsyncSessionLocal
            from app.services import controller_recovery as cr
            async with AsyncSessionLocal() as db:
                await cr.transition(db, token=cr.invocation_id(),
                                    now=datetime.now(timezone.utc).timestamp(), planned=True)
        except Exception:
            logging.getLogger(__name__).exception("Could not record graceful monitoring interruption")

    if local_node():
        app.state.start_ha_jobs = _start_jobs
    return app


app = create_app()
