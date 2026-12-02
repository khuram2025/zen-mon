#!/usr/bin/env python3
"""Fetch a ClickHouse server image from Docker Hub by digest, verified, as a
``docker load`` archive for a signed release (docs/clickhouse-upgrade-plan.md).

The build host needs no Docker: the registry API is read directly. Every blob
is checked against its content digest (the manifest against the pinned
manifest digest, the config against the pinned image ID, each layer against
the manifest, and each layer's uncompressed content against the config's
``diff_ids``), so the archive holds exactly the pinned image. The archive is
deterministic (sorted members, zero mtimes) and keeps layers compressed.

    clickhouse_image.py resolve 25.3-alpine        # digests to record in the path file
    clickhouse_image.py fetch --series 25.3 OUT    # archive + target.json for that step

``build-release.py`` calls :func:`build_for_release` for the step whose
``release`` is the version being built.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH_FILE = ROOT / "scripts" / "clickhouse-upgrade-path.json"
REGISTRY = "https://registry-1.docker.io"
AUTH = "https://auth.docker.io/token"
LOCAL_REPOSITORY = "zenplus-local/clickhouse-server"
OUTPUT_DIR = "clickhouse-image"
ARCHIVE = "image.tar"
TARGET = "target.json"
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json",
                  "application/vnd.docker.distribution.manifest.v2+json")
GZIP_LAYERS = ("application/vnd.oci.image.layer.v1.tar+gzip",
               "application/vnd.docker.image.rootfs.diff.tar.gzip")
PLAIN_LAYERS = ("application/vnd.oci.image.layer.v1.tar",
                "application/vnd.docker.image.rootfs.diff.tar")
CHUNK = 1 << 20
ATTEMPTS = 4
RETRY_CODES = {408, 429, 500, 502, 503, 504}


class ImageError(RuntimeError):
    pass


def local_ref(step: dict) -> str:
    """The tag the appliance gives the loaded image; names the exact config."""
    return f"{LOCAL_REPOSITORY}:{step['tag']}-{step['image_id'].split(':', 1)[1][:12]}"


def load_path() -> dict:
    return json.loads(PATH_FILE.read_text())


def step_for(path: dict, *, series: str | None = None, release: str | None = None) -> dict | None:
    for step in path["steps"]:
        if (series and step["series"] == series) or (release and step.get("release") == release):
            return step
    return None


class Registry:
    def __init__(self, repository: str):
        self.repository = repository
        self._token = None

    def _auth(self) -> str:
        if self._token is None:
            url = f"{AUTH}?service=registry.docker.io&scope=repository:{self.repository}:pull"
            with urllib.request.urlopen(url, timeout=30) as response:
                self._token = json.load(response)["token"]
        return self._token

    def open(self, kind: str, ref: str, accept: tuple[str, ...] = ()):
        for attempt in range(1, ATTEMPTS + 1):
            request = urllib.request.Request(f"{REGISTRY}/v2/{self.repository}/{kind}/{ref}")
            # Blobs redirect to a storage host: the registry token must not follow
            # (signed storage URLs refuse a second credential with HTTP 400).
            request.add_unredirected_header("Authorization", f"Bearer {self._auth()}")
            if accept:
                request.add_header("Accept", ", ".join(accept))
            try:
                return urllib.request.urlopen(request, timeout=120)
            except urllib.error.HTTPError as exc:
                if exc.code not in RETRY_CODES or attempt == ATTEMPTS:
                    raise ImageError(f"registry refused {kind}/{ref}: HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt == ATTEMPTS:
                    raise ImageError(f"registry unreachable for {kind}/{ref}: {exc}") from None
            time.sleep(5 * attempt)

    def manifest(self, ref: str) -> tuple[bytes, str]:
        with self.open("manifests", ref, INDEX_TYPES + MANIFEST_TYPES) as response:
            return response.read(), response.headers.get("Content-Type", "").split(";")[0]


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def resolve(tag: str, repository: str) -> dict:
    """The linux/amd64 manifest digest and image ID a tag points at today."""
    registry = Registry(repository)
    body, media = registry.manifest(tag)
    if media in INDEX_TYPES:
        index = json.loads(body)
        chosen = [m for m in index["manifests"]
                  if m.get("platform", {}).get("os") == "linux"
                  and m.get("platform", {}).get("architecture") == "amd64"
                  and not m.get("platform", {}).get("variant")]
        if len(chosen) != 1:
            raise ImageError(f"{tag}: expected one linux/amd64 manifest, found {len(chosen)}")
        digest = chosen[0]["digest"]
        body, media = registry.manifest(digest)
        if _sha(body) != digest:
            raise ImageError(f"{tag}: manifest does not match its digest")
    else:
        digest = _sha(body)
    manifest = json.loads(body)
    return {"tag": tag, "digest": digest, "image_id": manifest["config"]["digest"]}


def _download(registry: Registry, digest: str, dest: Path, *, gzipped: bool) -> tuple[int, str]:
    """Stream one blob to ``dest``; return its size and uncompressed digest."""
    blob = hashlib.sha256()
    plain = hashlib.sha256()
    inflate = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzipped else None
    size = 0
    try:
        size = _stream(registry, digest, dest, blob, plain, inflate)
    except zlib.error as exc:
        dest.unlink(missing_ok=True)
        raise ImageError(f"layer {digest} is not a valid gzip stream: {exc}") from None
    if "sha256:" + blob.hexdigest() != digest:
        dest.unlink(missing_ok=True)
        raise ImageError(f"blob {digest} does not match its digest")
    return size, "sha256:" + plain.hexdigest()


def _stream(registry, digest, dest, blob, plain, inflate) -> int:
    size = 0
    with registry.open("blobs", digest) as response, dest.open("wb") as out:
        while chunk := response.read(CHUNK):
            size += len(chunk)
            blob.update(chunk)
            out.write(chunk)
            if inflate is not None:
                plain.update(inflate.decompress(chunk))
            else:
                plain.update(chunk)
        if inflate is not None:
            plain.update(inflate.flush())
            if not inflate.eof:
                raise ImageError(f"layer {digest} is a truncated gzip stream")
    return size


def fetch(step: dict, repository: str, out_dir: Path, *, from_series: str) -> dict:
    """Write ``image.tar`` and ``target.json`` for ``step`` into ``out_dir``."""
    for key in ("digest", "image_id"):
        if not DIGEST.match(str(step.get(key) or "")):
            raise ImageError(f"step {step['series']}: '{key}' is not pinned to a sha256 digest")
    registry = Registry(repository)
    body, media = registry.manifest(step["digest"])
    if _sha(body) != step["digest"]:
        raise ImageError(f"step {step['series']}: manifest does not match the pinned digest")
    if media not in MANIFEST_TYPES:
        raise ImageError(f"step {step['series']}: pinned digest is not a single-platform image ({media})")
    manifest = json.loads(body)
    if manifest["config"]["digest"] != step["image_id"]:
        raise ImageError(f"step {step['series']}: manifest names config {manifest['config']['digest']}, "
                         f"pinned {step['image_id']}")

    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / ".blobs"
    work.mkdir(exist_ok=True)
    try:
        config_path = work / "config"
        _download(registry, step["image_id"], config_path, gzipped=False)
        config = json.loads(config_path.read_text())
        if config.get("os") != "linux" or config.get("architecture") != "amd64":
            raise ImageError(f"step {step['series']}: image is not linux/amd64")
        diff_ids = config["rootfs"]["diff_ids"]
        if len(diff_ids) != len(manifest["layers"]):
            raise ImageError(f"step {step['series']}: config and manifest disagree on the layer count")

        layers = []
        for layer, diff_id in zip(manifest["layers"], diff_ids):
            if layer["mediaType"] in GZIP_LAYERS:
                gzipped = True
            elif layer["mediaType"] in PLAIN_LAYERS:
                gzipped = False
            else:
                raise ImageError(f"unsupported layer type {layer['mediaType']}")
            path = work / layer["digest"].split(":", 1)[1]
            size, plain = _download(registry, layer["digest"], path, gzipped=gzipped)
            if size != layer["size"]:
                raise ImageError(f"layer {layer['digest']} has {size} bytes, manifest says {layer['size']}")
            if plain != diff_id:
                raise ImageError(f"layer {layer['digest']} content does not match diff_id {diff_id}")
            layers.append((layer["digest"], path))

        ref = local_ref(step)
        archive = out_dir / ARCHIVE
        _write_archive(archive, ref, step["image_id"], config_path, layers)
    finally:
        for path in work.iterdir():
            path.unlink()
        work.rmdir()

    target = {
        "schema_version": 1,
        "series": step["series"],
        "tag": step["tag"],
        "accepts": step["accepts"],
        "from_series": from_series,
        "repository": repository,
        "digest": step["digest"],
        "image_id": step["image_id"],
        "diff_ids": diff_ids,
        "local_ref": ref,
        "archive": ARCHIVE,
        "archive_sha256": _file_sha(archive),
        "archive_size": archive.stat().st_size,
    }
    (out_dir / TARGET).write_text(json.dumps(target, indent=2) + "\n")
    return target


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _write_archive(archive: Path, ref: str, image_id: str, config_path: Path,
                   layers: list[tuple[str, Path]]) -> None:
    """``docker save`` layout: manifest.json, the config, one entry per layer.

    Docker's loader decompresses gzip layers itself and checks each against the
    config's diff_ids, so layers stay compressed here.
    """
    config_name = f"blobs/sha256/{image_id.split(':', 1)[1]}"
    layer_names = [f"blobs/sha256/{digest.split(':', 1)[1]}" for digest, _ in layers]
    load_manifest = json.dumps([{"Config": config_name, "RepoTags": [ref],
                                 "Layers": layer_names}]).encode()

    def info(name: str, size: int, *, directory=False) -> tarfile.TarInfo:
        entry = tarfile.TarInfo(name)
        entry.size = 0 if directory else size
        entry.type = tarfile.DIRTYPE if directory else tarfile.REGTYPE
        entry.mode = 0o755 if directory else 0o644
        entry.mtime = 0
        entry.uid = entry.gid = 0
        entry.uname = entry.gname = "root"
        return entry

    with tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as tar:
        tar.addfile(info("blobs", 0, directory=True))
        tar.addfile(info("blobs/sha256", 0, directory=True))
        members = [(config_name, config_path)] + list(zip(layer_names, (p for _, p in layers)))
        for name, path in sorted(set(members)):
            with path.open("rb") as stream:
                tar.addfile(info(name, path.stat().st_size), stream)
        tar.addfile(info("manifest.json", len(load_manifest)), io.BytesIO(load_manifest))


def build_for_release(version: str, build_dir: Path) -> dict | None:
    """Fetch the image of the path step that ships in ``version``, if any."""
    path = load_path()
    step = step_for(path, release=version)
    if step is None:
        return None
    index = path["steps"].index(step)
    from_series = path["steps"][index - 1]["series"] if index else path["from"]["series"]
    return fetch(step, path["image"], build_dir / OUTPUT_DIR, from_series=from_series)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    resolve_cmd = sub.add_parser("resolve", help="print the digests a tag points at today")
    resolve_cmd.add_argument("tag")
    fetch_cmd = sub.add_parser("fetch", help="write the archive of one path step")
    fetch_cmd.add_argument("--series", required=True)
    fetch_cmd.add_argument("--resolve-tag", action="store_true",
                           help="use the step's tag as it is today (tests; releases use the pinned digests)")
    fetch_cmd.add_argument("out", type=Path)
    args = parser.parse_args()
    path = load_path()
    try:
        if args.command == "resolve":
            print(json.dumps(resolve(args.tag, path["image"]), indent=2))
            return 0
        step = step_for(path, series=args.series)
        if step is None:
            raise ImageError(f"no step {args.series} in {PATH_FILE.name}")
        if args.resolve_tag:
            step = {**step, **resolve(step["tag"], path["image"])}
        index = path["steps"].index(step) if step in path["steps"] else \
            [s["series"] for s in path["steps"]].index(step["series"])
        from_series = path["steps"][index - 1]["series"] if index else path["from"]["series"]
        target = fetch(step, path["image"], args.out, from_series=from_series)
        print(json.dumps({k: target[k] for k in ("series", "local_ref", "archive_size", "archive_sha256")}))
        return 0
    except (ImageError, urllib.error.URLError, OSError, KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
