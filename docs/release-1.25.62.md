# ZenPlus 1.25.62

## Redesigned RUM and Service checks pages

This appliance-only update redesigns Applications > RUM and Service checks. It has no migrations and needs no agent or browser SDK changes. Every figure on the new pages comes from the stored data; anything the appliance cannot measure is shown as not available, never as zero.

### Real User Monitoring

- One page header for every tab: collecting status, range buttons (1h to 30d, Custom), a comparison with the previous window, Setup, tab counts and the Application / Environment / View / Browser filters with search.
- Overview: "What needs attention" cards ranked by affected users, Core Web Vitals at p75 with good/fair/poor shares and sample counts (low samples are marked indicative), volume tiles with deltas, traffic and errors by hour, collection health (accepted, rejected, dropped), where the time goes (queued, wait, download, render), views to fix first, top JavaScript errors and the audience.
- Web Vitals, Views, Sessions, Errors, Resources, Actions, Journeys and Geography follow the same layout with summary tiles, quick filters and a detail panel for the selected row.
- API additions (all optional, off by default): error state counts (`counts=1`), session quick filters (`session_filter`), resource kind and failed-only filters plus a summary (`resource_kind`, `failed_only`, `summary=1`), action kinds plus an interaction and long-task summary (`action_kind`, `summary=1`), the client address as a vitals breakdown with attribution coverage, and per-address client figures on Geography. CSV exports keep the list's quick filter.

### Service checks

- All checks: what needs attention, fleet summary (status counts, median and slowest current response time, probe intervals), filter menus and redesigned rows with confirmed-incident daily bars.
- Check detail: Overview, Uptime and SLO, Incidents and alerts, and Configuration tabs following the new layout. Availability still uses confirmed incidents only; monitoring gaps stay unknown.
- API additions: `GET /service-checks/summary` adds `response_median_ms`, `response_sample_count`, `response_slowest` and `check_intervals` (enabled, in-scope monitors with a current non-Down reading); latest probes name where each probe ran (`source`).

## Canary checks

Open every RUM tab and every Service check tab in light and dark mode at Comfortable and NOC wall density. Compare RUM tab counts, vitals and error counts with the previous page for the same window. Confirm Service check list headlines and daily bars match the detail page's confirmed availability, and that saved views, bulk actions, export/import, maintenance and incident notes still work.
