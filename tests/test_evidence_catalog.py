"""A bounded prompt must not truncate the frozen workspace or evidence catalog."""

from pathlib import Path

import pytest

from architech_pipeline.discussion import DiscussionService, validate_evidence_reference
from architech_pipeline.evidence import (
    capture_snapshot,
    prepare_snapshot_view,
    read_snapshot_files,
)


def workspace(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "src/game").mkdir(parents=True)
    return root


def test_small_source_is_not_starved_by_alphabetically_earlier_generated_text(tmp_path):
    root = workspace(tmp_path)
    (root / "a-generated.h").write_text("x" * 999_999)
    (root / "src/game/recipes.h").write_text("recipe\n" * 100)
    inline = read_snapshot_files(root, capture_snapshot(root))
    assert "src/game/recipes.h" in inline
    assert "a-generated.h" not in inline


def test_omitted_text_remains_in_complete_view_and_resolves_with_real_line_bounds(
    tmp_path,
):
    root = workspace(tmp_path)
    text = "recipe\n" * 150_000
    (root / "src/game/recipes.h").write_text(text)
    (root / "image.bin").write_bytes(b"\xff\x00")
    (root / ".env").write_text("excluded synthetic credential")
    snapshot = capture_snapshot(root)
    view = tmp_path / "view"
    catalog = prepare_snapshot_view(root, snapshot, view)
    inline = read_snapshot_files(view, snapshot)
    assert "src/game/recipes.h" not in inline
    assert (view / "src/game/recipes.h").read_text() == text
    assert (view / "image.bin").read_bytes() == b"\xff\x00"
    assert not (view / ".env").exists()
    assert capture_snapshot(view) == snapshot
    context = {"files": inline, "file_catalog": catalog}
    validate_evidence_reference("src/game/recipes.h:71", context)
    validate_evidence_reference("image.bin", context)
    with pytest.raises(ValueError, match="line outside"):
        validate_evidence_reference("src/game/recipes.h:150001", context)
    with pytest.raises(ValueError, match="line outside"):
        validate_evidence_reference("image.bin:1", context)
    with pytest.raises(ValueError, match="absent"):
        validate_evidence_reference("__devloop_context_omissions__", context)


@pytest.mark.parametrize("edit", ["source", "view"])
def test_changed_sources_or_cached_views_are_never_accepted(tmp_path, edit):
    root = workspace(tmp_path)
    (root / "src/game/recipes.h").write_text("original\n")
    snapshot = capture_snapshot(root)
    view = tmp_path / "view"
    prepare_snapshot_view(root, snapshot, view)
    target = root if edit == "source" else view
    (target / "src/game/recipes.h").write_text("changed\n")
    with pytest.raises(ValueError, match="drift|changed"):
        prepare_snapshot_view(root, snapshot, view)


def test_line_reference_requires_contents_available_to_the_worker():
    context = {
        "files": {},
        "file_catalog": {
            "omitted.py": {"kind": "text", "line_count": 10, "content_available": False}
        },
    }
    with pytest.raises(ValueError, match="unavailable"):
        validate_evidence_reference("omitted.py:1", context)


def test_full_catalog_does_not_make_unrecorded_commands_valid():
    context = {
        "files": {},
        "file_catalog": {"src/game/recipes.h": {"kind": "text", "line_count": 100}},
    }
    with pytest.raises(ValueError, match="absent"):
        validate_evidence_reference("command:cat src/game/recipes.h", context)
    with pytest.raises(ValueError, match="absent"):
        validate_evidence_reference("invented.h", context)


def test_four_reviewers_can_cite_non_inline_snapshot_files():
    class Runtime:
        def run(self, role, instructions, payload):
            return {
                "approach": role,
                "findings": [
                    {
                        "statement": "Recipe declarations are present",
                        "kind": "observed",
                        "evidence": ["src/game/recipes.h:71"],
                    }
                ],
                "objections": [],
            }

    result = DiscussionService(Runtime(), {"critique_rounds": 0}).run(
        "feature",
        {
            "files": {},
            "file_catalog": {"src/game/recipes.h": {"kind": "text", "line_count": 100}},
        },
    )
    assert result["status"] == "ready"
    assert len(result["assessments"]) == 4


def test_partial_view_construction_leaves_no_publishable_directory(
    tmp_path, monkeypatch
):
    root = workspace(tmp_path)
    (root / "src/game/recipes.h").write_text("source\n")
    snapshot = capture_snapshot(root)
    view = tmp_path / "view"
    original = Path.write_bytes

    def interrupted(path, data):
        if path.name == "recipes.h":
            raise OSError("Simulated write interruption")
        return original(path, data)

    monkeypatch.setattr(Path, "write_bytes", interrupted)
    with pytest.raises(OSError, match="interruption"):
        prepare_snapshot_view(root, snapshot, view)
    assert not view.exists()
    assert not list(tmp_path.glob(".snapshot-*"))
