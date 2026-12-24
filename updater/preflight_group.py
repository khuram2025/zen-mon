"""One read-only gate for legacy executors that roll back after any completed step."""
import subprocess
import sys

CHECKS = (("hooks/node-check.py", 90), ("hooks/os-plan.py", 120),
          ("hooks/platform-plan.py", 320), ("code/scripts/ota-snapshot-units.py", 60))
FIRST = {"type": "run_hook", "script": "code/scripts/ota-preflight.py", "timeout": 780}


def run(root):
    for rel, timeout in CHECKS:
        try:
            result = subprocess.run(["/usr/bin/python3", "-I", "-B", str(root / rel)],
                                    capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f"{rel} timed out during preflight", file=sys.stderr)
            return False
        if result.returncode:
            # Older executors keep only the first 500 characters of stderr.
            # Do not relay a traceback, subprocess arguments or environment.
            reason = (result.stderr.strip().splitlines() or ["check failed"])[-1]
            if rel != "hooks/platform-plan.py" or "Command " in reason:
                reason = "check failed, verify prerequisites before retrying"
            print(f"{rel}: {reason[:450]}", file=sys.stderr)
            return False
        if result.stdout:
            print(result.stdout.strip()[:500])
    return True
