# ZenPlus 1.25.37

Updates install on appliances that cannot reach the Ubuntu package mirrors.

- Every update makes sure the OS packages the appliance needs (snmp,
  iputils-ping and, optionally, cloud-image-utils) are installed. It used to
  refresh the Ubuntu package index first, every time; on an appliance behind
  a firewall or proxy that blocks the mirrors that timed out after three
  minutes and the update was rolled back, although every package was already
  installed. The mirrors are now contacted only when a package is missing.
- A missing monitoring package (snmp, iputils-ping) that cannot be installed
  still stops the update before anything changes, with a clear message. The
  optional cloud-image-utils (only used to build remote-sensor images) no
  longer blocks an update.

Includes everything in 1.25.36. No migration. Appliance-only package;
minimum upgrade base 1.24.36; signed Windows agent catalog preserved.
Details: PR #229.
