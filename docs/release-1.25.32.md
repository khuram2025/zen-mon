# ZenPlus 1.25.32

Every service on your servers in one list, and alert rules that pick services
from it.

Inventory -> Services
- A new Services tab in Inventory lists every service the servers report
  (Windows services, and systemd services from Linux agents), one row per
  service across all servers.
- Each service is classified from its name: database, web server, directory,
  security, backup, monitoring agent, virtualisation, mail, remote access,
  network, file & print, updates, operating system or other.
- Each row shows on how many servers it runs, how many have it stopped, and
  how many have it stopped although it is set to start automatically.
- Open a service to see the servers behind it, with state, start mode and
  when it was last reported.
- Operating system services are hidden by default; one switch shows them.
- Select services and choose Alert when stopped to create a rule for them.

Choosing services in alert rules
- A Service stopped rule now picks its services from a searchable list of
  what your servers report, with the number of servers and how many have it
  stopped. A name no server reports yet can still be typed.
- One rule can watch several services. It raises one alert per server and
  service, so each stopped service is reported and cleared on its own.
- The same list is used on a server's Alerts tab (showing that server's
  services) and in combined rules (one service per condition).

Notes for the upgrade
- Existing Service stopped rules keep working exactly as before.
- Adding services to a rule never pages twice for an outage already open;
  removing one closes its alert quietly.

Includes everything in 1.25.31. No migration. Appliance-only package;
minimum upgrade base 1.24.36; signed Windows agent catalog preserved.
Details: PR #217.
