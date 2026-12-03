"""Explicit, content-addressed external evidence, never implementation targets."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .evidence import _read_bytes, capture_snapshot
from .tracker import validate_path

EVIDENCE_PREFIX = "__context__/"


def freeze_external_evidence(manifest_path: Path, store) -> dict:
    """Capture explicitly enumerated regular files without executing instructions.

    Origins are provenance only. Future reads use private frozen copies, even
    when an author's original changes. Reject credentials, symlinks and globs.
    """
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema_version", "files"}
        or type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != 1
    ):
        raise ValueError("External evidence requires schema_version=1 and files")
    if (
        not isinstance(manifest["files"], list)
        or not 1 <= len(manifest["files"]) <= 1000
    ):
        raise ValueError("External evidence requires 1..1000 explicit files")
    origins, contents, total = {}, {}, 0
    for entry in manifest["files"]:
        if (
            not isinstance(entry, dict)
            or not {"id", "source", "description"} <= set(entry)
            or set(entry) - {"id", "source", "description", "expected_sha256"}
        ):
            raise ValueError("Each evidence file requires id, source and description")
        label, name, description = entry["id"], entry["source"], entry["description"]
        if not isinstance(label, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,64}", label
        ):
            raise ValueError("Invalid evidence ID")
        if (
            not isinstance(name, str)
            or not isinstance(description, str)
            or not description.strip()
        ):
            raise ValueError("Evidence needs a source path and provenance description")
        source = Path(name).expanduser()
        if not source.is_absolute() or ".." in source.parts:
            raise ValueError("Evidence source must be an explicit absolute file")
        validate_path(source.as_posix().lstrip("/"))
        if any(path.is_symlink() for path in (source, *source.parents)):
            raise ValueError("External evidence cannot use symlinks")
        if not source.is_file():
            raise ValueError("External evidence must be a regular file")
        if source.stat().st_size > 20_000_000:
            raise ValueError("External evidence file exceeds 20 MB")
        data, _ = _read_bytes(source)
        if (
            "expected_sha256" in entry
            and entry["expected_sha256"] != hashlib.sha256(data).hexdigest()
        ):
            raise ValueError(
                f"External evidence source changed before capture: {label}"
            )
        total += len(data)
        if total > 100_000_000:
            raise ValueError("External evidence bundle exceeds 100 MB")
        relative = EVIDENCE_PREFIX + label + "/" + source.name
        validate_path(relative)
        if any(item["id"] == label for item in origins.values()):
            raise ValueError("Duplicate evidence ID")
        origins[relative] = {
            "id": label,
            "source": str(source),
            "description": description,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        contents[relative] = data
    bundle_id = hashlib.sha256(json.dumps(origins, sort_keys=True).encode()).hexdigest()
    parent = store.directory / "evidence"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = parent / bundle_id
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=parent) as temporary:
        staging = Path(temporary) / "bundle"
        for relative, data in contents.items():
            path = staging / "files" / relative
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o600)
        snapshot = capture_snapshot(staging / "files")
        (staging / "provenance.json").write_text(
            json.dumps(origins, indent=2), encoding="utf-8"
        )
        if target.exists():
            if target.is_symlink() or capture_snapshot(target / "files") != snapshot:
                raise ValueError("Frozen external evidence changed")
        else:
            os.replace(staging, target)
    return {
        "id": bundle_id,
        "directory": str(target / "files"),
        "snapshot": snapshot,
        "provenance": origins,
    }
