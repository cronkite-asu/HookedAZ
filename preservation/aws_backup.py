#!/usr/bin/env python3
"""Read-only, fail-closed S3 preservation snapshot tooling."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((Path(__file__).with_name("site.json")).read_text())
TARGET = os.environ.get("HOOKEDAZ_S3_TARGET", "live")
if TARGET not in CONFIG["publishing_targets"]:
    raise SystemExit("HOOKEDAZ_S3_TARGET must be live")
CONFIG.update(CONFIG["publishing_targets"][TARGET])
ARTIFACT_ROOT = ROOT / ".preservation-artifacts" / "publishing" / TARGET
BACKUP_ROOT = ARTIFACT_ROOT / "prod-current"
REPORT_ROOT = ARTIFACT_ROOT / "reports"
MANIFEST_PATH = REPORT_ROOT / "backup-manifest.json"
RECOVERY_PATH = REPORT_ROOT / "recovery-config.json"
INCOMPLETE_PATH = ARTIFACT_ROOT / "backup.incomplete"

READ_OPERATIONS = {
    ("sts", "get-caller-identity"),
    ("s3api", "list-objects-v2"),
    ("s3api", "list-object-versions"),
    ("s3api", "head-object"),
    ("s3api", "get-object"),
    ("s3api", "get-object-tagging"),
    ("s3api", "get-bucket-versioning"),
    ("s3api", "get-bucket-website"),
    ("s3api", "get-bucket-encryption"),
    ("s3api", "get-public-access-block"),
    ("s3api", "get-bucket-lifecycle-configuration"),
    ("s3api", "get-bucket-policy-status"),
    ("s3api", "get-bucket-policy"),
    ("s3api", "get-bucket-cors"),
    ("s3api", "get-bucket-ownership-controls"),
    ("s3api", "get-bucket-logging"),
    ("s3api", "get-bucket-location"),
}


class PreservationError(RuntimeError):
    pass


class PolicyError(PreservationError):
    pass


class PathSafetyError(PreservationError):
    pass


class VerificationError(PreservationError):
    pass


def _subprocess_runner(args: list[str]) -> dict[str, Any]:
    completed = subprocess.run(args, check=True, capture_output=True, text=True)
    return json.loads(completed.stdout or "{}")


class AwsClient:
    def __init__(
        self,
        runner: Callable[[list[str]], dict[str, Any]] = _subprocess_runner,
        profile: str = CONFIG["profile"],
        region: str = CONFIG["region"],
    ) -> None:
        self.runner = runner
        self.profile = profile
        self.region = region

    def run(self, service: str, operation: str, *arguments: str) -> dict[str, Any]:
        if (service, operation) not in READ_OPERATIONS:
            raise PolicyError(f"AWS operation is not on the read-only allowlist: {service} {operation}")
        args = ["aws", service, operation, *arguments, "--profile", self.profile, "--region", self.region, "--output", "json"]
        return self.runner(args)

    def verify_identity(self) -> dict[str, Any]:
        identity = self.run("sts", "get-caller-identity")
        if str(identity.get("Account")) != CONFIG["account"]:
            raise PolicyError(f"refusing AWS account {identity.get('Account')!r}; expected {CONFIG['account']}")
        return {"account": identity["Account"]}


def validate_relative_keys(keys: Iterable[str]) -> list[str]:
    result: list[str] = []
    folded: dict[str, str] = {}
    for key in keys:
        pure = PurePosixPath(key)
        if not key or pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
            raise PathSafetyError(f"unsafe relative key: {key!r}")
        normalized = pure.as_posix()
        collision = folded.get(normalized.casefold())
        if collision is not None and collision != normalized:
            raise PathSafetyError(f"case-colliding keys: {collision!r} and {normalized!r}")
        folded[normalized.casefold()] = normalized
        result.append(normalized)
    if len(set(result)) != len(result):
        raise PathSafetyError("duplicate relative key")
    return result


def reject_symlink_path(root: Path, path: Path) -> None:
    """Reject lexical escape and every symlink component from root to path."""
    root_absolute = root.absolute()
    path_absolute = path.absolute()
    try:
        relative = path_absolute.relative_to(root_absolute)
    except ValueError as error:
        raise PathSafetyError(f"path escapes root {root}: {path}") from error
    if root_absolute.is_symlink():
        raise PathSafetyError(f"symlink root is not allowed: {root}")
    current = root_absolute
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise PathSafetyError(f"symlink path is not allowed: {current}")
    resolved_root = root_absolute.resolve(strict=False)
    resolved_path = path_absolute.resolve(strict=False)
    if resolved_path != resolved_root and resolved_root not in resolved_path.parents:
        raise PathSafetyError(f"resolved path escapes root {root}: {path}")


def build_inventory(object_pages: Iterable[dict[str, Any]], version_pages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    latest_versions: dict[str, str] = {}
    for page in version_pages:
        for version in page.get("Versions", []):
            if version.get("IsLatest"):
                latest_versions[version["Key"]] = version["VersionId"]
    records = []
    prefix = CONFIG["prefix"]
    for page in object_pages:
        for item in page.get("Contents", []):
            key = item["Key"]
            if not key.startswith(prefix) or key == prefix:
                continue
            records.append({
                "key": key,
                "relative_key": key[len(prefix):],
                "size": item["Size"],
                "etag": item.get("ETag"),
                "last_modified": item.get("LastModified"),
                "version_id": latest_versions.get(key),
            })
    records.sort(key=lambda record: record["relative_key"])
    validate_relative_keys(record["relative_key"] for record in records)
    return records


def verify_download(path: Path, expected_size: int, etag: str | None = None) -> dict[str, Any]:
    size = path.stat().st_size
    if size != expected_size:
        raise VerificationError(f"size mismatch for {path}: {size} != {expected_size}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"size": size, "sha256": digest.hexdigest(), "etag": etag}


def _require_utc_timestamp(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise VerificationError(f"{field} must be a non-empty UTC timestamp string")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as error:
        raise VerificationError(f"{field} is not a valid timestamp") from error
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise VerificationError(f"{field} must be UTC")
    return value


def validate_manifest(manifest: dict[str, Any], expected_count: int | None = None) -> list[dict[str, Any]]:
    if manifest.get("schema") != 2:
        raise VerificationError("backup manifest schema must equal 2")
    if manifest.get("bucket") != CONFIG["bucket"]:
        raise VerificationError("backup manifest bucket does not match configured bucket")
    if manifest.get("prefix") != CONFIG["prefix"]:
        raise VerificationError("backup manifest prefix does not match configured prefix")
    if manifest.get("complete") is not True:
        raise VerificationError("backup manifest is not complete")
    records = manifest.get("objects")
    if not isinstance(records, list):
        raise VerificationError("backup manifest objects must be a list")
    declared_count = manifest.get("object_count")
    if not isinstance(declared_count, int) or declared_count != len(records):
        raise VerificationError("backup manifest declared/actual object counts differ")
    if expected_count is not None and declared_count != expected_count:
        raise VerificationError(f"expected {expected_count} manifest objects, found {declared_count}")
    if not isinstance(manifest.get("snapshot_id"), str) or not manifest["snapshot_id"]:
        raise VerificationError("backup manifest lacks snapshot_id")
    _require_utc_timestamp(manifest.get("captured_at"), "captured_at")
    required = ("key", "relative_key", "size", "sha256", "etag", "last_modified", "version_id", "metadata", "tags")
    for index, record in enumerate(records):
        if not isinstance(record, dict) or any(field not in record for field in required):
            raise VerificationError(f"manifest record {index} lacks mandatory fields")
        if not isinstance(record["size"], int) or record["size"] < 0:
            raise VerificationError(f"invalid size for manifest record {index}")
        if not isinstance(record["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", record["sha256"]) is None:
            raise VerificationError(f"invalid sha256 for manifest record {index}")
        if not isinstance(record["etag"], str) or not record["etag"].strip():
            raise VerificationError(f"missing or invalid etag for manifest record {index}")
        _require_utc_timestamp(record["last_modified"], f"last_modified for manifest record {index}")
        if not isinstance(record["version_id"], str) or not record["version_id"]:
            raise VerificationError(f"missing version_id for manifest record {index}")
        if not isinstance(record["metadata"], dict) or not record["metadata"].get("ContentType"):
            raise VerificationError(f"missing recovery metadata for manifest record {index}")
        if not isinstance(record["tags"], list):
            raise VerificationError(f"invalid tags for manifest record {index}")
        if record["key"] != CONFIG["prefix"] + record["relative_key"]:
            raise VerificationError(f"key/prefix mismatch for manifest record {index}")
    try:
        validate_relative_keys(record["relative_key"] for record in records)
    except PathSafetyError as error:
        raise VerificationError(str(error)) from error
    computed_total = sum(record["size"] for record in records)
    if manifest.get("total_size") != computed_total:
        raise VerificationError("backup manifest total_size does not match object records")
    return records


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _optional_config(client: AwsClient, operation: str) -> dict[str, Any]:
    try:
        return {"status": "available", "value": client.run("s3api", operation, "--bucket", CONFIG["bucket"])}
    except subprocess.CalledProcessError as error:
        message = (error.stderr or "").strip()
        return {"status": "unavailable", "error": message[-1000:]}


def capture(
    profile: str,
    region: str,
    *,
    client: AwsClient | None = None,
    artifact_root: Path = ARTIFACT_ROOT,
    manifest_path: Path = MANIFEST_PATH,
    recovery_path: Path = RECOVERY_PATH,
    expected_count: int = CONFIG["expected_current_objects"],
    json_writer: Callable[[Path, Any], None] = _atomic_json,
) -> None:
    client = client or AwsClient(profile=profile, region=region)
    identity = client.verify_identity()
    artifact_root.mkdir(parents=True, exist_ok=True)
    backup_root = artifact_root / "prod-current"
    incomplete_path = artifact_root / "backup.incomplete"
    reject_symlink_path(artifact_root, artifact_root)
    reject_symlink_path(artifact_root, backup_root)
    stage = Path(tempfile.mkdtemp(prefix="prod-current.stage.", dir=artifact_root))
    incomplete_path.write_text("capture in progress\n", encoding="utf-8")
    prior_manifest = manifest_path.read_bytes() if manifest_path.exists() else None
    prior_recovery = recovery_path.read_bytes() if recovery_path.exists() else None
    had_prior = backup_root.is_dir() and prior_manifest is not None and prior_recovery is not None
    try:
        objects = client.run("s3api", "list-objects-v2", "--bucket", CONFIG["bucket"], "--prefix", CONFIG["prefix"])
        versions = client.run("s3api", "list-object-versions", "--bucket", CONFIG["bucket"], "--prefix", CONFIG["prefix"])
        records = build_inventory([objects], [versions])
        if len(records) != expected_count:
            raise VerificationError(f"expected {expected_count} objects, found {len(records)}")
    except Exception:
        shutil.rmtree(stage)
        if had_prior:
            incomplete_path.unlink(missing_ok=True)
        raise

    def download(record: dict[str, Any]) -> dict[str, Any]:
        target = stage / record["relative_key"]
        reject_symlink_path(stage, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        version_id = record.get("version_id")
        if not version_id:
            raise VerificationError(f"missing current version ID: {record['key']}")
        version_args = ["--version-id", version_id]
        head = client.run("s3api", "head-object", "--bucket", CONFIG["bucket"], "--key", record["key"], *version_args)
        tags = client.run("s3api", "get-object-tagging", "--bucket", CONFIG["bucket"], "--key", record["key"], *version_args)
        if head.get("VersionId") != version_id or head.get("ETag") != record.get("etag") or head.get("ContentLength") != record["size"]:
            raise VerificationError(f"listed/head version drift: {record['key']}")
        if tags.get("VersionId") not in (None, version_id):
            raise VerificationError(f"listed/tag version drift: {record['key']}")
        get_args = ["--bucket", CONFIG["bucket"], "--key", record["key"], *version_args]
        get_args.append(str(target))
        downloaded = client.run("s3api", "get-object", *get_args)
        if downloaded.get("VersionId") not in (None, version_id):
            raise VerificationError(f"listed/download version drift: {record['key']}")
        if downloaded.get("ETag") not in (None, record.get("etag")):
            raise VerificationError(f"listed/download ETag drift: {record['key']}")
        verified = verify_download(target, record["size"], record.get("etag"))
        record = dict(record)
        record.update(verified)
        record["metadata"] = {
            name: head.get(name)
            for name in ("ContentType", "ContentEncoding", "CacheControl", "ContentDisposition", "ContentLanguage", "Expires", "WebsiteRedirectLocation", "Metadata")
            if head.get(name) is not None
        }
        record["tags"] = tags.get("TagSet", [])
        return record

    previous: Path | None = None
    previous_container: Path | None = None
    swapped = False
    try:
        completed: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(download, record) for record in records]
            for future in as_completed(futures):
                completed.append(future.result())
        completed.sort(key=lambda record: record["relative_key"])
        captured_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        snapshot_id = captured_at.replace(":", "").replace("-", "") + "-" + uuid.uuid4().hex[:12]
        evidence = {"snapshot_id": snapshot_id, "captured_at": captured_at}
        recovery = {
            "schema": 2, **evidence, "identity": identity, "bucket": CONFIG["bucket"],
            "prefix": CONFIG["prefix"], "region": region,
            "settings": {
                operation.removeprefix("get-"): _optional_config(client, operation)
                for operation in (
                    "get-bucket-versioning", "get-bucket-website", "get-bucket-encryption",
                    "get-public-access-block", "get-bucket-lifecycle-configuration",
                    "get-bucket-policy-status", "get-bucket-policy", "get-bucket-cors",
                    "get-bucket-ownership-controls", "get-bucket-logging", "get-bucket-location",
                )
            },
        }
        manifest = {
            "schema": 2, **evidence, "complete": True, "bucket": CONFIG["bucket"],
            "prefix": CONFIG["prefix"], "object_count": len(completed),
            "total_size": sum(record["size"] for record in completed), "objects": completed,
        }
        validate_manifest(manifest, expected_count=expected_count)
        if backup_root.exists():
            try:
                prior_snapshot_id = json.loads(prior_manifest or b"{}").get("snapshot_id", "legacy")
            except (json.JSONDecodeError, UnicodeDecodeError):
                prior_snapshot_id = "legacy"
            prior_snapshot_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(prior_snapshot_id)) or "legacy"
            previous_container = artifact_root / "previous" / prior_snapshot_id
            if previous_container.exists():
                previous_container = artifact_root / "previous" / f"{prior_snapshot_id}-{uuid.uuid4().hex[:8]}"
            previous_container.mkdir(parents=True)
            previous = previous_container / "prod-current"
            os.replace(backup_root, previous)
            if prior_manifest is not None:
                (previous_container / "backup-manifest.json").write_bytes(prior_manifest)
            if prior_recovery is not None:
                (previous_container / "recovery-config.json").write_bytes(prior_recovery)
        os.replace(stage, backup_root)
        swapped = True
        json_writer(recovery_path, recovery)
        json_writer(manifest_path, manifest)
        incomplete_path.unlink(missing_ok=True)
    except Exception:
        if swapped and backup_root.exists():
            failed = artifact_root / ("prod-failed-" + uuid.uuid4().hex[:12])
            os.replace(backup_root, failed)
        if previous is not None and previous.exists():
            os.replace(previous, backup_root)
        if previous_container is not None and previous_container.exists():
            shutil.rmtree(previous_container)
        if prior_manifest is not None:
            manifest_path.write_bytes(prior_manifest)
        if prior_recovery is not None:
            recovery_path.write_bytes(prior_recovery)
        if stage.exists():
            shutil.rmtree(stage)
        if had_prior:
            incomplete_path.unlink(missing_ok=True)
        raise


def verify(
    *,
    manifest_path: Path = MANIFEST_PATH,
    backup_root: Path = BACKUP_ROOT,
    incomplete_path: Path = INCOMPLETE_PATH,
    expected_count: int = CONFIG["expected_current_objects"],
) -> None:
    if incomplete_path.exists() or not manifest_path.exists():
        raise VerificationError("no complete backup manifest")
    reject_symlink_path(backup_root, backup_root)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    records = validate_manifest(manifest, expected_count=expected_count)
    for record in records:
        path = backup_root / record["relative_key"]
        try:
            reject_symlink_path(backup_root, path)
        except PathSafetyError as error:
            raise VerificationError(str(error)) from error
        actual = verify_download(path, record["size"], record.get("etag"))
        if actual["sha256"] != record["sha256"]:
            raise VerificationError(f"hash mismatch: {record['relative_key']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    capture_parser = subparsers.add_parser("capture")
    capture_parser.add_argument("--profile", default=CONFIG["profile"])
    capture_parser.add_argument("--region", default=CONFIG["region"])
    subparsers.add_parser("verify")
    args = parser.parse_args(argv)
    if args.command == "capture":
        capture(args.profile, args.region)
    else:
        verify()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PreservationError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
