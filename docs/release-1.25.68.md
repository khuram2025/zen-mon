# ZenPlus 1.25.68

## Application readiness and attribution

APM Settings → APM agents shows the next check for a runtime that has no confirmed incoming requests. Readiness requires fresh discovery and heartbeat, an enabled and healthy gateway, a current credential, a mapped runtime and incoming SERVER or CONSUMER spans on its exact worker. For manual setups the observed worker transaction supplies instrumentation evidence. Enabled gateways with zero throughput remain idle. Immediate restarts and IIS pool recycles are opt-in in both the UI and the API.

The agent and server resource IDs, service name and environment must match the discovery entry. The standard process.pid resource attribute must also match exactly one discovered worker. Enable the OpenTelemetry process resource detector. Let it report the current process ID automatically. Workers with no uniquely attributable current spans show shared service telemetry when ambiguous spans are present. Shared counts remain available at the service level. PID reuse and pool recycling may require fresh discovery. A worker ID is a correlation attribute, not an authentication mechanism.

Trace waterfall details expose the environment and available server ID and worker PID. Application lists hide known supporting process names by default. Include supporting processes to inspect them. A custom name that conceals a supporting process may require operator review.

## Health and freshness

Data quality now separates stale agent heartbeat, unhealthy or unknown gateway, export failure, failed instrumentation and missing verified incoming requests. A healthy gateway can have failed instrumentation. Stale agent reports do not establish a current gateway or exporter failure.

Migration 239 adds a separate registry refresh timestamp. The ten-minute registry uses actual incoming span timestamps per service and environment. Rollup buckets can no longer keep a silent application active. Earlier poll-based timestamps remain in the database but are displayed as unverified until the first verified refresh. Data quality also reports the latest incoming event in its 15-minute storage window. Application details distinguish a stored span from a verified incoming transaction.

For tag-restricted accounts, linked server and URL check rows require both the corresponding view permission and matching asset tags. Assigned browser totals remain limited to the explicitly linked application and environment. Raw fleet feeds stay restricted.

## Delivery

Signed appliance-only update. Existing agent packages, tags, mappings and host instrumentation settings remain in place. The update schedules no application restarts. Retain normal upgrade eligibility and failure pause settings.
