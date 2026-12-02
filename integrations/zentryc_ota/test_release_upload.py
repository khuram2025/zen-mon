"""Portal tests for ota/release_upload.py (installed next to it as
ota/test_release_upload.py). Run in the portal test harness:

    python -m django test ota.test_release_upload --settings=<test settings>
"""
import hashlib
import io
import json
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIRequestFactory

from ota import release_upload, views_admin
from ota.models import AuditLog, Release

ADMIN = SimpleNamespace(role="admin", email="releaser@example.test")
OTHER = SimpleNamespace(role="admin", email="other@example.test")
VIEWER = SimpleNamespace(role="viewer", email="viewer@example.test")


def package(*, manifest=True, signature=b"s" * 64, filler=20_000):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        members = {"code/.version": b"9.9.9\n", "code/blob.bin": b"".join(  # incompressible: spans several chunks
            hashlib.sha256(n.to_bytes(4, "big")).digest() for n in range(filler // 32))}
        if manifest:
            members["manifest.json"] = json.dumps({"version": "9.9.9"}).encode()
        if signature is not None:
            members["manifest.json.sig"] = signature
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return data.getvalue()


class ChunkedReleaseUploadTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        override = override_settings(PACKAGE_STORAGE_PATH=self.storage.name, BASE_URL="https://portal.example.test")
        override.enable()
        self.addCleanup(override.disable)
        chunk = patch.object(release_upload, "CHUNK_SIZE", 4096)
        chunk.start()
        self.addCleanup(chunk.stop)
        self.admin = ADMIN
        auth = patch.object(release_upload, "authenticate_admin", side_effect=lambda request: self.admin)
        auth.start()
        self.addCleanup(auth.stop)

    def as_admin(self, admin):
        self.admin = admin

    def start(self, data, **extra):
        body = {"file_name": "update-9.9.9.zup", "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), **extra}
        return release_upload.start_upload(self.factory.post("/u", body, format="json"))

    def put(self, upload_id, index, chunk, sha=None):
        request = self.factory.put("/c", data=chunk, content_type="application/octet-stream",
                                   HTTP_X_CHUNK_SHA256=sha or hashlib.sha256(chunk).hexdigest())
        return release_upload.put_chunk(request, upload_id, index)

    def complete(self, upload_id, version="9.9.9", **extra):
        body = {"version": version, "changelog": "test", "severity": "normal", "min_version": "1.24.36", **extra}
        return release_upload.complete_upload(self.factory.post("/d", body, format="json"), upload_id)

    def upload(self, data, version="9.9.9"):
        started = self.start(data)
        self.assertEqual(started.status_code, 201, started.data)
        if len(data) > 8192:
            self.assertGreaterEqual(started.data["chunks"], 3)
        upload_id, size = started.data["upload_id"], started.data["chunk_size"]
        for n in range(started.data["chunks"]):
            self.assertEqual(self.put(upload_id, n, data[n * size:(n + 1) * size]).status_code, 200)
        return upload_id, self.complete(upload_id, version)

    def test_chunked_upload_stores_exactly_what_create_release_stores(self):
        data = package()
        upload_id, response = self.upload(data, "9.9.9")
        self.assertEqual(response.status_code, 200, response.data)
        with patch.object(views_admin, "authenticate_admin", return_value=ADMIN):
            direct = views_admin.create_release(self.factory.post("/create", {
                "version": "9.9.8", "changelog": "test", "severity": "normal", "min_version": "1.24.36",
                "file": SimpleUploadedFile("update-9.9.8.zup", data)}, format="multipart"))
        self.assertEqual(direct.status_code, 200, direct.data)
        chunked, single = Release.objects.get(version="9.9.9"), Release.objects.get(version="9.9.8")
        for field in ("product", "min_version", "changelog", "severity", "arch", "package_size",
                      "package_sha256", "manifest_sig", "is_published", "created_by"):
            self.assertEqual(getattr(chunked, field), getattr(single, field), field)
        self.assertEqual(chunked.package_url, f"https://portal.example.test/api/v1/updates/download/{chunked.id}")
        self.assertFalse(chunked.is_published)
        stored = Path(self.storage.name) / "update-9.9.9.zup"
        self.assertEqual(stored.read_bytes(), data)
        self.assertEqual(stored.stat().st_mode & 0o777, 0o644)
        self.assertEqual(set(response.data), set(direct.data))
        audit = AuditLog.objects.filter(action="release_created", target="ota:9.9.9").get()
        self.assertEqual(audit.details["upload"], "chunked")
        self.assertFalse((Path(self.storage.name) / ".uploads" / upload_id).exists())

    def test_a_damaged_chunk_is_refused_and_can_be_sent_again(self):
        data = package()
        started = self.start(data)
        upload_id = started.data["upload_id"]
        first = data[:4096]
        self.assertEqual(self.put(upload_id, 0, first, sha="0" * 64).status_code, 400)
        self.assertEqual(self.put(upload_id, 0, first[:-1]).status_code, 400)  # wrong length
        self.assertEqual(self.put(upload_id, 0, first).status_code, 200)
        self.assertEqual(self.put(upload_id, 0, first).status_code, 200)  # a retry replaces it
        self.assertEqual(self.put(upload_id, started.data["chunks"], b"x").status_code, 400)

    def test_complete_refuses_missing_chunks_and_a_wrong_whole_file(self):
        data = package()
        started = self.start(data)
        response = self.complete(started.data["upload_id"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["missing"][:2], [0, 1])

        lie = self.start(data, sha256=hashlib.sha256(b"other").hexdigest())
        size = lie.data["chunk_size"]
        for n in range(lie.data["chunks"]):
            self.put(lie.data["upload_id"], n, data[n * size:(n + 1) * size])
        self.assertEqual(self.complete(lie.data["upload_id"]).status_code, 400)
        self.assertFalse(Release.objects.exists())
        self.assertEqual(self.complete(lie.data["upload_id"]).status_code, 404)  # session removed

    def test_the_package_checks_of_create_release_apply(self):
        for data, error in ((b"not a tarball" * 400, "Invalid tar.gz file"),
                            (package(manifest=False), "Package missing manifest.json"),
                            (package(signature=None), "Package missing manifest.json.sig")):
            _, response = self.upload(data)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data["error"], error)
        self.assertFalse(Release.objects.exists())
        self.assertFalse((Path(self.storage.name) / "update-9.9.9.zup").exists())

    def test_an_existing_version_is_refused(self):
        _, response = self.upload(package())
        self.assertEqual(response.status_code, 200)
        _, again = self.upload(package())
        self.assertEqual(again.status_code, 409)

    def test_viewers_and_other_admins_cannot_use_a_session(self):
        data = package()
        started = self.start(data)
        self.as_admin(OTHER)
        self.assertEqual(self.put(started.data["upload_id"], 0, data[:4096]).status_code, 404)
        self.assertEqual(self.complete(started.data["upload_id"]).status_code, 404)
        self.as_admin(VIEWER)
        self.assertEqual(self.start(data).status_code, 403)

    def test_expired_sessions_are_gone(self):
        data = package()
        started = self.start(data)
        directory = Path(self.storage.name) / ".uploads" / started.data["upload_id"]
        meta = json.loads((directory / "session.json").read_text())
        meta["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (directory / "session.json").write_text(json.dumps(meta))
        self.assertEqual(self.put(started.data["upload_id"], 0, data[:4096]).status_code, 404)
        self.assertFalse(directory.exists())

    def test_only_zenplus_packages_and_sane_sizes(self):
        data = package()
        self.assertEqual(self.start(data, size=0).status_code, 400)
        self.assertEqual(self.start(data, size=release_upload.MAX_PACKAGE_SIZE + 1).status_code, 400)
        self.assertEqual(self.start(data, sha256="xyz").status_code, 400)
        _, response = self.upload(data, version="not-a-version")
        self.assertEqual(response.status_code, 400)
        started = self.start(data)
        self.assertEqual(self.complete(started.data["upload_id"], product="zenai").status_code, 400)

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1024)
    def test_chunks_are_streamed_not_read_into_request_body(self):
        _, response = self.upload(package())
        self.assertEqual(response.status_code, 200, response.data)
