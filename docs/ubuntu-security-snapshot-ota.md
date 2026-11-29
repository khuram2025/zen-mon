# Ubuntu security snapshots over Zentryc OTA

An Ubuntu snapshot release authorizes one enrollment to calculate or apply a transaction against a fixed Canonical archive timestamp. The release uses the existing signed OTA installer. Each appliance uses its own dpkg state, architecture, holds and APT preferences. Ordinary check-ins on appliances outside this feature keep their existing reporting behavior.

## Publisher configuration

Install the Ubuntu snapshot URL and view from `integrations/zentryc_ota` into the portal's `ota` package. Include `ubuntu_snapshot.nginx.conf` inside the HTTPS virtual host. Keep the internal location inaccessible from outside. Verify the proxy connects to Canonical with certificate validation and sends no appliance credentials, cookies, client headers or redirects upstream to the appliance. Nginx streams signed archive data without maintaining a full mirror on the publisher disk.

Configure `UBUNTU_SNAPSHOT_ENROLLMENTS` as a mapping from approved UTC snapshot IDs to lists of appliance UUIDs. Configure `UBUNTU_SNAPSHOT_RELEASES` by OTA version with keys `enrollment`, `group` and `snapshot`. An empty mapping disables access. Restrict both the offer and the direct release-download route before publishing. In `download_update`, after authentication and release lookup, run this check:

```python
if release.product == "ota" and (release.changelog or "").startswith("[Ubuntu snapshot] "):
    from ota.ubuntu_snapshot import rollout_allowed
    policy = release.rollout_policies.order_by("-created_at").first()
    if not release.is_published or not rollout_allowed(appliance, release, policy):
        return Response(status=status.HTTP_404_NOT_FOUND)
```

The public client path is `https://zentryc.com/api/v1/ubuntu-snapshots/<UTC snapshot>/`. APT authenticates using its private temporary netrc and checks the Ubuntu archive signature and package hashes. Client firewalls can permit only Zentryc for package acquisition. The publisher needs HTTPS access to Canonical's snapshot service. An upstream outage prevents new acquisitions. This streaming configuration does not provide disconnected publisher operation.

## Release procedure

1. Check that Canonical published signed release and security indexes for the target Ubuntu suite, components and architectures at the chosen timestamp. The tool supports Jammy, Noble and Resolute, requires complete indexes for each configured architecture, and refuses snapshots older than seven days. This first OTA profile qualifies amd64 appliances. Ubuntu Pro/ESM, vendor PPAs and snaps use separate repositories and are outside this Ubuntu archive report.
2. Commit a `scripts/ubuntu-snapshot-releases/<version>.json` policy. Bind its base firmware, enrollment, known reporter SHA-256 and snapshot. Use action `plan` for the first OTA. Build from the clean reviewed tag `zenplus-ubuntu-security-snapshot-v<version>` with `build-release.py build --ubuntu-security-snapshot --skip-agent-artifacts --version <version> --min-version <base>`. The release note is set from the policy action. Verify with `verify-ota-release.py <package> <trusted-public-key> --version <version> --appliance-only`.
3. Offer only to the matching canary with automatic promotion disabled. The planning OTA refreshes only private temporary indexes. It writes a local report and updates the reporter for subsequent check-ins. It does not install Ubuntu packages. Verify the fresh report and review the full local transaction at `/var/lib/zenplus-updater/ubuntu-security-report.json`. The portal reason includes the total and the plan SHA-256. Its existing schema accepts the first 100 affected packages; the complete plan, including dependency versions and archive digests, remains on the appliance.
4. After review, create a **separate** signed `apply` release for that enrollment and its new firmware base. Add `plan_sha256` from the planning OTA. Keep the same snapshot. The appliance calculates the plan again under the package-system lock. A changed hash, missing index, incompatible source, hold, removal, downgrade or unresolved dependency stops installation. APT installs the selected upgrades and needed dependencies and the hook compares the entire dpkg inventory with the approved result. No global APT sources or timers are replaced.
5. Retain the VM recovery point until application health, any required reboot and the next normal check-in have been verified. Watch each database or HA node's maintenance requirements. Pause the one-device offer after acceptance. A later snapshot requires a new reviewed policy and assessment. A changed package database or expired snapshot invalidates the previous clean receipt.
