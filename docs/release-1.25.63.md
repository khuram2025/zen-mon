# ZenPlus 1.25.63

## Service checks corrections from the 1.25.62 canary

Appliance-only update with no migrations. It corrects three things the 1.25.62 canary showed on the reference appliance.

- **All checks, fleet uptime:** a monitor that is Down now but has no confirmed 24-hour figure is no longer left out of the sentence. The card now says how many down monitors have no 24-hour data yet, instead of "none is down now" next to a Down monitor.
- **Check detail, incident counts:** the summary tiles, the Incidents tab count, the flapping banner, Reading the month and the Uptime tab's window table and insights now count incidents from the appliance's paired incident list, the same list the Incidents tab shows. One outage interrupted by monitoring gaps is one incident, so poor monitoring coverage no longer shows as dozens of incidents, a "flapping" pattern or seconds between incidents. Availability and downtime are unchanged (confirmed basis). When the list is unavailable or longer than 100 incidents, the SLA count is used as before.
- **Flapping banner:** recovery times are shown as durations (for example "32s to 40d 23h") instead of raw minutes.

## Canary checks

On a check whose outages span monitoring gaps, the Overview tiles, the Incidents tab count, the Incidents tab list and the Uptime tab's window table show the same incident counts. All checks names Down monitors that have no 24-hour data. RUM pages are unchanged from 1.25.62.
