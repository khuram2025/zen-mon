"""Install the components check-in hook into the portal's ``ota`` app.

Run against a staged copy of the portal first, then production:

    python install_checkin_metadata.py <portal>/ota \
        --expected-views-sha256 <sha256 of the reviewed ota/views_appliance.py>

It refuses unless ``views_appliance.py`` is byte-identical to the reviewed
file, the insertion point is unique, and no earlier backup exists. It keeps
the original as ``views_appliance.py.pre-components``, copies
``checkin_metadata.py`` next to it and adds one call just before the
check-in view saves ``appliance.metadata``, passing the raw ``request.data``
(the view's serializer does not declare ``components``). Restart the portal
workers afterwards. ``--dry-run`` prints the change and writes nothing.
"""
import argparse
import difflib
import hashlib
import shutil
import sys
from pathlib import Path

ANCHOR = "    appliance.metadata = meta\n"
# The view's serializer declares no ``components`` field, so its validated
# data never carries the report; the hook reads the raw request body and
# checkin_metadata validates it instead.
REQUIRED = ("def checkin(request):\n",
            "    serializer = CheckinRequestSerializer(data=request.data)\n",
            "    meta = dict(appliance.metadata) if appliance.metadata else {}\n")
HOOK = '''    # Platform component report (ZenPlus 1.25.35+), validated and size-bounded.
    from ota.checkin_metadata import store_components
    store_components(meta, request.data)
'''
MODULE = "checkin_metadata.py"
BACKUP = "views_appliance.py.pre-components"


def patched(text):
    if "store_components(" in text:
        raise SystemExit("The components hook is already installed")
    if text.count(ANCHOR) != 1:
        raise SystemExit("Expected metadata insertion point is missing or ambiguous")
    head = text[:text.index(ANCHOR)]
    for needed in REQUIRED:
        if needed not in head:
            raise SystemExit(f"Check-in view no longer looks as reviewed (missing {needed.strip()!r})")
    return text.replace(ANCHOR, HOOK + ANCHOR, 1)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("ota_dir", type=Path)
    p.add_argument("--expected-views-sha256", required=True)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    views = args.ota_dir / "views_appliance.py"
    raw = views.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.expected_views_sha256.lower():
        raise SystemExit("ota/views_appliance.py changed since review; refusing deployment")
    text = raw.decode().replace("\r\n", "\n")
    new_text = patched(text)
    if args.dry_run:
        sys.stdout.writelines(difflib.unified_diff(text.splitlines(True), new_text.splitlines(True),
                                                   "views_appliance.py", "views_appliance.py"))
        return 0
    backup = views.with_name(BACKUP)
    if backup.exists():
        raise SystemExit("Deployment backup already exists; inspect before rerunning")
    backup.write_bytes(raw)
    shutil.copy2(Path(__file__).with_name(MODULE), args.ota_dir / MODULE)
    views.write_text(new_text)
    print("Installed the components check-in hook; previous views_appliance.py retained as " + BACKUP)
    return 0


if __name__ == "__main__":
    sys.exit(main())
