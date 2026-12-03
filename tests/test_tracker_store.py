"""Durable tracking, candidate identity, and restart-safe write verification."""

import json
from unittest.mock import patch

import pytest

from architech_pipeline import evidence
from architech_pipeline.evidence import (
    apply_changes,
    capture_snapshot,
    read_snapshot_files,
    snapshot_diff,
)
from architech_pipeline.persistence import RunStore
from architech_pipeline.tracker import ready_tasks, render_master_plan, validate_tasks


def item(identifier="first", dependencies=None):
    return {
        "id": identifier,
        "title": identifier,
        "dependencies": dependencies or [],
        "allowed_paths": ["app.py"],
        "acceptance_criteria": ["Correct behavior"],
        "checks": [["pytest"]],
    }


def test_tasks_dependency_progress_and_restart_status():
    tasks = validate_tasks([item(), item("second", ["first"])])
    assert [task["id"] for task in ready_tasks(tasks)] == ["first"]
    tasks[0]["status"] = "completed"
    tasks[0]["attempts"] = 2
    tasks[0]["evidence"] = [{"candidate": "abc"}]
    tasks = validate_tasks(tasks)
    assert [task["id"] for task in ready_tasks(tasks)] == ["second"]
    assert tasks[0]["attempts"] == 2
    tasks[1]["status"] = "blocked"
    assert ready_tasks(tasks) == []


@pytest.mark.parametrize(
    "tasks",
    [
        [item(), item()],
        [item("a", ["missing"])],
        [item("a", ["b"]), item("b", ["a"])],
        [],
    ],
)
def test_invalid_task_graph(tasks):
    with pytest.raises(ValueError):
        validate_tasks(tasks)


@pytest.mark.parametrize(
    "path",
    [
        "../app.py",
        "/app.py",
        "a/../app.py",
        "*.py",
        ".env",
        ".env.local",
        ".git/config",
        "a/credentials.json",
        "a/key.pem",
        "a\\b.py",
    ],
)
def test_protected_plan_paths(path):
    task = item()
    task["allowed_paths"] = [path]
    with pytest.raises(ValueError):
        validate_tasks([task])


def test_restart_exact_state_and_exports(tmp_path):
    state = {
        "run_id": "run-1",
        "root": str(tmp_path / "workspace"),
        "pipeline_status": "paused",
        "retry_count": 2,
        "approved": True,
        "baseline": {"failures": ["old"]},
        "tasks": validate_tasks([item()]),
        "resume_command": "devloop --resume run-1",
    }
    state["tasks"][0]["status"] = "running"
    store = RunStore(tmp_path / "store")
    store.save(state)
    assert RunStore(tmp_path / "store").load() == state
    assert json.loads((store.directory / "report.json").read_text()) == state
    document = (store.directory / "master-plan.md").read_text()
    assert "0/1 completed" in document
    assert "running" in document and "devloop --resume run-1" in document
    assert "Acceptance criteria" in render_master_plan(state)
    with pytest.raises(ValueError, match="identity"):
        store.save({**state, "run_id": "other"})


def test_lease_excludes_second_store(tmp_path):
    first = RunStore(tmp_path)
    second = RunStore(tmp_path)
    with (
        first.lease(),
        pytest.raises(RuntimeError, match="Another process"),
        second.lease(),
    ):
        pytest.fail("Lease allowed concurrent access")
    with second.lease():
        assert second.path.exists()


def test_snapshot_binary_modes_exclusions_and_read_drift(tmp_path):
    (tmp_path / "app.py").write_text("before\n")
    (tmp_path / "image.bin").write_bytes(b"\xff\x00")
    (tmp_path / ".env").write_text("DO NOT READ")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("excluded")
    original_read = evidence._read_bytes

    def guard(path):
        assert path.name != ".env"
        return original_read(path)

    with patch.object(evidence, "_read_bytes", side_effect=guard):
        before = capture_snapshot(tmp_path)
    assert set(before["files"]) == {"app.py", "image.bin"}
    assert "__devloop_context_omissions__" in read_snapshot_files(tmp_path, before)
    (tmp_path / "app.py").write_text("after\n")
    after = capture_snapshot(tmp_path)
    assert snapshot_diff(before, after) == ["app.py"]
    with pytest.raises(ValueError, match="drift"):
        read_snapshot_files(tmp_path, before, ["app.py"])


