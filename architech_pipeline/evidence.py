"""Content-addressed candidates and coordinator-owned, journaled file changes."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

from .tracker import _EXCLUDED, validate_path


def _safe_target(root: Path, relative: str) -> Path:
    validate_path(relative)
    target = root / relative
    for parent in [target, *target.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError(f"Symlink is not allowed: {relative}")
        if parent != target and parent.exists() and not parent.is_dir():
            raise ValueError(f"Parent is not a directory: {relative}")
    if target.exists() and not target.is_file():
        raise ValueError(f"Expected regular file: {relative}")
    return target


def _read_bytes(path: Path) -> tuple[bytes, int]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected regular file: {path}")
        data = file.read()
        return data, stat.S_IMODE(info.st_mode)


def _identity(path: Path):
    if not path.exists():
        return None
    data, mode = _read_bytes(path)
    return {"sha256": hashlib.sha256(data).hexdigest(), "mode": mode, "size": len(data)}


def capture_snapshot(root: Path) -> dict:
    root = Path(root).resolve(strict=True)
    files = {}
    for directory, directories, filenames in os.walk(root, followlinks=False):
        for name in list(directories):
            relative = (Path(directory) / name).relative_to(root).as_posix()
            try:
                validate_path(relative)
            except ValueError:
                directories.remove(name)
                continue
            if (Path(directory) / name).is_symlink():
                raise ValueError(f"Symlink is not allowed: {relative}")
            if name in _EXCLUDED:
                directories.remove(name)
        for name in filenames:
            relative = (Path(directory) / name).relative_to(root).as_posix()
            try:
                validate_path(relative)
            except ValueError:
                # Protect credentials by name, before any open operation.
                continue
            target = _safe_target(root, relative)
            files[relative] = _identity(target)
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {"id": hashlib.sha256(encoded).hexdigest(), "files": files}


def snapshot_diff(before: dict, after: dict) -> list[str]:
    first, second = before["files"], after["files"]
    return sorted(
        path for path in set(first) | set(second) if first.get(path) != second.get(path)
    )


def read_snapshot_files(
    root: Path, snapshot: dict, paths: list[str] | None = None
) -> dict:
    root = Path(root).resolve(strict=True)
    result, remaining, omitted = {}, 1_000_000, []
    # Small source/configuration files precede large generated assets. The
    # bounded inline excerpt is not the complete evidence catalog.
    selected = snapshot["files"] if paths is None else paths
    for relative in sorted(
        selected,
        key=lambda name: (snapshot["files"].get(name, {}).get("size", 0), name),
    ):
        if relative not in snapshot["files"]:
            raise ValueError(f"File was not captured: {relative}")
        target = _safe_target(root, relative)
        data, mode = _read_bytes(target)
        identity = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "mode": mode,
            "size": len(data),
        }
        if identity != snapshot["files"][relative]:
            raise ValueError(f"Candidate drift detected: {relative}")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            omitted.append(f"{relative} (binary)")
            continue
        if len(data) > remaining or "\x00" in content:
            omitted.append(f"{relative} (context limit or binary)")
            continue
        result[relative] = content
        remaining -= len(data)
    if omitted:
        result["__devloop_context_omissions__"] = "Omitted files: " + ", ".join(omitted)
    return result


def merge_snapshots(*snapshots) -> dict:
    files = {}
    for snapshot in snapshots:
        if set(files).intersection(snapshot["files"]):
            raise ValueError("Evidence namespace collides with project files")
        files.update(snapshot["files"])
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {"id": hashlib.sha256(encoded).hexdigest(), "files": files}


def prepare_snapshot_view(
    root: Path, snapshot: dict, directory: Path, *, extras=()
) -> dict:
    """Materialize every captured file and return its verified evidence catalog.

    Prompt truncation never truncates the frozen read-only worker workspace.
    Partial construction is discarded; cached views are checked before reuse.
    Binary files have presence/hash evidence, but no text line references.
    """
    root = Path(root).resolve(strict=True)
    sources = [(root, snapshot), *extras]
    combined = merge_snapshots(*(item[1] for item in sources))
    directory = Path(directory)
    if directory.resolve().is_relative_to(root):
        raise ValueError("Evidence view must be outside the source workspace")
    directory.parent.mkdir(parents=True, exist_ok=True)
    staging = None
    try:
        if not directory.exists():
            staging = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=directory.parent))
            for source_root, source_snapshot in sources:
                for relative, identity in source_snapshot["files"].items():
                    data, mode = _read_bytes(_safe_target(Path(source_root), relative))
                    actual = {
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "mode": mode,
                        "size": len(data),
                    }
                    if actual != identity:
                        raise ValueError(f"Candidate drift detected: {relative}")
                    target = staging / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    target.chmod(mode)
            if capture_snapshot(staging) != combined or any(
                capture_snapshot(Path(source)) != expected
                for source, expected in sources
            ):
                raise ValueError("Candidate drift during evidence view construction")
            os.replace(staging, directory)
        if directory.is_symlink() or capture_snapshot(directory) != combined:
            raise ValueError("Frozen evidence view is incomplete or changed")
        if any(
            capture_snapshot(Path(source)) != expected for source, expected in sources
        ):
            raise ValueError("Candidate drift before evidence view reuse")
        catalog = {}
        for relative, identity in combined["files"].items():
            data, _ = _read_bytes(_safe_target(directory.resolve(), relative))
            try:
                text = data.decode("utf-8")
                is_text = "\x00" not in text
            except UnicodeDecodeError:
                text, is_text = "", False
            catalog[relative] = {
                **identity,
                "kind": "text" if is_text else "binary",
                "line_count": len(text.splitlines()) if is_text else None,
            }
        return catalog
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def _atomic_write(target: Path, content: str, mode: int):
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(dir=target.parent, prefix=".devloop-write-")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(content.encode("utf-8"))
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        os.replace(filename, target)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def apply_changes(
    root: Path,
    changes: list[dict],
    allowed_paths: list[str],
    expected_snapshot: dict,
    store,
    operation_id: str,
) -> dict:
    """Preflight a complete patch and safely reconcile interrupted per-file writes.

    Callers must hold the run lease. Files may change only from their recorded
    preimage to their intended postimage. Any third state needs human diagnosis.
    """
    root = Path(root).resolve(strict=True)
    if Path(store.directory).resolve().is_relative_to(root):
        raise ValueError("Run store must be outside the target workspace")
    approved = {validate_path(path) for path in allowed_paths}
    seen, intended, contents = set(), {}, {}
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"path", "content"}:
            raise ValueError("Changes require exactly path and content")
        relative, content = change["path"], change["content"]
        validate_path(relative)
        if relative not in approved or relative in seen:
            raise ValueError(f"Unapproved or duplicate file: {relative}")
        seen.add(relative)
        _safe_target(root, relative)
        if content is not None and not isinstance(content, str):
            raise ValueError("File content must be text or null")
        before = expected_snapshot["files"].get(relative)
        mode = before["mode"] if before else 0o644
        encoded = content.encode("utf-8") if content is not None else None
        intended[relative] = (
            {
                "sha256": hashlib.sha256(encoded).hexdigest(),
                "mode": mode,
                "size": len(encoded),
            }
            if encoded is not None
            else None
        )
        contents[relative] = content
    for relative in seen:
        if any(
            parent.as_posix() in seen
            for parent in Path(relative).parents
            if parent.as_posix() != "."
        ):
            raise ValueError("Patch contains conflicting file and directory targets")
    payload = {
        "root": str(root),
        "snapshot_id": expected_snapshot["id"],
        "before_files": expected_snapshot["files"],
        "after": intended,
        "allowed_paths": sorted(approved),
    }
    effect = store.get_effect(operation_id)
    if effect and effect["payload"] != payload:
        raise ValueError("Operation replay does not match original intent")
    current = capture_snapshot(root)
    if effect is None and current["id"] != expected_snapshot["id"]:
        raise ValueError("Workspace drift: candidate changed before applying patch")
    # Check *all* files, including unrelated files, before any write.
    for relative in set(current["files"]) | set(expected_snapshot["files"]) | seen:
        actual = current["files"].get(relative)
        before = expected_snapshot["files"].get(relative)
        if relative in seen:
            if actual != before and actual != intended[relative]:
                raise ValueError(f"Ambiguous external edit: {relative}")
            if (
                effect
                and effect["receipt"] is not None
                and actual != intended[relative]
            ):
                raise ValueError(f"Completed operation has drifted: {relative}")
        elif actual != before:
            raise ValueError(f"External workspace drift: {relative}")
    store.begin_effect(operation_id, payload)
    for relative, content in contents.items():
        target = _safe_target(root, relative)
        actual = _identity(target)
        if actual == intended[relative]:
            continue
        if actual != expected_snapshot["files"].get(relative):
            raise ValueError(f"Ambiguous edit during application: {relative}")
        if content is None:
            target.unlink()
        else:
            _atomic_write(target, content, intended[relative]["mode"])
    after = capture_snapshot(root)
    for relative in seen:
        if after["files"].get(relative) != intended[relative]:
            raise ValueError(f"Write could not be verified: {relative}")
    store.finish_effect(operation_id, {"snapshot_id": after["id"], "after": intended})
    return after
