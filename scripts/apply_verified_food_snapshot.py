#!/usr/bin/env python3
"""Apply an explicitly authorized snapshot once while canonical HTTP is blocked."""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tempfile

import sync_food_vendors as sync


MANIFEST_PATH = "data/verified-snapshot/manifest.json"
MAX_RAW_BYTES = 12_000_000
MAX_COMPRESSED_BYTES = 12_000_000
MAX_ENCODED_BYTES = 16_000_000
MAX_PART_BYTES = 128_000
MAX_PARTS = 512
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def safe_path(root: Path, relative: str) -> Path:
    """Keep all configured input/output paths inside the selected checkout."""
    name = Path(relative)
    if name.is_absolute() or not name.parts or any(p in (".", "..") for p in name.parts):
        raise ValueError("Untrusted snapshot path")
    candidate = root / name
    current = root
    for component in name.parts:
        current /= component
        if current.is_symlink():
            raise ValueError("Symlink paths are not allowed for snapshot application")
    if not candidate.resolve().is_relative_to(root):
        raise ValueError("Snapshot path escapes the selected checkout")
    return candidate


def read_bounded(path: Path, limit: int) -> bytes:
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError("Snapshot input is missing, not a regular file, or oversized")
    with path.open("rb") as stream:
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise ValueError("Snapshot input exceeds its allowed size")
    return body


def check_hash(body: bytes, expected: object, description: str) -> None:
    if not isinstance(expected, str) or not SHA256.fullmatch(expected):
        raise ValueError(f"Invalid {description} SHA-256")
    if hashlib.sha256(body).hexdigest() != expected:
        raise ValueError(f"{description} SHA-256 mismatch")


def load_verified_snapshot(root: Path, config: dict) -> tuple[dict, bytes]:
    """Validate the entire manifest and snapshot before any temporary/cache write."""
    manifest_file = safe_path(root, MANIFEST_PATH)
    manifest = json.loads(read_bounded(manifest_file, 64_000))
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1:
        raise ValueError("Unexpected verified-snapshot manifest schema")
    if manifest.get("encoding") != "gzip-base64-parts":
        raise ValueError("Unsupported verified-snapshot encoding")
    if manifest.get("sourceUrl") != sync.SOURCE_URL or config.get("sourceUrl") != sync.SOURCE_URL:
        raise ValueError("Verified snapshot does not identify the configured canonical source")
    expected_bytes = manifest.get("snapshotBytes")
    if type(expected_bytes) is not int or not 0 < expected_bytes <= MAX_RAW_BYTES:
        raise ValueError("Invalid or oversized declared snapshot length")
    parts = manifest.get("parts")
    if not isinstance(parts, list) or not 0 < len(parts) <= MAX_PARTS:
        raise ValueError("Invalid or oversized snapshot part list")
    encoded_parts = []
    encoded_size = 0
    for number, part in enumerate(parts, 1):
        if not isinstance(part, dict) or part.get("path") != f"part-{number:03d}.b64":
            raise ValueError("Snapshot parts must be unique, consecutive safe basenames")
        path = safe_path(root, "data/verified-snapshot/" + part["path"])
        body = read_bounded(path, MAX_PART_BYTES)
        if not body:
            raise ValueError("Empty snapshot part")
        check_hash(body, part.get("sha256"), f"Part {number}")
        encoded_size += len(body)
        if encoded_size > MAX_ENCODED_BYTES:
            raise ValueError("Encoded snapshot exceeds its allowed size")
        encoded_parts.append(body)
    compressed = base64.b64decode(b"".join(encoded_parts), validate=True)
    if len(compressed) > MAX_COMPRESSED_BYTES:
        raise ValueError("Compressed snapshot exceeds its allowed size")
    check_hash(compressed, manifest.get("compressedSha256"), "Compressed snapshot")
    with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb") as stream:
        raw = stream.read(expected_bytes + 1)
    if len(raw) != expected_bytes:
        raise ValueError("Decoded snapshot length does not match the manifest")
    check_hash(raw, manifest.get("snapshotSha256"), "Decoded snapshot")
    data = json.loads(raw)
    counts = sync.validate(data)
    if data.get("dataSource") != "live_shared_catalog":
        raise ValueError("Snapshot is not the authoritative public catalog envelope")
    if not isinstance(manifest.get("sourceRevision"), str) or data.get("revision") != manifest["sourceRevision"]:
        raise ValueError("Snapshot source revision does not match the manifest")
    if counts != manifest.get("counts") or data.get("counts") != manifest.get("counts"):
        raise ValueError("Snapshot source counts do not exactly match the manifest")
    if data.get("generatedAt") != manifest.get("sourceGeneratedAt"):
        raise ValueError("Snapshot source-read timestamp does not match the manifest")
    return manifest, raw


def run(root: Path) -> int:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Checkout root must be a directory")
    config = json.loads(read_bounded(safe_path(root, "food-vendors-sync.json"), 64_000))
    if not isinstance(config, dict) or type(config.get("enabled")) is not bool:
        raise ValueError("Missing explicit synchronization enabled/disabled configuration")
    if config.get("sourceUrl") != sync.SOURCE_URL:
        raise ValueError("Only the canonical public source is permitted")
    # Refuse redirected output paths before delegating to the existing writer.
    for relative in ("index.html", sync.STATUS_PATH, sync.CACHE_PATH, sync.HISTORY_PATH):
        safe_path(root, relative)
        safe_path(root, relative + ".tmp")
    if config["enabled"] or config.get("hourlySourceState") != "blocked":
        return sync.run(root)

    manifest, raw = load_verified_snapshot(root, config)
    status_file = safe_path(root, sync.STATUS_PATH)
    previous = json.loads(read_bounded(status_file, 2_000_000)) if status_file.exists() else {}
    if not isinstance(previous, dict):
        raise ValueError("Invalid existing synchronization status")
    renderer_hash = hashlib.sha256(Path(sync.__file__).read_bytes()).hexdigest()
    if (previous.get("appliedSnapshotSha256") == manifest["snapshotSha256"]
            and previous.get("appliedRendererSha256") == renderer_hash):
        # Unchanged snapshots/templates retain blocked state without any source GET.
        return sync.run(root)

    with tempfile.TemporaryDirectory(prefix="muse-verified-food-snapshot-") as temporary:
        snapshot = Path(temporary) / "catalog.json"
        snapshot.write_bytes(raw)
        result = sync.run(root, snapshot)
    if result != 0:
        return result
    status = json.loads(read_bounded(status_file, 2_000_000))
    if (not isinstance(status, dict)
            or status.get("lastResult") not in ("snapshot_updated", "snapshot_unchanged")
            or status.get("sourceMode") != "explicit_verified_snapshot"
            or status.get("sourceRevision") != manifest["sourceRevision"]
            or status.get("counts") != manifest["counts"]):
        raise ValueError("Snapshot runner did not confirm successful matching application")
    status["appliedSnapshotSha256"] = manifest["snapshotSha256"]
    status["appliedRendererSha256"] = renderer_hash
    status["snapshotManifestPath"] = MANIFEST_PATH
    sync.write_atomic(status_file, status)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        code = run(args.root)
    except (ValueError, OSError, EOFError) as error:
        print(f"Verified food snapshot rejected: {error}", file=sys.stderr)
        code = 2
    sys.exit(code)
