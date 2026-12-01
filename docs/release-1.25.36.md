# ZenPlus 1.25.36

Clearer SSH key errors in Network Configuration Management.

- A wrong passphrase saved for an encrypted PEM private key (PKCS#8
  "ENCRYPTED PRIVATE KEY" or a traditional RSA/EC key with
  "Proc-Type: 4,ENCRYPTED") is now always reported as a wrong passphrase.
  About one wrong passphrase in 256 used to be reported as a damaged key,
  which asked for the key to be pasted again. OpenSSH-format keys were not
  affected.

Also in the source, not on the appliance: the zentryc.com portal hook that
keeps each appliance's platform component report (deployed separately on the
portal; see docs/fleet-component-updates.md).

Includes everything in 1.25.35. No migration. Appliance-only package;
minimum upgrade base 1.24.36; signed Windows agent catalog preserved.
Details: PR #226, PR #227.
