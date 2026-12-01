# ZenPlus 1.25.35

Groundwork for fleet OS and component updates, and a dashboard security
update. Nothing visible changes in the dashboard.

- Every check-in now reports the appliance's platform versions: Ubuntu
  release, kernel and whether a reboot is pending, the tracked OS packages,
  whether Ubuntu's own automatic updates run, the running PostgreSQL,
  ClickHouse and Docker versions, the ClickHouse image and the Python
  environment (including pinned packages it does not meet). A reading that
  cannot be taken is reported as unknown.
- ClickHouse stays on the image it already runs. Each update records that
  image's exact digest in a root-owned `docker-compose.override.yml`; it never
  downloads, restarts or changes ClickHouse, and leaves an override written by
  hand alone. ClickHouse versions now change only through a dedicated upgrade
  release.
- Python packages install only from the signed package: no download from the
  internet and no source builds during an update. The update first tries the
  install without changing anything and stops, with the reason, if the
  appliance's Python environment does not match the release.

- The dashboard uses react-router 7.18.6, which fixes advisories
  GHSA-2rq8-3rm6-2w8f, GHSA-qhgm-jj2j-75wj and GHSA-mjj8-rxh9-q8f5.

1.25.34 was tagged but never built or published. Includes everything in
1.25.33. No migration. Appliance-only package; minimum upgrade base 1.24.36;
signed Windows agent catalog preserved.
Details: PR #222, PR #224.