@pytest.mark.parametrize("target", ["app.py", "."])
def test_snapshot_rejects_internal_and_directory_symlinks(tmp_path, target):
    (tmp_path / "app.py").write_text("a")
    (tmp_path / "link").symlink_to(tmp_path / target)
    with pytest.raises(ValueError, match="Symlink"):
        capture_snapshot(tmp_path)


def setup_write(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "a.py").write_text("a")
    (root / "b.py").write_text("b")
    return root, RunStore(tmp_path / "store")


def test_atomic_patch_replay_and_modes(tmp_path):
    root, store = setup_write(tmp_path)
    (root / "a.py").chmod(0o755)
    before = capture_snapshot(root)
    changes = [
        {"path": "a.py", "content": "new"},
        {"path": "b.py", "content": None},
        {"path": "nested/c.py", "content": "created"},
    ]
    allowed = [c["path"] for c in changes]
    after = apply_changes(root, changes, allowed, before, store, "op")
    assert after["files"]["a.py"]["mode"] == 0o755
    assert not (root / "b.py").exists()
    assert (
        apply_changes(root, changes, allowed, before, RunStore(store.directory), "op")
        == after
    )
    assert store.get_effect("op")["status"] == "completed"
    (root / "a.py").write_text("external edit")
    with pytest.raises(ValueError, match="Ambiguous|drift"):
        apply_changes(root, changes, allowed, before, store, "op")
    assert (root / "a.py").read_text() == "external edit"


def test_partial_write_reconciles_after_restart(tmp_path):
    root, store = setup_write(tmp_path)
    before = capture_snapshot(root)
    changes = [{"path": "a.py", "content": "A"}, {"path": "b.py", "content": "B"}]
    original_write = evidence._atomic_write

    def fail_second(target, content, mode):
        if target.name == "b.py":
            raise OSError("simulated process interruption")
        original_write(target, content, mode)

    with (
        patch.object(evidence, "_atomic_write", side_effect=fail_second),
        pytest.raises(OSError),
    ):
        apply_changes(root, changes, ["a.py", "b.py"], before, store, "op")
    assert (root / "a.py").read_text() == "A"
    assert store.get_effect("op")["status"] == "pending"
    apply_changes(
        root, changes, ["a.py", "b.py"], before, RunStore(store.directory), "op"
    )
    assert (root / "b.py").read_text() == "B"
    assert store.get_effect("op")["status"] == "completed"


def test_preflight_all_files_before_writes(tmp_path):
    root, store = setup_write(tmp_path)
    before = capture_snapshot(root)
    changes = [{"path": "a.py", "content": "A"}, {"path": ".env", "content": "secret"}]
    with pytest.raises(ValueError):
        apply_changes(root, changes, ["a.py"], before, store, "op")
    assert (root / "a.py").read_text() == "a"
    assert store.get_effect("op") is None
    with pytest.raises(ValueError, match="duplicate"):
        apply_changes(
            root, [{"path": "a.py", "content": "A"}] * 2, ["a.py"], before, store, "op"
        )


def test_unrelated_workspace_drift_rejected(tmp_path):
    root, store = setup_write(tmp_path)
    before = capture_snapshot(root)
    (root / "b.py").write_text("external")
    with pytest.raises(ValueError, match="drift"):
        apply_changes(
            root, [{"path": "a.py", "content": "A"}], ["a.py"], before, store, "op"
        )
    assert (root / "a.py").read_text() == "a"


def test_store_within_workspace_is_rejected(tmp_path):
    root, _store = setup_write(tmp_path)
    before = capture_snapshot(root)
    store = RunStore(root / "state")
    with pytest.raises(ValueError, match="outside"):
        apply_changes(root, [], [], before, store, "op")


def test_operation_journal_rejects_changed_intent(tmp_path):
    store = RunStore(tmp_path)
    store.begin_effect("x", {"command": "first"})
    assert RunStore(tmp_path).get_effect("x")["status"] == "pending"
    with pytest.raises(ValueError, match="different intent"):
        store.begin_effect("x", {"command": "other"})
    with pytest.raises(ValueError, match="unknown"):
        store.finish_effect("missing", {})


