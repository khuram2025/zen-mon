"""Signed, versioned Ubuntu snapshot policies for the standard appliance updater."""
import json
import re
from uuid import UUID

from reference_bridge_profile import verify_scope

PROFILE = "ubuntu-security-snapshot"
STEPS = [{"type": "run_hook", "script": "hooks/ubuntu-snapshot-ota.py", "timeout": 3600}]
ROLLBACK_STEPS = []


class SnapshotProfile:
    PROFILE = PROFILE
    STEPS = STEPS
    ROLLBACK_STEPS = ROLLBACK_STEPS

    def __init__(self, repo, version):
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("Invalid release version")
        self.policy = (repo / "scripts/ubuntu-snapshot-releases" / (version + ".json")).read_bytes()
        p = json.loads(self.policy)
        if (not re.fullmatch(r"\d+\.\d+\.\d+", p["base"])
                or str(UUID(p["enrollment"])) != p["enrollment"]
                or not re.fullmatch(r"\d{8}T\d{6}Z", p["snapshot"])
                or not re.fullmatch(r"[a-f0-9]{64}", p["reporter_sha256"])
                or p["action"] not in ("plan", "apply")
                or (p["action"] == "apply" and not re.fullmatch(r"[a-f0-9]{64}", p.get("plan_sha256", "")))):
            raise ValueError("Invalid snapshot release policy")
        self.VERSION, self.BASE, self.REFERENCE = version, p["base"], p["enrollment"]
        self.changelog = ("[Ubuntu snapshot] Security update check." if p["action"] == "plan"
                          else "[Ubuntu snapshot] Security updates.")
        self.TAG = f"zenplus-{PROFILE}-v{version}"

    def payload(self, repo):
        return {"code/.version": (self.VERSION + "\n").encode(), "hooks/policy.json": self.policy,
                "hooks/reporter.py": (repo / "updater/os_patch_check.py").read_bytes(),
                **{"hooks/" + name: (repo / "scripts" / name).read_bytes()
                   for name in ("ubuntu-snapshot.py", "ubuntu-snapshot-ota.py")}}

    def verify(self, repo, manifest, archive):
        verify_scope(manifest, archive, self.payload(repo), self.TAG, PROFILE, self.VERSION, self.BASE,
                     STEPS, ROLLBACK_STEPS, reference=self.REFERENCE)
