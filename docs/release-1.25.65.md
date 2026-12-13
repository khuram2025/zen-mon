# ZenPlus 1.25.65

## Application-first real user monitoring

Open Applications → RUM. The index includes non-revoked configured keys even during silence, plus observed applications. Each environment has its own row. The index inspects retained raw events. Use Global Overview for longer rollup trends. Session Explorer and Collection Health keep application, environment and time bounds. Saved investigations live in this browser for this account. Links carry filters, which can include client IPs and pseudonymous IDs. Share them only with authorized colleagues.

Collection drop percentage is SDK drops divided by accepted plus dropped in the same window. Worker counters remain separate. SDK 2.2.0 pairs timing and element error signals one-to-one within 500 ms. Older records remain unchanged. Assets and fetch/XHR have separate failure rates. Possible dead clicks indicate no observed DOM change or navigation after 1.5 s, repeated dead clicks use a five-second window, and error clicks mark a nearby runtime error. These signals do not establish causality.

Use Settings to verify ingestion, releases and correlation. APM managers can map offices by CIDR and set per-application targets. The longest matching prefix wins. Default targets are 99% error-free sessions, 90% of measured views at INP ≤200 ms and 90% completion per selected journey. These are window indicators. Configure alert rules separately with alert management access. For transactions, emit distinct custom actions for entry and success with ZenPlusRUM.addAction and configure their order and time limit in Journeys.

Releases compare versions by first observation within each application and environment. Flags require at least 20 sessions per release and a five percentage point increase in JS error rate, or 20 samples per vital in each version and a 25% rise in p75 LCP or INP. Overlapping deployments and partial windows can affect comparisons. User Explorer needs pseudonymous identifiers. Device Tracker IP matches are provisional. NetFlow links use a one-minute buffer, NetPath values are latest probe observations for matching page hosts. Verify the path and times before drawing conclusions.

## Optional masked click replay

Off by default. Use an enabled browser key with masked privacy, action tracking and a nonzero replay sample percentage, install the updated tag, then call ZenPlusRUM.setReplayConsent(true) only after explicit permission. Revoke with setReplayConsent(false). General consent, Do Not Track and strict privacy override replay. Use data-zp-block or data-zp-mask on excluded regions. Only the click position and up to 24 coarse rectangles on a 16×16 grid are attached to clicks, never a screenshot, DOM recording or input text. Frames inherit session access and raw retention. Playback advances by click. Revocation stops new capture. Data already delivered expires under the existing retention policy.

Signed appliance-only package. No database migration or agent replacement. Existing SDK tags retain their settings. Use the standard signed updater rollback procedure if needed.
