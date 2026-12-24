"""Verify a ZenPlus OTA archive before public publication."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path, PurePosixPath

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import load_pem_public_key

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from updater.package_trust import INVENTORY_EXCLUDED, INVENTORY_KEY  # noqa: E402


def verify_public_permissions(tar: tarfile.TarFile) -> None:
    """A root-verifiable package must also be readable by service accounts."""
    for member in tar.getmembers():
        if not (member.isfile() or member.isdir()):
            raise RuntimeError(f"unsupported archive entry: {member.name}")
        required = 0o555 if member.isdir() else 0o444
        if member.mode & required != required or member.mode & 0o7022:
            raise RuntimeError(f"unsafe public payload permissions: {member.name}")


def read_member(tar: tarfile.TarFile, name: str) -> bytes:
    member = tar.getmember(name)
    handle = tar.extractfile(member)
    if handle is None:
        raise RuntimeError(f"archive member is not a regular file: {name}")
    return handle.read()


def verify_msi_container(tar: tarfile.TarFile, name: str) -> tarfile.TarInfo:
    """Check the MSI container without assuming a historical compressed size.

    Agent 1.14.2's signed full MSI is 92.8 MB. Compression and bundle changes
    make 100 MB an invalid floor. Exact length and SHA-256 are checked against
    the signed package metadata below; retain the builder's truncation floor
    and reject files that are not Windows Installer compound documents.
    """
    try:
        member = tar.getmember(name)
    except KeyError as exc:
        raise RuntimeError("full offline Windows MSI is missing or truncated") from exc
    if not member.isfile() or member.size < 1_000_000:
        raise RuntimeError("full offline Windows MSI is missing or truncated")
    handle = tar.extractfile(member)
    if handle is None or handle.read(8) != bytes.fromhex("d0cf11e0a1b11ae1"):
        raise RuntimeError("Windows MSI has an invalid compound-document header")
    return member


def verify_sensor_manifests(tar: tarfile.TarFile, public_key) -> int:
    """Nested sensor signatures must use the same release trust as the OTA."""
    names = sorted(member.name for member in tar.getmembers()
                   if member.isfile() and member.name.startswith('sensor-artifacts/')
                   and member.name.endswith('/manifest.json'))
    for name in names:
        data = read_member(tar, name)
        prefix = name.rsplit('/', 1)[0]
        try:
            public_key.verify(read_member(tar, prefix + '/manifest.json.sig'), data)
            metadata = json.loads(data)
        except (InvalidSignature, KeyError, ValueError) as exc:
            raise RuntimeError(f'invalid sensor release signature or manifest: {name}') from exc
        if (not isinstance(metadata, dict) or metadata.get('binary') != 'zenplus-sensor'
                or metadata.get('sha256') != hashlib.sha256(read_member(tar, prefix + '/zenplus-sensor')).hexdigest()):
            raise RuntimeError(f'sensor manifest does not match its binary: {name}')
    return len(names)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("package")
    parser.add_argument("public_key")
    parser.add_argument("--version", required=True)
    payload = parser.add_mutually_exclusive_group(required=True)
    payload.add_argument("--agent-version")
    payload.add_argument(
        "--appliance-only",
        action="store_true",
        help="Require a signed release that deliberately contains no agent installer",
    )
    parser.add_argument(
        "--allow-legacy",
        action="store_true",
        help="Accept a package whose manifest has no signed file inventory (pre-1.23.32 releases)",
    )
    parser.add_argument(
        "--allow-dirty-source",
        action="store_true",
        help="Accept a package built from uncommitted or unknown source (lab builds)",
    )
    parser.add_argument(
        "--required-source-archive",
        help="tar.gz of authoritative changed source files that must match code/ byte-for-byte",
    )
    args = parser.parse_args()

    with tarfile.open(args.package, "r:gz") as tar:
        verify_public_permissions(tar)
        members = {member.name: member for member in tar.getmembers()}
        for member in members.values():
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise RuntimeError(f"unsafe archive path: {member.name}")
            if member.issym() or member.islnk():
                raise RuntimeError(f"archive contains a link: {member.name}")

        manifest_bytes = read_member(tar, "manifest.json")
        signature = read_member(tar, "manifest.json.sig")
        public_key = load_pem_public_key(open(args.public_key, "rb").read())
        public_key.verify(signature, manifest_bytes)
        manifest = json.loads(manifest_bytes)
        if "dashboard-dist.tar.gz" in members:
            with tarfile.open(fileobj=io.BytesIO(read_member(tar, "dashboard-dist.tar.gz"))) as dashboard:
                verify_public_permissions(dashboard)

        if manifest.get("version") != args.version:
            raise RuntimeError("manifest version mismatch")

        inventory = manifest.get(INVENTORY_KEY)
        if inventory is None:
            if not args.allow_legacy:
                raise RuntimeError(
                    "manifest has no signed file inventory (payload_files); the signature "
                    "would not cover the payload")
        else:
            file_names = {name for name, member in members.items() if member.isfile()}
            if file_names - INVENTORY_EXCLUDED != set(inventory):
                extra = sorted(file_names - INVENTORY_EXCLUDED - set(inventory))
                missing = sorted(set(inventory) - file_names)
                raise RuntimeError(
                    f"signed file inventory does not match the archive "
                    f"(extra: {extra[:3]}, missing: {missing[:3]})")
            for name, expected in inventory.items():
                if hashlib.sha256(read_member(tar, name)).hexdigest() != expected:
                    raise RuntimeError(f"file differs from the signed inventory: {name}")
        sensors_verified = verify_sensor_manifests(tar, public_key)
        source = manifest.get("source") or {}
        if not args.allow_dirty_source and (
                source.get("dirty") is not False or not source.get("commit")):
            raise RuntimeError(
                "manifest does not record a clean, committed source (source.dirty / "
                "source.commit); build from a clean checkout or pass --allow-dirty-source")
        if manifest.get("release_profile") == "zenplus-os-patch-reporter":
            import os_report_component as component
            if not args.appliance_only or args.required_source_archive or len(tar.getmembers()) != len(members):
                raise RuntimeError("Unexpected reporting component verification scope")
            component.validate(manifest)
            checked = {*manifest[INVENTORY_KEY], "manifest.json"}
            expected = {f"{hashlib.sha256(read_member(tar, n)).hexdigest()}  {n}" for n in checked}
            if set(read_member(tar, "checksums.sha256").decode().splitlines()) != expected:
                raise RuntimeError("Reporting component checksum list mismatch")
            print(json.dumps({"component": component.PROFILE, "version": component.VERSION,
                              "signature": "valid", "supported_firmware": [component.BASE]}))
            return
        installed_version = read_member(tar, "code/.version").decode().splitlines()[0]
        if installed_version != args.version:
            raise RuntimeError("code/.version does not match release version")
        if manifest.get("release_profile") in ("reference-os-report-bridge", "reference-os-patch-reporter", "lab-os8-snapshot-patch", "ubuntu-security-snapshot"):
            if manifest["release_profile"] == "ubuntu-security-snapshot":
                from ubuntu_snapshot_profile import SnapshotProfile
                bridge = SnapshotProfile(Path(__file__).resolve().parents[1], args.version)
            elif manifest["release_profile"] == "lab-os8-snapshot-patch":
                import lab_os8_profile as bridge
            elif manifest["release_profile"] == "reference-os-patch-reporter":
                import reference_reporter_profile as bridge
            else:
                import reference_bridge_profile as bridge
            if not args.appliance_only or args.required_source_archive:
                raise RuntimeError("Reference bridge requires appliance-only verification")
            bridge.verify(Path(__file__).resolve().parents[1], manifest, tar)
            print(json.dumps({"version": bridge.VERSION, "signature": "valid",
                              "profile": bridge.PROFILE, "target_enrollment": bridge.REFERENCE}))
            return
        if manifest.get("release_profile") == "os-patch-report-only":
            import os_patch_release
            if not args.appliance_only or inventory is None or args.required_source_archive:
                raise RuntimeError("Reporting-only verification requires the exact scoped payload")
            os_patch_release.verify(Path(__file__).resolve().parents[1], manifest, tar)
            print(json.dumps({"version": args.version, "signature": "valid",
                              "release_scope": os_patch_release.PROFILE,
                              "source_commit": source["commit"], "payload_files": len(inventory)}))
            return
        if tuple(map(int, args.version.split('.'))) >= (1, 23, 32):
            # zenplus-cli and zenplus-apply-network.sh were retired (ZP-07); the
            # signed inventory lists them as managed files so upgrades remove them.
            for helper in ('zenplus-management', 'zenplus-apply-ntp.sh'):
                if f'code/bin/{helper}' not in members:
                    raise RuntimeError(f'required management CLI/helper missing: {helper}')

        if ("code/scripts/offline_wheels.py" in members and "requirements.txt" in members
                and b"OFFLINE_LINES" in read_member(tar, "code/scripts/offline_wheels.py")):
            requirement_options = read_member(tar, "requirements.txt").decode().splitlines()
            if "--no-index" not in requirement_options or "--only-binary :all:" not in requirement_options:
                raise RuntimeError("packaged requirements.txt must install offline from wheels only")
        steps = manifest.get("steps", [])
        if not steps or steps[0].get("script") != "code/scripts/ota-preflight.py":
            raise RuntimeError("required version preflight must be the first update step")
        from scripts import node_security, platform_release
        if args.version == platform_release.VERSION:
            steps = platform_release.checked_steps(steps, inventory)
            manifest = dict(manifest, steps=steps)
        if tuple(map(int, args.version.split('.'))) >= tuple(map(int, node_security.RELEASE.split('.'))):
            node_security.verify_release(steps, inventory)
        from scripts import unified_release
        if tuple(map(int, args.version.split('.'))) >= unified_release.RELEASE:
            unified_release.verify_release(manifest, inventory)
        if args.version == platform_release.VERSION:
            platform_release.verify(manifest, inventory)
        schema_indices = [i for i, step in enumerate(steps)
                          if step.get("script") == "code/scripts/sync-schema.py"]
        start_indices = [i for i, step in enumerate(steps) if step.get("type") == "start_services"]
        if not schema_indices or not start_indices or schema_indices[-1] >= start_indices[0]:
            raise RuntimeError("full schema gate must precede service restart")
        lock_lines = read_member(tar, "code/scripts/migrations.lock").decode().splitlines()
        locked = set()
        for line in lock_lines:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            expected, name = line.split()
            actual = hashlib.sha256(read_member(tar, "code/scripts/" + name)).hexdigest()
            if actual != expected:
                raise RuntimeError("locked migration missing or changed: " + name)
            locked.add(name)
        shipped = {PurePosixPath(name).name for name in members
                   if name.startswith("code/scripts/migrate-") and name.endswith(".sql")}
        if shipped != locked:
            raise RuntimeError("migration inventory differs from the append-only ledger")

        checksum_lines = read_member(tar, "checksums.sha256").decode().splitlines()
        verified = 0
        for line in checksum_lines:
            expected, name = line.split(None, 1)
            name = name.strip()
            actual = hashlib.sha256(read_member(tar, name)).hexdigest()
            if actual != expected:
                raise RuntimeError(f"checksum mismatch: {name}")
            verified += 1

        forbidden = []
        for name in members:
            lowered = name.lower()
            base = PurePosixPath(lowered).name
            if base in {".env", "agent.conf", "subscription.json"} or base.endswith((".key", ".pem")):
                forbidden.append(name)
        if forbidden:
            raise RuntimeError(f"secret-bearing files found: {forbidden}")

        packages = manifest.get("agent_packages") or []
        agent_members = [name for name in members if name.startswith("agent-artifacts/")]
        agent_steps = [
            step for step in manifest.get("steps", [])
            if str(step.get("source", "")).startswith("agent-artifacts/")
        ]
        if args.appliance_only:
            if manifest.get("agent_artifacts_included") is not False:
                raise RuntimeError("manifest does not declare appliance-only release scope")
            if packages or agent_members or agent_steps:
                raise RuntimeError("appliance-only release unexpectedly contains agent artifacts")
            msi_name = None
            msi = None
            msi_hash = None
            expected_dest = None
        else:
            if manifest.get("agent_artifacts_included") is False:
                raise RuntimeError("manifest declares appliance-only scope but an agent was required")
            msi_name = f"zenplus-agent-{args.agent_version}.msi"
            msi_path = f"agent-artifacts/windows/{msi_name}"
            msi = verify_msi_container(tar, msi_path)
            package = next(
                (item for item in packages if item.get("file_name") == msi_name),
                None,
            )
            if not package or package.get("version") != args.agent_version:
                raise RuntimeError("agent package metadata is missing or stale")
            msi_hash = hashlib.sha256(read_member(tar, msi_path)).hexdigest()
            if msi_hash != package.get("sha256") or msi.size != package.get("file_size"):
                raise RuntimeError("agent MSI metadata does not match its bytes")
            expected_dest = f"/opt/zenplus/artifacts/agents/windows/{msi_name}"
            install_step = next(
                (
                    step for step in manifest.get("steps", [])
                    if step.get("source") == msi_path and step.get("dest") == expected_dest
                ),
                None,
            )
            if install_step is None:
                raise RuntimeError("agent MSI appliance installation step is missing")

            # Every declared package must be present, intact and installed.
            # From 1.13 a release carries both flavours (server monitoring
            # "core" and full with APM), each as EXE and MSI.
            for item in packages:
                path = f"agent-artifacts/{item.get('platform')}/{item.get('file_name')}"
                member = members.get(path)
                if member is None:
                    raise RuntimeError(f"declared agent package missing from archive: {path}")
                digest = hashlib.sha256(read_member(tar, path)).hexdigest()
                if digest != item.get("sha256") or member.size != item.get("file_size"):
                    raise RuntimeError(f"agent package metadata does not match its bytes: {path}")
                dest = f"/opt/zenplus/artifacts/agents/{item.get('platform')}/{item.get('file_name')}"
                if not any(s.get("source") == path and s.get("dest") == dest for s in manifest.get("steps", [])):
                    raise RuntimeError(f"agent package installation step is missing: {path}")
            if tuple(int(p) for p in args.agent_version.split(".")) >= (1, 13, 0):
                declared = {item.get("file_name") for item in packages if item.get("platform") == "windows"}
                required = {
                    f"zenplus-agent-{args.agent_version}.msi",
                    f"zenplus-agent-{args.agent_version}.exe",
                    f"zenplus-agent-core-{args.agent_version}.exe",
                    f"zenplus-agent-core-{args.agent_version}.msi",
                }
                if not required <= declared:
                    raise RuntimeError(
                        f"Windows agent packages missing from release: {sorted(required - declared)}"
                    )

        # The Linux agent is built from the appliance source and ships in
        # appliance-only releases too, published by a hook (never replaced).
        linux_agent = manifest.get("linux_agent_package")
        linux_members = [name for name in members if name.startswith("linux-agent/")]
        if linux_agent:
            path = f"linux-agent/{linux_agent.get('file_name')}"
            member = members.get(path)
            if member is None:
                raise RuntimeError(f"declared Linux agent package missing from archive: {path}")
            expected = [path]
            if path + ".sig" in members:
                expected.append(path + ".sig")
                message = (f"zenplus-linux-amd64-v1\n{linux_agent['version']}\n"
                           f"{linux_agent['file_size']}\n{linux_agent['sha256']}\n")
                public_key.verify(read_member(tar, path + ".sig"), message.encode("ascii"))
            elif tuple(map(int, manifest["version"].split("."))) >= (1, 25, 71):
                raise RuntimeError("Linux agent signature missing")
            if sorted(linux_members) != expected:
                raise RuntimeError(f"unexpected Linux agent members: {linux_members}")
            digest = hashlib.sha256(read_member(tar, path)).hexdigest()
            if digest != linux_agent.get("sha256") or member.size != linux_agent.get("file_size"):
                raise RuntimeError("Linux agent package metadata does not match its bytes")
            if not any(
                step.get("type") == "run_hook"
                and step.get("script") == "code/scripts/ota-publish-linux-agent.py"
                for step in manifest.get("steps", [])
            ):
                raise RuntimeError("Linux agent publish step is missing")
        elif linux_members:
            raise RuntimeError("release carries an undeclared Linux agent package")

        required_sources = 0
        if args.required_source_archive:
            with tarfile.open(args.required_source_archive, "r:gz") as source_tar:
                for source_member in source_tar.getmembers():
                    if not source_member.isfile():
                        continue
                    source_name = source_member.name.removeprefix("./")
                    packaged_name = f"code/{source_name}"
                    if packaged_name not in members:
                        raise RuntimeError(
                            f"authoritative changed file missing from release: {source_name}"
                        )
                    source_handle = source_tar.extractfile(source_member)
                    if source_handle is None:
                        raise RuntimeError(
                            f"cannot read authoritative changed file: {source_name}"
                        )
                    if source_handle.read() != read_member(tar, packaged_name):
                        raise RuntimeError(
                            f"authoritative changed file differs in release: {source_name}"
                        )
                    required_sources += 1

    print(json.dumps({
        "release_version": args.version,
        "signature": "valid",
        "signed_inventory_files": len(inventory) if inventory is not None else None,
        "sensor_signatures_verified": sensors_verified,
        "linux_agent_package": (linux_agent or {}).get("file_name"),
        "source_commit": (manifest.get("source") or {}).get("commit"),
        "checksums_verified": verified,
        "archive_members": len(members),
        "release_scope": "appliance-only" if args.appliance_only else "appliance-and-agent",
        "agent_version": args.agent_version,
        "agent_msi": msi_name,
        "agent_msi_size": msi.size if msi is not None else None,
        "agent_msi_sha256": msi_hash,
        "agent_destination": expected_dest,
        "agent_packages": [item.get("file_name") for item in packages] if not args.appliance_only else [],
        "authoritative_changed_files_verified": required_sources,
        "forbidden_files": 0,
    }, indent=2))


if __name__ == "__main__":
    main()
