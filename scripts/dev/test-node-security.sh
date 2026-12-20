#!/bin/bash
# Run the exact vendor upgrade in an ephemeral, offline Ubuntu container.
set -euo pipefail
cd "$(dirname "$0")/../.."
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
python3 - "$scratch" <<'PY'
from pathlib import Path
import sys
from scripts import node_security
node_security.stage(Path(sys.argv[1]))
PY
cd "$scratch"
curl --retry 3 -fsSL --max-time 180 https://deb.nodesource.com/node_26.x/pool/main/n/nodejs/nodejs_26.15.0-1nodesource1_amd64.deb -o base.deb
echo "5f68232f2f7bd82952211c8f2a7acabf983a8b288a42935eaa201d254e336855  base.deb" | sha256sum -c -
image=$(docker build --quiet - <<'EOF'
FROM ubuntu:24.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends python3 ca-certificates libatomic1 libstdc++6
EOF
)
docker run --rm --network none --mount "type=bind,src=$scratch,dst=/fixture,readonly" -i "$image" bash -se <<'EOF'
set -eu
cd /fixture/hooks
python3 -I node-apply.py
test ! -e /usr/bin/node
dpkg -i /fixture/base.deb
test "$(node --version)" = v26.15.0
dpkg --audit
dpkg --verify nodejs | head -10
apt-get -s --no-download --no-remove --only-upgrade install /fixture/hooks/*.deb
python3 -I node-check.py
test "$(node --version)" = v26.15.0
node -e 'setInterval(()=>{},1000)' &
worker=$!
sleep 1
if python3 -I node-check.py 2>/tmp/idle-error; then exit 1; fi
grep -q 'Stop workloads' /tmp/idle-error
kill "$worker"
wait "$worker" || true
python3 -I node-apply.py
test "$(node --version)" = v26.15.1
python3 -I node-apply.py
test "$(node --version)" = v26.15.1
test -z "$(dpkg --audit)"
EOF
