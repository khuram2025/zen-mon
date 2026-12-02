"""integrations/zentryc_ota/install_release_upload.py patches the portal's
ota/urls.py exactly as reviewed. The views themselves are tested in the portal
harness (integrations/zentryc_ota/test_release_upload.py)."""
import hashlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INTEGRATION = ROOT / "integrations" / "zentryc_ota"
URLS = '''from django.urls import include, path

from ota import views_admin, views_appliance
from ota import licensing

urlpatterns = [
    path("admin/releases", views_admin.list_releases, name="admin-releases-list"),
    path("admin/releases/create", views_admin.create_release, name="admin-releases-create"),
    path("admin/releases/<uuid:release_id>", views_admin.get_release, name="admin-release-detail"),
]
'''


def installer():
    spec = importlib.util.spec_from_file_location("install_release_upload", INTEGRATION / "install_release_upload.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def portal(tmp_path, text=URLS):
    ota = tmp_path / "ota"
    ota.mkdir()
    (ota / "urls.py").write_text(text)
    return ota, hashlib.sha256(text.encode()).hexdigest()


def test_installs_routes_after_create_and_keeps_a_backup(tmp_path):
    ota, digest = portal(tmp_path)
    assert installer().main([str(ota), "--expected-urls-sha256", digest]) == 0
    text = (ota / "urls.py").read_text()
    assert "from ota import views_admin, views_appliance\nfrom ota import release_upload\n" in text
    create = text.index('"admin/releases/create"')
    for route in ('"admin/releases/uploads"', '"admin/releases/uploads/<uuid:upload_id>/chunks/<int:index>"',
                  '"admin/releases/uploads/<uuid:upload_id>/complete"'):
        assert text.index(route) > create
    assert text.index("release_upload.complete_upload") < text.index('"admin/releases/<uuid:release_id>"')
    assert (ota / "urls.py.pre-chunked-upload").read_text() == URLS
    for name in ("release_upload.py", "test_release_upload.py"):
        assert (ota / name).read_bytes() == (INTEGRATION / name).read_bytes()
    compile(text, "urls.py", "exec")


@pytest.mark.parametrize("text,digest,message", [
    (URLS, "0" * 64, "changed since review"),
    (URLS.replace('name="admin-releases-create"', 'name="x"'), None, "insertion point"),
    (URLS + "from ota import release_upload\n", None, "already installed"),
])
def test_refuses_anything_but_the_reviewed_file(tmp_path, text, digest, message):
    ota, real = portal(tmp_path, text)
    with pytest.raises(SystemExit, match=message):
        installer().main([str(ota), "--expected-urls-sha256", digest or real])
    assert (ota / "urls.py").read_text() == text and not (ota / "release_upload.py").exists()


def test_dry_run_writes_nothing(tmp_path, capsys):
    ota, digest = portal(tmp_path)
    assert installer().main([str(ota), "--expected-urls-sha256", digest, "--dry-run"]) == 0
    assert "+from ota import release_upload" in capsys.readouterr().out
    assert (ota / "urls.py").read_text() == URLS and not (ota / "urls.py.pre-chunked-upload").exists()


def test_publisher_and_portal_agree_on_routes_and_fields():
    portal_doc = (INTEGRATION / "release_upload.py").read_text()
    builder = (ROOT / "scripts" / "build-release.py").read_text()
    assert '/api/v1/admin/releases/uploads' in builder and "/chunks/" in builder and "/complete" in builder
    assert '"X-Chunk-SHA256"' in builder and 'headers.get("X-Chunk-SHA256"' in portal_doc
    for field in ("version", "changelog", "severity", "min_version"):
        assert f'request.data.get("{field}"' in portal_doc
