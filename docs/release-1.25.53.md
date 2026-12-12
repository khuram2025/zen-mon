# ZenPlus 1.25.53

Pages no longer wait 8–13 seconds for data that is already there. The API answered slowly because each of its two worker processes runs every request and its background tasks on one event loop. Some code paths stopped that loop while they waited for the metrics database, a subprocess or a network probe, so unrelated pages (devices, servers, alerts, services, software) queued behind them.

- Metrics database queries, service check tests (ping, TCP, TLS, DNS), the system health probes and report data reads now wait in worker threads, so other requests keep being answered.
- NetFlow queries have their own thread pools: 8 threads for pages, 4 for background and export work. A query still queued when its time budget runs out is cancelled before it starts.
- A request hands its database connection back while it waits, once its transaction has only read. Before, every signed-in request kept a connection until it finished, so a few slow requests could use up the pool. Writes, locks, session settings, unsaved changes and streams keep their connection as before.
- The Services list's 30-day bars and 24-hour availability read merged runs of probe results (a new run only where probes stop or a result changes) instead of every probe, with the same results. For 14 one-minute checks that is a few thousand rows instead of about 600,000. Requests that arrive while the first read runs share it, and a failed read is retried.
- Alert Rules shows placeholder rows while it loads, instead of briefly saying there are no rules.
- The API log reports an event loop stall of 1 second or more, with the code that caused it, and a thread pool backlog that lasts.

Hotfix built from 1.25.52 (PR #264). No schema change.
