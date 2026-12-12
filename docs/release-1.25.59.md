# ZenPlus 1.25.59

Agent Fleet hides the previous upgrade's success badge while a newer package is available or another version is pending. It continues showing failed updates, active downloads and monitoring profile changes.

Windows agent 1.19.2 checks that core and full package metadata agree before an upgrade. No schema, policy, audit or permission change is required.

## Windows release signing

Run scripts/verify-agent-bundle.ps1 with -Dist pointing to the output of the signed build before packaging. It verifies both EXE and MSI pairs, including the timestamp, trust, publisher and SHA-256. Never publish an unsigned validation build.

For hosted signing on main, configure an Azure federated identity restricted to the main branch of this repository and grant only the Certificate Profile Signer role on the signing profile. Use GitHub secrets ZENPLUS_SIGNING_CLIENT_ID, ZENPLUS_SIGNING_TENANT_ID and ZENPLUS_SIGNING_SUBSCRIPTION_ID. Set ZENPLUS_SIGNING_PROVIDER to azure after configuring the identity. The workflow checks the signing client digest and uses the checked-in Artifact Signing metadata. Run on main with automatic publishing disabled to validate without releasing packages. The main-only identity cannot sign a release tag. Use the verified main-commit packages for controlled distribution. The release event requires a configured PFX signer.

An existing complete PFX pair remains supported. With no provider and no PFX, a nonpublishing push runs Windows input validation only. Production dispatch, release and automatic publication require a signer. Workstation operators run the signed Azure build and the same verification script independently.

## Monitoring

Upgrade the Windows agent to 1.19.2 to receive file changes and process records from their dedicated queues. Backlogged records can arrive after updating. Check the original event time alongside receipt time. A quiet folder or process source reports its status even without new activity.
