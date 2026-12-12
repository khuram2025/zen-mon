# ZenPlus 1.25.55

Two new investigation tools for Windows servers: a record of process starts, and an on-demand check for files on many servers at once. Both are off or for administrators only by default. This release carries Windows agent 1.17.0 and the Linux agent 1.17.0, which carries the version only.

**Process execution record** (PR #269)
- Windows agents can record each process start, and optionally each exit, from Security 4688/4689 or Sysmon 1/5. A record shows the image, parent, account, SHA-256 and Authenticode status. The record is off by default and turned on per agent policy (`servers.manage`, audit-logged).
- By default a command line is recorded by its shape only: option names, never values. An administrator may turn on masked command lines; the agent hides secrets and unknown values before anything is stored. The appliance stores only text in the agent's grammar. It never searches, logs, exports or forwards command lines, and shows masked lines to administrators only.
- The server page's *Process executions* tab filters by image name, account or SHA-256. Collection Coverage shows the state of each source.
- Records are kept for 14 days by default, adjustable from 1 to 90 days on System status (*Process executions*).

**On-demand file check** (Servers › Collection Coverage › Files, PR #270)
- An administrator asks up to 500 servers (chosen by server, tag or group) whether up to 10 exact local paths exist. Every request is audit-logged. Servers without a usable agent are listed as unavailable, never dropped.
- Each path is reported as *found*, *not found* (a definite answer), *could not check* (access denied, a limit or a read failure) or *unavailable* (older, offline or expired agent). A result shows file or directory, size (zero included), created and modified times, owner, when it was checked, SHA-256 and signature, and SHA-1/MD5 only when they are needed to match indicator hashes. The check never reads file content.
- The agent opens paths only through the guarded walk: local fixed volumes, no links or junctions on the path. It honours its own local allow and deny lists, which the appliance can never change. An answer that arrives after the check expired is unavailable. Answers are stored once and purged with the *Process executions* retention.

Migrations 226–229. See `docs/process-execution-record.md` and `docs/file-check.md`.