def test_snapshot_context_limit_signals_omission(tmp_path):
    (tmp_path / "large.txt").write_text("x" * 1_000_001)
    content = read_snapshot_files(tmp_path, capture_snapshot(tmp_path))
    assert "large.txt" not in content
    assert "large.txt" in content["__devloop_context_omissions__"]


def test_interrupted_patch_with_external_third_state_is_not_overwritten(tmp_path):
    root, store = setup_write(tmp_path)
    before = capture_snapshot(root)
    changes = [{"path": "a.py", "content": "A"}, {"path": "b.py", "content": "B"}]
    original_write = evidence._atomic_write

    def fail_second(target, content, mode):
        if target.name == "b.py":
            raise OSError("interrupted")
        original_write(target, content, mode)

    with (
        patch.object(evidence, "_atomic_write", side_effect=fail_second),
        pytest.raises(OSError),
    ):
        apply_changes(root, changes, ["a.py", "b.py"], before, store, "op")
    (root / "b.py").write_text("user work")
    with pytest.raises(ValueError, match="Ambiguous"):
        apply_changes(root, changes, ["a.py", "b.py"], before, store, "op")
    assert (root / "b.py").read_text() == "user work"


def test_parent_conflicts_preflight_entire_patch(tmp_path):
    root, store = setup_write(tmp_path)
    before = capture_snapshot(root)
    changes = [
        {"path": "a.py", "content": "A"},
        {"path": "new", "content": "file"},
        {"path": "new/child", "content": "child"},
    ]
    with pytest.raises(ValueError, match="conflicting"):
        apply_changes(root, changes, [c["path"] for c in changes], before, store, "op")
    assert (root / "a.py").read_text() == "a"
    assert store.get_effect("op") is None


def test_patch_rejects_symlink_parent(tmp_path):
    root, store = setup_write(tmp_path)
    before = capture_snapshot(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="Symlink"):
        apply_changes(
            root,
            [{"path": "link/new.py", "content": "no"}],
            ["link/new.py"],
            before,
            store,
            "op",
        )
    assert not (outside / "new.py").exists()


def test_schema_version_rejected(tmp_path):
    import sqlite3

    store = RunStore(tmp_path)
    with sqlite3.connect(store.path) as db:
        db.execute("PRAGMA user_version=2")
    with pytest.raises(ValueError, match="schema"):
        RunStore(tmp_path)


def test_workspace_lease_excludes_different_runs(tmp_path):
    from architech_pipeline.persistence import workspace_lease

    root = tmp_path / "workspace"
    root.mkdir()
    first, second = RunStore(tmp_path / "run1"), RunStore(tmp_path / "run2")
    with (
        workspace_lease(root),
        first.lease(),
        second.lease(),
        pytest.raises(RuntimeError, match="workspace"),
        workspace_lease(root),
    ):
        pytest.fail("Different run bypassed workspace lease")
    with workspace_lease(root):
        assert root.is_dir()


def test_workspace_lease_uses_canonical_root_and_allows_other_workspace(tmp_path):
    from architech_pipeline.persistence import workspace_lease

    root, other = tmp_path / "one", tmp_path / "two"
    root.mkdir()
    other.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with (
        workspace_lease(root),
        workspace_lease(other),
        pytest.raises(RuntimeError),
        workspace_lease(alias),
    ):
        pytest.fail("Symlink alias bypassed canonical lock")


@pytest.mark.parametrize(
    "changes",
    [
        {"manual_checks": "Passed"},
        {"manual_checks": [True]},
        {"status": True},
        {"attempts": True},
        {"checks": [["pytest", "bad\x00arg"]]},
    ],
)
def test_task_rejects_malformed_control_fields(changes):
    with pytest.raises(ValueError):
        validate_tasks([{**item(), **changes}])


def test_masterplan_exposes_execution_budgets_and_stale_evidence():
    state = {
        "run_id": "r",
        "next": "verify",
        "current_task": "first",
        "repair_count": 2,
        "planning_calls": 3,
        "diagnosis_calls": 1,
        "worker_calls": 7,
        "tasks": [{**item(), "evidence_stale": True}],
    }
    document = render_master_plan(state)
    for expected in (
        "Stage: verify",
        "Current task: first",
        "Global repair count: 2",
        "Planning calls: 3",
        "Diagnosis calls: 1",
        "Worker calls: 7",
        "Evidence stale: True",
    ):
        assert expected in document
