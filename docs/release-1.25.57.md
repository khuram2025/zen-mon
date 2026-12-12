# ZenPlus 1.25.57

File integrity for Windows servers and IIS sites, alert rules on file changes and program starts, a time-ordered view per server, and forwarding to a SIEM. Every new stream is off until an agent policy, a rule acceptance or an administrator turns it on. This release carries Windows agent 1.19.0. The Linux agent 1.19.0 carries only the version number.

**File integrity** (PR #274)
- Windows agents can watch up to 20 exact folders per agent policy (`servers.manage`, audit-logged). A whole drive, a network share or a device path is never accepted. Each folder must also pass the host's own local file check allow/deny lists, which the appliance cannot change.
- Reported per file: created, modified (with SHA-256 before and after), renamed, deleted and permission changes, plus owner, size and signature. File content is never sent.
- The first scan of a folder records its starting state without reporting anything. A file created and deleted between two 15-second checks is reported as *briefly present*, with no hash.
- The server page's Compliance tab lists the changes. Collection Coverage has a *File integrity* module.
- Retention category *File events* keeps 14 days (1–90).

**IIS sites and the IIS preset**
- With *IIS sites* on, the agent also watches every site folder named in IIS's own configuration, and the configuration folder itself.
- It reads `applicationHost.config` only through the guarded handle (at most 8 MiB, strict XML), and expands only system path variables.
- Sites it leaves out are counted, never listed.
- The *Apply IIS preset* button on an agent policy fills in the form: the web server event role, low-volume security event templates, W3SVC/WAS, the execution record and file integrity with IIS sites. Nothing changes until the policy is saved.

**Alert rules on file changes and program starts**
- *File changed in a watched folder* (`host_file_change`) matches the change type, folder, extensions and names.
- *Program started (execution record)* (`host_process_exec`) matches program names, parent program names and path fragments.
- Both can leave out programs signed by trusted publishers. Agent 1.19.0 now reports the signer of a program it sees start.
- Both follow the Windows event rule lifecycle: servers in maintenance are not judged, and one alert per rule, server and change type or program. Repeats are counted and paged again only after the cooldown; quiet alerts expire.
- The command line is never matched, stored or sent.
- Six recommended rules: web page or script added, web server configuration changed, program added in a watched folder, permissions changed, program started by the IIS worker process, and program started from a temporary or web folder. All stay off until accepted.

**Server timeline** (server page › Timeline)
- One time-ordered list of a server's events, program starts and exits, file changes, restarts, service and software changes, and alerts.
- Each row shows the server's own time, when the appliance received it, and the clock offset of its upload. A large offset is flagged.
- A source that is off, unsupported or unreadable says so; it is never shown as an empty list.
- It reads only, needs `servers.view`, and works only for servers in your scope.

**Events whose text is never searched, shown or forwarded**
- Security 4688/4689/4697/4698/4702, System 7045, Sysmon 1, PowerShell 4103/4104 and Windows PowerShell 400/403/600/800. These carry command lines, scripts, service programs or task definitions.
- Fleet search, the timeline and SIEM forwarding share this one list. These events stay findable by event ID, with their metadata.
- Fleet search now matches Sysmon and PowerShell channels as they are stored.

**SIEM forwarding** (Settings › Security & TLS, administrators only)
- Outbound only, to at most 4 destinations: syslog (RFC 5424, JSON body) over UDP, TCP or TLS, or Splunk HEC.
- TLS is always verified. The HEC token is stored encrypted and never shown again.
- Streams: alerts, file changes, process executions (never the command line) and Windows event rule matches.
- Nothing is sent until a destination is added and enabled. Every change and test send is audit-logged.

Migrations 231–236. See `docs/file-integrity.md`, `docs/process-execution-record.md`, `docs/server-timeline.md` and `docs/siem-forwarding.md`.
