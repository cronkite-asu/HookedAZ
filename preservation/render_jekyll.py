#!/usr/bin/env python3
"""Build the publication snapshot with pinned Jekyll and verify every byte."""

import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PRESERVATION = ROOT / "preservation"
ARTIFACTS = ROOT / ".preservation-artifacts"
CANDIDATE = ARTIFACTS / "jekyll-candidate"


def inventory(root):
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Unexpected symbolic link: {path}")
        if path.is_file():
            with path.open("rb") as stream:
                result[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def verify(root, expected):
    actual = inventory(root)
    if actual != expected:
        missing = sorted(expected.keys() - actual.keys())
        extra = sorted(actual.keys() - expected.keys())
        changed = sorted(key for key in actual.keys() & expected.keys() if actual[key] != expected[key])
        raise ValueError(f"{root}: missing={missing}, extra={extra}, SHA-256 mismatches={changed}")


def load_manifest():
    expected = {}
    for line in (PRESERVATION / "jekyll-primary.sha256").read_text().splitlines():
        digest, separator, key = line.partition("  ./")
        if not separator or not key or key in expected or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid manifest entry: {line}")
        expected[key] = digest

    if len(expected) != 529:
        raise ValueError("Expected 529 publication paths")
    return expected


def main():
    expected = load_manifest()
    if ARTIFACTS.is_symlink() or CANDIDATE.is_symlink():
        raise ValueError("Build directories must not be symbolic links")
    ARTIFACTS.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="jekyll-", dir=ARTIFACTS) as temp:
        staging = Path(temp)
        source = staging / "source"
        output = staging / "output"
        for key in expected:
            relative = PurePosixPath(key)
            if relative.is_absolute() or relative.as_posix() != key or ".." in relative.parts:
                raise ValueError(f"Unsafe publication path: {key}")
            selected = ROOT / relative
            if not selected.is_file() or selected.resolve() != selected:
                raise ValueError(f"Missing or unsafe publication file: {key}")
            destination = source / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(selected, destination)
        verify(source, expected)
        subprocess.run(
            ["bundle", "exec", "jekyll", "build", "--safe", "--strict_front_matter",
             "--source", str(source), "--destination", str(output),
             "--config", str(PRESERVATION / "jekyll.yml")],
            cwd=ROOT,
            env={**os.environ, "BUNDLE_GEMFILE": str(ROOT / "Gemfile"), "BUNDLE_FROZEN": "true"},
            check=True,
        )
        verify(output, expected)
        previous = staging / "previous"
        if CANDIDATE.exists():
            CANDIDATE.rename(previous)
        try:
            output.rename(CANDIDATE)
        except OSError:
            if previous.exists():
                previous.rename(CANDIDATE)
            raise
    print(f"Verified {len(expected)} paths and SHA-256 hashes: {CANDIDATE}")


if __name__ == "__main__":
    main()
