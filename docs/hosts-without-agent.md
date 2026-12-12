# Hosts without an agent

NemesIIS response plan, Phase 1 part 4. Servers › Collection Coverage › **Hosts without an agent**
(`/collection-coverage?tab=hosts`, `GET /agent-fleet/hosts-without-agent`, `app.services.hosts_without_agent`,
migrate-225).

Two servers in the NemesIIS report were missing from the server inventory. ZenPlus cannot report on a server it
has never seen, but several sources it already reads see hosts too. This list compares them with the servers
that have an agent and shows what is left: a **review list of possible gaps**.

Nothing is created from the list, no agent is installed and no licence node is consumed.

## Sources

| Source | What is read | Kept out |
| --- | --- | --- |
| Virtual machines | `vm` resources in each enabled virtualisation connector's latest snapshot: VM name, guest host name, guest addresses, guest OS | Powered-off VMs (counted, not listed) |
| Discovery scans | `discovery_results_v2`, newest result per address within 30 days, when `is_server_like` (type `server` or a server OS) | Ignored and failed results; other results (counted) |
| Device Tracker | Endpoints classified as `server` and seen within 7 days; the domain controllers Device Tracker reads | Ignored endpoints |
| ZenPlus inventory | Servers with no agent, or only revoked ones; devices of a `server`-category type that no server row links to | — |

A source with nothing to read is shown as **Not set up**; virtualisation connectors not read for 24 h are **Out of
date** (their last snapshot is still compared). A source above 20,000 rows is compared only on its first rows,
and the list stops at 5,000 hosts; both are said on the page.

Directory computer accounts are not a source: Device Tracker reads sign-in events from domain controllers, not
the directory's list of computer accounts. Reading that list would be a new collector.

## Matching

Each sighting is reduced to **short names** (first DNS label, lower case: `HQ-CRMFE01.corp.example`,
`CORP\HQ-CRMFE01$` and `HQ-CRMFE01 (CRM frontend)` all become `hq-crmfe01`) and **addresses** (loopback,
link-local, multicast and unspecified dropped).

* Sightings sharing a short name are one host. A sighting with no name joins the host that already has its
  address.
* The agent side is every server with an agent that is not revoked (awaiting authorisation counts: the agent is
  installed), by its host name, display name, FQDN, the agent's reported host name, the linked device's name, and
  the server's, agent's and linked device's addresses.

| Finding | When | Listed |
| --- | --- | --- |
| Covered | A short name matches an agent server; or the host has no name and its address matches one | No (counted) |
| Address conflict | The host has a name, matches no agent server by name, and its address belongs to one | Yes, first |
| Not in ZenPlus | Seen only by other sources | Yes |
| In ZenPlus without an agent | One of its sightings is an inventory server or server device | Yes |

Name matching is approximate: two hosts with the same first label in different domains are one host, and a VM
whose name is not its host name is matched by its guest host name only when guest tools report it.

## Reviews

A user with `servers.manage` records that a listed host **needs no agent**: Not a server, An agent cannot be
installed, Monitored without an agent on purpose, Decommissioned, or Other (a note is then required; notes ≤ 500
characters). The review is stored in `agent_gap_reviews` by a key, `name:<short name>` or `ip:<address>`, and
applies to every host with that name or address, now and later. Reviewed hosts sort last and are hidden unless
*Include reviewed* is on; removing the review puts the host back.

Saving and removing a review is audit-logged (`agent_gap.reviewed`, `agent_gap.review_removed`) with
`required=True`: when the audit row cannot be written the change is refused (503).

## Access

Reading needs `servers.view`; reviews need `servers.manage`. The list spans every source, so only users without
a visibility scope (their own or their role's `scope_tags`) may read it or change reviews; scoped users get 403
and the tab says why without asking the server.
