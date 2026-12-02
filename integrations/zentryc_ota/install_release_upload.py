"""Install the chunked release upload into the portal's ``ota`` app.

Run against a staged copy of the portal first, then production:

    python install_release_upload.py <portal>/ota \\
        --expected-urls-sha256 <sha256 of the reviewed ota/urls.py>

It refuses unless ``urls.py`` is byte-identical to the reviewed file, both
insertion points are unique, and no earlier backup exists. It keeps the
original as ``urls.py.pre-chunked-upload``, copies ``release_upload.py`` (and
its tests, ``test_release_upload.py``) next to it, imports the module and adds
three admin routes after ``admin/releases/create``. ``views_admin.py`` is not
changed. Restart the portal workers afterwards. ``--dry-run`` prints the
change and writes nothing.
"""
import argparse
import difflib
import hashlib
import shutil
import sys
from pathlib import Path

IMPORT_ANCHOR = "from ota import views_admin, views_appliance\n"
IMPORT = "from ota import release_upload\n"
ROUTE_ANCHOR = ('    path("admin/releases/create", views_admin.create_release, '
                'name="admin-releases-create"),\n')
ROUTES = '''    # Chunked upload for packages above Cloudflare's 100 MB body limit.
    path("admin/releases/uploads", release_upload.start_upload, name="admin-release-upload-start"),
    path("admin/releases/uploads/<uuid:upload_id>/chunks/<int:index>", release_upload.put_chunk,
         name="admin-release-upload-chunk"),
    path("admin/releases/uploads/<uuid:upload_id>/complete", release_upload.complete_upload,
         name="admin-release-upload-complete"),
'''
FILES = ("release_upload.py", "test_release_upload.py")
BACKUP = "urls.py.pre-chunked-upload"


def patched(text):
    if "release_upload" in text:
        raise SystemExit("The chunked release upload is already installed")
    for anchor in (IMPORT_ANCHOR, ROUTE_ANCHOR):
        if text.count(anchor) != 1:
            raise SystemExit(f"Expected insertion point is missing or ambiguous: {anchor.strip()!r}")
    text = text.replace(IMPORT_ANCHOR, IMPORT_ANCHOR + IMPORT, 1)
    return text.replace(ROUTE_ANCHOR, ROUTE_ANCHOR + ROUTES, 1)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("ota_dir", type=Path)
    p.add_argument("--expected-urls-sha256", required=True)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    urls = args.ota_dir / "urls.py"
    raw = urls.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.expected_urls_sha256.lower():
        raise SystemExit("ota/urls.py changed since review; refusing deployment")
    text = raw.decode().replace("\r\n", "\n")
    new_text = patched(text)
    if args.dry_run:
        sys.stdout.writelines(difflib.unified_diff(text.splitlines(True), new_text.splitlines(True),
                                                   "urls.py", "urls.py"))
        return 0
    backup = urls.with_name(BACKUP)
    if backup.exists():
        raise SystemExit("Deployment backup already exists; inspect before rerunning")
    for name in FILES:
        if (args.ota_dir / name).exists():
            raise SystemExit(f"{name} already exists in the portal; inspect before rerunning")
    backup.write_bytes(raw)
    for name in FILES:
        shutil.copy2(Path(__file__).with_name(name), args.ota_dir / name)
    urls.write_text(new_text)
    print("Installed the chunked release upload; previous urls.py retained as " + BACKUP)
    return 0


if __name__ == "__main__":
    sys.exit(main())
