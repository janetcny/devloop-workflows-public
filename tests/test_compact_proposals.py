"""Compact edits are exact, immutable-source proposals; no shell patch execution."""

import hashlib

import pytest

from architech_pipeline.evidence import capture_snapshot, prepare_snapshot_view
from architech_pipeline.proposals import expand_changes


def setup(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "large.h").write_bytes(b"pixels=" + b"0x1234," * 30000 + b"\r\ntier=2\r\n")
    snapshot = capture_snapshot(root)
    view = tmp_path / "view"
    catalog = prepare_snapshot_view(root, snapshot, view)
    change = {
        "path": "large.h",
        "base_sha256": snapshot["files"]["large.h"]["sha256"],
        "edits": [{"old": "tier=2", "new": "tier=3"}],
    }
    return root, snapshot, view, catalog, change


def test_small_patch_preserves_large_authored_array_and_newlines(tmp_path):
    root, snap, view, catalog, change = setup(tmp_path)
    result = expand_changes([change], ["large.h"], snap, view, catalog, [])
    assert result[0]["content"].encode() == (root / "large.h").read_bytes().replace(
        b"tier=2", b"tier=3"
    )
    assert len(str(change)) < 300
    assert capture_snapshot(root) == snap


@pytest.mark.parametrize(
    "tamper",
    [
        "hash",
        "missing",
        "ambiguous",
        "empty",
        "scope",
        "duplicate",
        "source_drift",
        "symlink",
    ],
)
def test_invalid_patch_is_rejected_without_file_effects(tmp_path, tamper):
    root, snap, view, catalog, change = setup(tmp_path)
    changes = [change]
    if tamper == "hash":
        change["base_sha256"] = "wrong"
    elif tamper == "missing":
        change["edits"][0]["old"] = "not found"
    elif tamper == "ambiguous":
        change["edits"][0]["old"] = "0x1234,"
    elif tamper == "empty":
        change["edits"][0]["old"] = ""
    elif tamper == "scope":
        change["path"] = "../escape"
    elif tamper == "duplicate":
        changes.append(dict(change))
    elif tamper == "source_drift":
        (view / "large.h").chmod(0o644)
        (view / "large.h").write_text("corrupted")
    else:
        (view / "large.h").unlink()
        (view / "large.h").symlink_to(root / "large.h")
    with pytest.raises((ValueError, OSError)):
        expand_changes(changes, ["large.h"], snap, view, catalog, [])
    assert capture_snapshot(root) == snap


@pytest.mark.parametrize("action", ["copy_text", "adapt_text"])
def test_frozen_import_and_metadata_adaptation(tmp_path, action):
    root, snap, view, catalog, _ = setup(tmp_path)
    change = {
        "path": "new.h",
        "base_sha256": None,
        "source": "large.h",
        "source_sha256": catalog["large.h"]["sha256"],
        "edits": [] if action == "copy_text" else [{"old": "tier=2", "new": "tier=3"}],
    }
    operation = {"source": "large.h", "destination": "new.h", "action": action}
    output = expand_changes([change], ["new.h"], snap, view, catalog, [operation])
    expected = (root / "large.h").read_bytes()
    if action == "adapt_text":
        expected = expected.replace(b"tier=2", b"tier=3")
    assert (
        hashlib.sha256(output[0]["content"].encode()).digest()
        == hashlib.sha256(expected).digest()
    )
    with pytest.raises(ValueError, match="manifest"):
        expand_changes([change], ["new.h"], snap, view, catalog, [])
    assert not (root / "new.h").exists()


def test_copy_cannot_silently_modify_source(tmp_path):
    _, snap, view, catalog, _ = setup(tmp_path)
    change = {
        "path": "new.h",
        "base_sha256": None,
        "source": "large.h",
        "source_sha256": catalog["large.h"]["sha256"],
        "edits": [{"old": "tier=2", "new": "tier=3"}],
    }
    with pytest.raises(ValueError, match="cannot alter"):
        expand_changes(
            [change],
            ["new.h"],
            snap,
            view,
            catalog,
            [{"source": "large.h", "destination": "new.h", "action": "copy_text"}],
        )
