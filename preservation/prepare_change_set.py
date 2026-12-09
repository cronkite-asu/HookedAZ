#!/usr/bin/env python3
"""Prepare and verify an exact no-delete S3 proposal; never deploy it."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from preservation.aws_backup import (
    ARTIFACT_ROOT, REPORT_ROOT, AwsClient, CONFIG, MANIFEST_PATH, PathSafetyError, VerificationError,
    reject_symlink_path, validate_manifest,
)

from preservation.render_jekyll import load_manifest, verify

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = ROOT / ".preservation-artifacts" / "jekyll-candidate"
PACKAGE = ARTIFACT_ROOT / "change-set"
REPORT = REPORT_ROOT / "change-set.json"


class ChangeSetError(RuntimeError):
    pass


def _hash(path: Path) -> dict[str, Any]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return {"size": size, "sha256": digest.hexdigest()}


def prepare(
    manifest: dict[str, Any],
    candidate_root: Path,
    package_root: Path,
    *,
    expected_count: int | None = None,
) -> dict[str, Any]:
    try:
        records = validate_manifest(manifest, expected_count=expected_count)
        if candidate_root.is_symlink() or package_root.is_symlink():
            raise PathSafetyError("candidate and package roots must not be symlinks")
        if not candidate_root.is_dir():
            raise PathSafetyError(f"candidate directory is missing: {candidate_root}")
        reject_symlink_path(candidate_root, candidate_root)
        package_root.parent.mkdir(parents=True, exist_ok=True)
        reject_symlink_path(package_root.parent, package_root)
        for path in candidate_root.rglob("*"):
            if path.is_symlink():
                raise PathSafetyError(f"candidate symlink is not allowed: {path}")
    except (VerificationError, PathSafetyError) as error:
        raise ChangeSetError(str(error)) from error
    production = {record["relative_key"]: record for record in records}
    candidate_paths = {
        path.relative_to(candidate_root).as_posix(): path
        for path in candidate_root.rglob("*") if path.is_file()
    }
    unbacked = sorted(set(candidate_paths) - set(production))
    if unbacked:
        raise ChangeSetError(f"candidate contains unbacked/unexpected keys: {unbacked}")
    puts = []
    stage = Path(tempfile.mkdtemp(prefix="change-set.", dir=package_root.parent))
    try:
        for key, path in sorted(candidate_paths.items()):
            candidate = _hash(path)
            previous = production[key]
            if candidate["sha256"] == previous["sha256"]:
                continue
            metadata = previous.get("metadata", {})
            if not metadata.get("ContentType"):
                raise ChangeSetError(f"changed key lacks intended content type: {key}")
            target = stage / key
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            puts.append({
                "key": key,
                "s3_key": previous["key"],
                "previous": {
                    name: previous.get(name)
                    for name in ("version_id", "etag", "size", "sha256", "metadata", "tags")
                },
                "candidate": candidate,
                "intended_metadata": metadata,
            })
        if package_root.exists():
            shutil.rmtree(package_root)
        stage.rename(package_root)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return {
        "schema": 2,
        "snapshot_id": manifest["snapshot_id"],
        "captured_at": manifest["captured_at"],
        "backup_object_count": manifest.get("object_count", len(production)),
        "bucket": CONFIG["bucket"],
        "prefix": CONFIG["prefix"],
        "retained_destination_only_keys": sorted(set(production) - set(candidate_paths)),
        "puts": puts,
        "deletes": [],
        "deployment_authorized": False,
    }


def write_report(result: dict[str, Any]) -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    temporary = REPORT.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(REPORT)


def verify_live(
    result: dict[str, Any],
    *,
    client: AwsClient | None = None,
    package_root: Path = PACKAGE,
) -> None:
    if result.get("deletes") != [] or result.get("deployment_authorized") is not False:
        raise ChangeSetError("change set is not a no-delete, non-deployable proposal")
    client = client or AwsClient()
    client.verify_identity()
    for item in result["puts"]:
        packaged_path = package_root / item["key"]
        try:
            reject_symlink_path(package_root, packaged_path)
        except PathSafetyError as error:
            raise ChangeSetError(str(error)) from error
        packaged = _hash(packaged_path)
        if packaged != item["candidate"]:
            raise ChangeSetError(f"packaged candidate mismatch: {item['key']}")
        head = client.run("s3api", "head-object", "--bucket", CONFIG["bucket"], "--key", item["s3_key"])
        current_etag = head.get("ETag")
        current_version = head.get("VersionId")
        if current_etag != item["previous"]["etag"] or current_version != item["previous"]["version_id"]:
            raise ChangeSetError(f"production drift since backup: {item['key']}")
        recorded = client.run(
            "s3api", "head-object", "--bucket", CONFIG["bucket"], "--key", item["s3_key"],
            "--version-id", item["previous"]["version_id"],
        )
        if (
            recorded.get("ETag") != item["previous"]["etag"]
            or recorded.get("VersionId") != item["previous"]["version_id"]
            or recorded.get("ContentLength") != item["previous"]["size"]
        ):
            raise ChangeSetError(f"recorded production version no longer matches backup: {item['key']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "verify"))
    args = parser.parse_args(argv)
    verify(CANDIDATE, load_manifest())
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    result = prepare(manifest, CANDIDATE, PACKAGE, expected_count=CONFIG["expected_current_objects"])
    write_report(result)
    if args.command == "verify":
        verify_live(result)
    print(json.dumps({"puts": len(result["puts"]), "deletes": len(result["deletes"])}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ChangeSetError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
