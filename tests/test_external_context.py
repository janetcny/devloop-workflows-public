"""External files are explicit, frozen, citable references with no write authority."""

import json

import pytest

from architech_pipeline.context import freeze_external_evidence
from architech_pipeline.discussion import validate_evidence_reference
from architech_pipeline.evidence import (
    capture_snapshot,
    merge_snapshots,
    prepare_snapshot_view,
)
from architech_pipeline.persistence import RunStore


def manifest(tmp_path, sources):
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "files": [
                    {
                        "id": f"file{index}",
                        "source": str(source),
                        "description": "Explicit operator reference",
                    }
                    for index, source in enumerate(sources)
                ],
            }
        )
    )
    return path


def test_external_text_and_binary_are_frozen_citable_and_do_not_change_project(
    tmp_path,
):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("original\n")
    document = tmp_path / "approved.txt"
    document.write_text("Approved direction, not execution approval\nsecond line\n")
    image = tmp_path / "image.png"
    image.write_bytes(b"\x89PNG\x00\xff")
    store = RunStore(tmp_path / "run")
    snapshot = capture_snapshot(root)
    bundle = freeze_external_evidence(manifest(tmp_path, [document, image]), store)
    document.write_text("Newer author edit must not change frozen evidence")
    view = tmp_path / "view"
    catalog = prepare_snapshot_view(
        root, snapshot, view, extras=[(bundle["directory"], bundle["snapshot"])]
    )
    assert (
        (view / "__context__/file0/approved.txt")
        .read_text()
        .startswith("Approved direction")
    )
    assert (view / "__context__/file1/image.png").read_bytes() == image.read_bytes()
    validate_evidence_reference(
        "__context__/file0/approved.txt:2", {"files": {}, "file_catalog": catalog}
    )
    validate_evidence_reference(
        "__context__/file1/image.png", {"files": {}, "file_catalog": catalog}
    )
    assert capture_snapshot(root) == snapshot
    assert bundle["provenance"]["__context__/file0/approved.txt"]["source"] == str(
        document
    )
    assert not (root / "__context__").exists()


@pytest.mark.parametrize("name", [".env", "auth.json", "id_rsa", "private.key"])
def test_credentials_are_rejected_before_capture(tmp_path, name):
    source = tmp_path / name
    source.write_text("synthetic credential")
    with pytest.raises(ValueError, match="Protected"):
        freeze_external_evidence(
            manifest(tmp_path, [source]), RunStore(tmp_path / "run")
        )


def test_symlinks_and_duplicate_ids_are_rejected(tmp_path):
    source = tmp_path / "plan.txt"
    source.write_text("plan")
    link = tmp_path / "link.txt"
    link.symlink_to(source)
    store = RunStore(tmp_path / "run")
    with pytest.raises(ValueError, match="symlink"):
        freeze_external_evidence(manifest(tmp_path, [link]), store)
    path = manifest(tmp_path, [source, source])
    data = json.loads(path.read_text())
    data["files"][1]["id"] = "file0"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Duplicate"):
        freeze_external_evidence(path, store)


def test_tampered_frozen_evidence_is_rejected(tmp_path):
    source = tmp_path / "plan.txt"
    source.write_text("original")
    store = RunStore(tmp_path / "run")
    path = manifest(tmp_path, [source])
    bundle = freeze_external_evidence(path, store)
    frozen = (
        store.directory / "evidence" / bundle["id"] / "files/__context__/file0/plan.txt"
    )
    frozen.write_text("tampered")
    with pytest.raises(ValueError, match="changed"):
        freeze_external_evidence(path, store)


def test_context_namespace_cannot_shadow_project_inputs(tmp_path):
    first = {"files": {"__context__/doc/plan.txt": {"size": 1}}}
    with pytest.raises(ValueError, match="collides"):
        merge_snapshots(first, first)


def test_directories_and_relative_sources_are_rejected(tmp_path):
    store = RunStore(tmp_path / "run")
    with pytest.raises(ValueError, match="regular file"):
        freeze_external_evidence(manifest(tmp_path, [tmp_path]), store)
    with pytest.raises(ValueError, match="absolute"):
        freeze_external_evidence(manifest(tmp_path, ["relative.txt"]), store)


def test_hash_pinned_source_cannot_change_between_manifest_and_capture(tmp_path):
    source = tmp_path / "plan.txt"
    source.write_text("new version")
    path = manifest(tmp_path, [source])
    data = json.loads(path.read_text())
    data["files"][0]["expected_sha256"] = "0" * 64
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="changed before capture"):
        freeze_external_evidence(path, RunStore(tmp_path / "run"))
