# ZenPlus 1.25.64

## RUM: page loads are counted without a phase split

Appliance-only update with no migrations.

On the RUM Overview, "Where the time goes" counted and timed only page loads whose browser reported a phase split (queued, wait, download, render). Loads that reported a load time without that split showed as "Page loads · 0 navigations" with no time, while Web Vitals showed their Load p75.

- Page loads now counts every final view with a load time, using the same rules as the Web Vitals Load sample (older SDKs without a final marker included), and shows their p75 load time.
- The phase bar and its headline still describe only the loads that carry a phase split. When some loads have none, the panel says how many the phases come from; when none do, it says the loads reported a load time but no phase split.
- API: `GET /api/v1/apm/rum/breakdown` adds `page_loads.loads` and `page_loads.load_p75`. Existing fields are unchanged.

## Canary checks

On the RUM Overview, Page loads shows the navigation count and a load time that match the Web Vitals Load sample count and p75 for the same window.
