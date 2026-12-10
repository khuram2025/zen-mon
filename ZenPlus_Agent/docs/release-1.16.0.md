# ZenPlus Agent 1.16.0

Event filter conditions (NemesIIS response plan, Phase 1 part 3;
`docs/event-filter-templates.md`). Windows; Linux carries the version only.

A Windows Event Log filter from the agent policy may now also name:

- a provider (`Provider[@Name=…]` in the query);
- event IDs to leave out (up to 20; not together with event IDs);
- one EventData field that must equal a value;
- message text, matched ignoring case in the rendered message of detailed
  events. Summary counts skip such filters; events that do not match move the
  query's position on and are not sent (counted as `filtered` in the
  collection status).

Capability `event_filter_v2`: the appliance sends filters with conditions only
to agents that announce it. Filters without conditions build exactly the
queries of earlier agents, so event positions (bookmarks) survive the upgrade.
A filter with a message condition keeps its own position.

Provider, field name and value are refused when they contain quotes or control
characters; as before, an invalid filter list is rejected whole and reported as
a collection error.

Includes everything in 1.15.0 (collection status), which was not released on
its own.
