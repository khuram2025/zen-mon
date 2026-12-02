"""Chunked release upload for the admin API (portal ``ota`` app).

Cloudflare in front of zentryc.com refuses request bodies over 100 MB with
413, so a ZenPlus package that carries a ClickHouse image (about 220 MB) cannot
use the single multipart ``POST admin/releases/create``. These views take the
same package in pieces and finish with the same checks and the same stored
result as ``views_admin.create_release`` (product ``ota``):

    POST admin/releases/uploads                      {"file_name", "size", "sha256"}
        -> {"upload_id", "chunk_size", "chunks", "expires_at"}
    PUT  admin/releases/uploads/<id>/chunks/<n>      raw bytes, header X-Chunk-SHA256
    POST admin/releases/uploads/<id>/complete        {"version", "changelog", "severity", "min_version"}
        -> the create_release response

Each chunk is streamed to disk (never ``request.body``, which Django caps at
DATA_UPLOAD_MAX_MEMORY_SIZE) and checked against its SHA-256; a chunk may be
sent again (retries) and is replaced. ``complete`` concatenates the chunks,
checks the declared size and SHA-256, then validates the package exactly like
create_release (tar.gz with manifest.json, manifest.json.sig present), moves
it to PACKAGE_STORAGE_PATH/update-<version>.zup and creates the unpublished
Release with the same fields, package_url and audit action (plus
``"upload": "chunked"`` in its details). Viewers cannot upload. Sessions live
under PACKAGE_STORAGE_PATH/.uploads and expire after UPLOAD_TTL; expired ones
are removed when a new upload starts.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from django.conf import settings
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from ota.auth import authenticate_admin
from ota.models import Release
from ota.services import log_audit

CHUNK_SIZE = 64 * 1024 * 1024          # well under Cloudflare's 100 MB body limit
MAX_PACKAGE_SIZE = 2 * 1024 ** 3       # nginx allows 2050M on releases/create
UPLOAD_TTL = timedelta(hours=24)
READ_BLOCK = 1024 * 1024
SHA256 = re.compile(r"^[0-9a-f]{64}$")
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
SESSION = "session.json"


def _root() -> Path:
    return Path(settings.PACKAGE_STORAGE_PATH) / ".uploads"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _admin(request):
    admin = authenticate_admin(request)
    if getattr(admin, "role", None) == "viewer":
        return admin, Response({"error": "Viewers cannot upload releases"}, status=status.HTTP_403_FORBIDDEN)
    return admin, None


def _session(upload_id) -> tuple[Path, dict | None]:
    directory = _root() / str(upload_id)
    try:
        meta = json.loads((directory / SESSION).read_text())
    except (OSError, ValueError):
        return directory, None
    if datetime.fromisoformat(meta["expires_at"]) < _now():
        shutil.rmtree(directory, ignore_errors=True)
        return directory, None
    return directory, meta


def _expire_old() -> None:
    root = _root()
    if not root.is_dir():
        return
    for directory in root.iterdir():
        _session(directory.name)  # removes it when expired
        if directory.is_dir() and not (directory / SESSION).exists():
            shutil.rmtree(directory, ignore_errors=True)


@api_view(["POST"])
@parser_classes([JSONParser, FormParser, MultiPartParser])
def start_upload(request):
    """POST /api/v1/admin/releases/uploads — open an upload session."""
    admin, refused = _admin(request)
    if refused:
        return refused
    try:
        size = int(request.data.get("size"))
    except (TypeError, ValueError):
        return Response({"error": "size is required"}, status=status.HTTP_400_BAD_REQUEST)
    digest = str(request.data.get("sha256") or "").lower()
    file_name = os.path.basename(str(request.data.get("file_name") or "package.zup"))[:120]
    if not 0 < size <= MAX_PACKAGE_SIZE:
        return Response({"error": f"size must be between 1 and {MAX_PACKAGE_SIZE} bytes"},
                        status=status.HTTP_400_BAD_REQUEST)
    if not SHA256.match(digest):
        return Response({"error": "sha256 must be 64 hex characters"}, status=status.HTTP_400_BAD_REQUEST)
    _expire_old()
    upload_id = uuid.uuid4()
    directory = _root() / str(upload_id)
    directory.mkdir(parents=True, mode=0o700)
    expires = _now() + UPLOAD_TTL
    chunks = -(-size // CHUNK_SIZE)
    meta = {"admin": admin.email, "file_name": file_name, "size": size, "sha256": digest,
            "chunk_size": CHUNK_SIZE, "chunks": chunks, "expires_at": expires.isoformat()}
    (directory / SESSION).write_text(json.dumps(meta))
    return Response({"upload_id": str(upload_id), "chunk_size": CHUNK_SIZE, "chunks": chunks,
                     "expires_at": expires.isoformat()}, status=status.HTTP_201_CREATED)


@api_view(["PUT"])
def put_chunk(request, upload_id, index):
    """PUT /api/v1/admin/releases/uploads/<id>/chunks/<n> — one piece, raw body."""
    admin, refused = _admin(request)
    if refused:
        return refused
    directory, meta = _session(upload_id)
    if meta is None or meta["admin"] != admin.email:
        return Response({"error": "Upload not found or expired"}, status=status.HTTP_404_NOT_FOUND)
    if not 0 <= index < meta["chunks"]:
        return Response({"error": "chunk index out of range"}, status=status.HTTP_400_BAD_REQUEST)
    expected_size = min(meta["chunk_size"], meta["size"] - index * meta["chunk_size"])
    expected_sha = str(request.headers.get("X-Chunk-SHA256", "")).lower()
    if not SHA256.match(expected_sha):
        return Response({"error": "X-Chunk-SHA256 header is required"}, status=status.HTTP_400_BAD_REQUEST)
    try:
        length = int(request.META.get("CONTENT_LENGTH") or -1)
    except ValueError:
        length = -1
    if length != expected_size:
        return Response({"error": f"chunk {index} must be {expected_size} bytes"},
                        status=status.HTTP_400_BAD_REQUEST)

    # Stream from the WSGI input: request.body would be refused above
    # DATA_UPLOAD_MAX_MEMORY_SIZE and would hold the whole chunk in memory.
    stream = request._request
    digest = hashlib.sha256()
    partial = directory / f"{index:05d}.part"
    received = 0
    with partial.open("wb") as out:
        while received < length:
            block = stream.read(min(READ_BLOCK, length - received))
            if not block:
                break
            received += len(block)
            digest.update(block)
            out.write(block)
    if received != length or digest.hexdigest() != expected_sha:
        partial.unlink(missing_ok=True)
        return Response({"error": f"chunk {index} did not arrive intact"}, status=status.HTTP_400_BAD_REQUEST)
    os.replace(partial, directory / f"{index:05d}.chunk")
    return Response({"chunk": index, "size": received})


@api_view(["POST"])
@parser_classes([JSONParser, FormParser, MultiPartParser])
def complete_upload(request, upload_id):
    """POST /api/v1/admin/releases/uploads/<id>/complete — assemble and create the release."""
    admin, refused = _admin(request)
    if refused:
        return refused
    directory, meta = _session(upload_id)
    if meta is None or meta["admin"] != admin.email:
        return Response({"error": "Upload not found or expired"}, status=status.HTTP_404_NOT_FOUND)

    product = (request.data.get("product") or "ota").lower()
    if product != "ota":
        return Response({"error": "Chunked upload is for ZenPlus (ota) packages; use releases/create"},
                        status=status.HTTP_400_BAD_REQUEST)
    version = request.data.get("version")
    if not version or not VERSION.match(str(version)):
        return Response({"error": "version is required"}, status=status.HTTP_400_BAD_REQUEST)
    if Release.objects.filter(product=product, version=version).exists():
        return Response({"error": f"release {product}:v{version} already exists"},
                        status=status.HTTP_409_CONFLICT)
    missing = [n for n in range(meta["chunks"]) if not (directory / f"{n:05d}.chunk").is_file()]
    if missing:
        return Response({"error": "chunks missing", "missing": missing[:20]}, status=status.HTTP_400_BAD_REQUEST)

    assembled = directory / "package.zup"
    digest = hashlib.sha256()
    size = 0
    with assembled.open("wb") as out:
        for n in range(meta["chunks"]):
            with (directory / f"{n:05d}.chunk").open("rb") as chunk:
                while block := chunk.read(READ_BLOCK):
                    size += len(block)
                    digest.update(block)
                    out.write(block)
    if size != meta["size"] or digest.hexdigest() != meta["sha256"]:
        shutil.rmtree(directory, ignore_errors=True)
        return Response({"error": "Assembled package does not match the declared size and SHA-256"},
                        status=status.HTTP_400_BAD_REQUEST)

    # The same package checks as create_release.
    try:
        with tarfile.open(assembled, mode="r:gz") as tf:
            names = tf.getnames()
            if "./manifest.json" not in names and "manifest.json" not in names:
                return Response({"error": "Package missing manifest.json"}, status=status.HTTP_400_BAD_REQUEST)
            manifest_sig_b64 = ""
            for name in ["./manifest.json.sig", "manifest.json.sig"]:
                try:
                    sig_file = tf.extractfile(name)
                    if sig_file:
                        manifest_sig_b64 = base64.b64encode(sig_file.read()).decode()
                    break
                except KeyError:
                    continue
    except (tarfile.TarError, OSError, EOFError):
        return Response({"error": "Invalid tar.gz file"}, status=status.HTTP_400_BAD_REQUEST)
    if not manifest_sig_b64:
        return Response({"error": "Package missing manifest.json.sig"}, status=status.HTTP_400_BAD_REQUEST)

    changelog = request.data.get("changelog", "")
    severity = request.data.get("severity", "normal")
    min_version = request.data.get("min_version") or None
    storage_dir = settings.PACKAGE_STORAGE_PATH
    os.makedirs(storage_dir, exist_ok=True)
    filepath = os.path.join(storage_dir, f"update-{version}.zup")
    os.chmod(assembled, 0o644)
    os.replace(assembled, filepath)
    shutil.rmtree(directory, ignore_errors=True)

    release = Release.objects.create(
        product=product,
        version=version,
        min_version=min_version,
        changelog=changelog,
        severity=severity,
        package_url="",
        package_size=size,
        package_sha256=meta["sha256"],
        manifest_sig=manifest_sig_b64,
        created_by=admin.email,
    )
    release.package_url = f"{settings.BASE_URL}/api/v1/updates/download/{release.id}"
    release.save(update_fields=["package_url"])
    log_audit(admin.email, "release_created", f"{product}:{version}",
              {"severity": severity, "product": product, "upload": "chunked"})
    return Response({
        "id": str(release.id),
        "product": release.product,
        "version": release.version,
        "package_sha256": meta["sha256"],
        "package_size": size,
    })
