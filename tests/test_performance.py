"""Bounded storage, evidence reuse, scheduling and interrupted-run regressions."""

import copy
import json
import random
import sqlite3
import string
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from test_graph_v2 import Runtime, coordinator, success

from architech_pipeline.artifacts import validate_producers
from architech_pipeline.config import WorkflowConfig
from architech_pipeline.evidence import capture_snapshot
from architech_pipeline.performance import (
    check_batches,
    planning_recommendation,
    semantic_payload,
    validate_parallel_groups,
)
from architech_pipeline.persistence import RunStore
from architech_pipeline.storage import CheckpointSerializer


def test_checkpoint_history_deduplicates_large_receipts_and_preserves_old_events(
    tmp_path,
):
    store = RunStore(tmp_path)
    data = "".join(random.Random(17).choices(string.ascii_letters, k=200_000))
    original = {
        "run_id": "r",
        "root": "/workspace",
        "worker_jobs": {"a": {"result": data}},
    }
    # Simulate a pre-optimization checkpoint, without migrating historical rows.
    with store._connect() as db:
        old = json.dumps(original)
        db.execute("INSERT INTO checkpoint VALUES (1, ?)", (old,))
        db.execute("INSERT INTO events(kind,payload) VALUES ('checkpoint', ?)", (old,))
    assert store.load() == original
    for step in range(25):
        state = {**original, "step": step}
        store.save(state, export=False)
    assert RunStore(tmp_path).load() == state
    with store._connect() as db:
        assert db.execute("SELECT payload FROM events WHERE id=1").fetchone()[0] == old
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 26
        new_events = db.execute(
            "SELECT sum(length(payload)) FROM events WHERE id>1"
        ).fetchone()[0]
        assert new_events < 25_000  # Not 25 additional copies of 200 KB.
        assert (
            db.execute("SELECT sum(length(body)) FROM objects").fetchone()[0] < 250_000
        )


def test_graph_serializer_reads_legacy_and_deduplicates_without_aliasing(tmp_path):
    store = RunStore(tmp_path)
    serde = CheckpointSerializer(store)
    value = {"run": {"blob": "large" * 20_000}, "tuple": (b"bytes", 2)}
    legacy = JsonPlusSerializer()
    assert serde.loads_typed(legacy.dumps_typed(value)) == legacy.loads_typed(
        legacy.dumps_typed(value)
    )
    encoded = serde.dumps_typed(value)
    assert serde.loads_typed(encoded) == value
    with store._connect() as db:
        before = db.execute("SELECT count(*) FROM objects").fetchone()[0]
    serde.dumps_typed(value)
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM objects").fetchone()[0] == before
    shared = {"blob": "data" * 20_000}
    decoded = serde.loads_typed(serde.dumps_typed([shared, shared]))
    decoded[0]["new"] = True
    assert "new" not in decoded[1]


def test_corrupt_or_missing_object_fails_closed(tmp_path):
    store = RunStore(tmp_path)
    store.save({"large": "x" * 10_000}, export=False)
    with store._connect() as db:
        db.execute("UPDATE objects SET body=?", (b"corrupt",))
    with pytest.raises(ValueError, match="integrity"):
        store.load()


def test_committed_receipt_survives_export_failure(tmp_path):
    store = RunStore(tmp_path)
    state = {
        "run_id": "r",
        "tasks": [],
        "worker_jobs": {"receipt": {"status": "completed"}},
    }
    with (
        patch.object(store, "_export", side_effect=OSError("disk failure")),
        pytest.raises(OSError),
    ):
        store.save(state)
    assert RunStore(tmp_path).load() == state
    assert store.metrics["saves"] == 1


def test_failed_transaction_cannot_publish_checkpoint_references(tmp_path):
    store = RunStore(tmp_path)
    store.save({"run_id": "old", "large": "old" * 5000}, export=False)
    with pytest.raises(ValueError, match="identity"):
        store.save({"run_id": "new", "large": "new" * 5000}, export=False)
    assert store.load()["run_id"] == "old"


def test_codex_context_skips_inline_reads_but_cached_view_still_checks_drift(tmp_path):
    root, store, worker = coordinator(tmp_path)
    run = worker.create("Feature")
    with patch(
        "architech_pipeline.graph.read_snapshot_files",
        side_effect=AssertionError("unneeded source read"),
    ):
        first = worker._context(run)
        assert first["files"] == {}
        assert worker._context(run) == first
    assert worker.performance["view_reuses"] == 1
    view = next((store.directory / "views").iterdir())
    (view / ".copilot-pipeline.toml").write_text("changed")
    with pytest.raises(ValueError, match="Frozen evidence"):
        worker._context(run)
    assert capture_snapshot(root) == run["candidate"]
    worker.close()


def test_source_drift_preflight_does_not_spend_a_worker_call(tmp_path):
    root, _, worker = coordinator(tmp_path)
    run = worker.create("Feature")
    (root / "new.py").write_text("external")
    with pytest.raises(ValueError, match="drift"):
        worker._worker(run, "code_reviewer", "Review", {})
    assert run["worker_calls"] == 0
    worker.close()


def result(duration=1):
    return {
        "argv": ["pytest"],
        "exit_code": 0,
        "stdout": "passed",
        "stderr": "",
        "outcome": "passed",
        "elapsed_seconds": duration,
    }


def test_review_reuse_ignores_only_command_duration_and_keeps_budgets(tmp_path):
    runtime = Runtime(1)
    _, store, worker = coordinator(tmp_path, runtime)
    run = worker.create("Feature")
    payload = {
        "candidate_id": run["candidate"]["id"],
        "criteria": ["works"],
        "results": [result()],
    }
    worker._worker(run, "code_reviewer", "Review", payload)
    changed = copy.deepcopy(payload)
    changed["results"][0]["elapsed_seconds"] = 99
    worker._worker(run, "code_reviewer", "Review", changed)
    assert len(runtime.calls) == run["worker_calls"] == 1
    worker.close()
    # Reuse survives a new coordinator and does not synthesize another receipt.
    from architech_pipeline.graph import Coordinator

    resumed = Coordinator(
        Path(run["root"]),
        store,
        config=WorkflowConfig(profile="simple"),
        runtime=runtime,
        runner=success,
    )
    run = store.load()
    resumed._worker(run, "code_reviewer", "Review", changed)
    assert run["worker_calls"] == 1
    changed["criteria"] = ["different"]
    resumed._worker(run, "code_reviewer", "Review", changed)
    assert run["worker_calls"] == 2
    changed["results"][0]["stdout"] = "different evidence"
    resumed._worker(run, "code_reviewer", "Review", changed)
    assert run["worker_calls"] == 3
    resumed.close()


def test_environment_change_cannot_silently_reuse_receipt(tmp_path, monkeypatch):
    _, _, worker = coordinator(tmp_path)
    run = worker.create("Feature")
    worker._worker(run, "code_reviewer", "Review", {})
    monkeypatch.setenv("DEVLOOP_TEST_ENV", "changed")
    with pytest.raises(RuntimeError, match="environment changed"):
        worker._worker(run, "code_reviewer", "Review", {})
    assert run["worker_calls"] == 1
    worker.close()


def test_incidental_filter_does_not_strip_requirement_fields():
    assert semantic_payload({"elapsed_seconds": 17}) == {"elapsed_seconds": 17}
    assert "elapsed_seconds" not in semantic_payload(result())


def test_baseline_missing_tool_stops_before_any_model_call(tmp_path):
    runtime = Runtime(1)
    _, store, worker = coordinator(
        tmp_path, runtime, runner=lambda *_a, **_k: (127, "", "missing tool")
    )
    out = worker.invoke(worker.create("Feature"))
    assert out["__interrupt__"][0].value["kind"] == "blocked"
    run = store.load()
    assert run["baseline_results"][0]["stderr"] == "missing tool"
    assert run["worker_calls"] == 0 and not runtime.calls
    worker.close()


def test_failed_checks_skip_reviewers_without_waiving_final_review(tmp_path):
    runtime = Runtime(1)
    root, _store, worker = coordinator(tmp_path, runtime)
    run = worker.create("Feature")
    worker.invoke(run)
    fail_once = True

    def runner(command, cwd, **kwargs):
        nonlocal fail_once
        if command == ["project-check"] and (root / "item1.py").exists() and fail_once:
            fail_once = False
            return 1, "real failure", ""
        return success(command, cwd, **kwargs)

    worker.runner = runner
    out = worker.invoke(response="Approved")
    assert out["run"]["pipeline_status"] == "completed"
    assert out["run"]["repair_count"] == 1
    roles = [role for role, _ in runtime.calls]
    assert roles.index("diagnostician") < roles.index("code_reviewer")
    assert (
        roles.count("code_reviewer") == 2
    )  # Repaired task and final integration scope.
    assert out["run"]["telemetry"]["reviews_skipped_failed_checks"] == 2
    worker.close()


def test_parallel_checks_require_explicit_independence_and_preserve_order(tmp_path):
    _, _, worker = coordinator(tmp_path)
    run = worker.create("Feature")
    specs = [
        {"argv": [name], "source": "project", "purpose": name}
        for name in ("one", "two", "three")
    ]
    run["verification"]["parallel_groups"] = [[["one"], ["two"]]]
    barrier = threading.Barrier(2)

    def runner(command, *_a, **_k):
        if command[0] in {"one", "two"}:
            barrier.wait(timeout=3)
        return 0, command[0], ""

    worker.runner = runner
    results = worker._checks(run, specs)
    assert [r["argv"] for r in results] == [["one"], ["two"], ["three"]]
    assert [len(b) for b in check_batches(specs, [])] == [1, 1, 1]
    worker.close()


@pytest.mark.parametrize(
    "groups", [[[["missing"], ["one"]]], [[["one"], ["one"]]], [[["one"]]], "all"]
)
def test_invalid_parallel_groups_fail_before_execution(groups):
    with pytest.raises((ValueError, TypeError)):
        validate_parallel_groups(groups, [["one"], ["two"]])


def test_lean_default_is_advisory_and_high_risk_is_flagged():
    assert WorkflowConfig().critique_mode == "lean"
    assert planning_recommendation("Document usage", {})["recommended_mode"] == "lean"
    assert (
        planning_recommendation("Migrate database schema and fix concurrency", {})[
            "recommended_mode"
        ]
        == "full"
    )


def test_artifacts_are_generated_before_reviews_and_reused_at_final_scope(tmp_path):
    runtime = Runtime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    producer = {
        "argv": ["render", "{artifact_dir}"],
        "outputs": ["preview.txt"],
        "scope": ["Mock preview, not device evidence"],
    }
    with (root / ".copilot-pipeline.toml").open("a") as handle:
        handle.write(
            "artifact_producers = " + json.dumps([producer]).replace(": ", " = ") + "\n"
        )
    # TOML inline tables use the same quoted keys/arrays but require equals.
    renders = []
    original = runtime.run

    def reviewed(role, instructions, payload):
        if role in {"code_reviewer", "acceptance_reviewer"}:
            assert renders and any(
                p.startswith("__artifacts__/") for p in payload["file_catalog"]
            )
        return original(role, instructions, payload)

    runtime.run = reviewed

    def runner(argv, cwd, **kwargs):
        if argv[0] == "render":
            renders.append(argv)
            Path(argv[1], "preview.txt").write_text("mock")
        return success(argv, cwd, **kwargs)

    worker.runner = runner
    out = worker.invoke(worker.create("Feature"))
    assert out["__interrupt__"][0].value["artifact_producers"] == [producer]
    out = worker.invoke(response="Approved")
    assert out["run"]["pipeline_status"] == "completed"
    assert len(renders) == 1
    assert len(store.load()["artifact_jobs"]) == 1
    worker.close()


def test_invalid_artifact_producer_rejected():
    with pytest.raises(ValueError):
        validate_producers(
            [{"argv": ["render"], "outputs": ["../escape"], "scope": ["mock"]}]
        )


def test_default_lean_planning_uses_six_calls_without_skipping_roles(tmp_path):
    runtime = Runtime(1)
    _, _, worker = coordinator(tmp_path, runtime)
    worker.config = WorkflowConfig(profile="review")
    out = worker.invoke(worker.create("Document usage"))
    assert out["__interrupt__"][0].value["kind"] == "approval"
    assert len(runtime.calls) == 6
    independent = [
        payload["stage"] for _role, payload in runtime.calls if "stage" in payload
    ]
    assert independent.count("independent") == 4
    assert independent.count("critique-1") == 1
    worker.close()


def artifact_project(tmp_path, *, interrupted=False, missing=False):
    runtime = Runtime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    with (root / ".copilot-pipeline.toml").open("a") as handle:
        handle.write(
            'artifact_producers = [{argv=["render", "{artifact_dir}"], outputs=["preview.txt"], scope=["mock"]}]\n'
        )
    calls = []

    def runner(argv, cwd, **kwargs):
        if argv[0] == "render":
            calls.append(argv)
            if interrupted:
                raise RuntimeError("producer interrupted")
            if not missing:
                Path(argv[1], "preview.txt").write_text("mock")
        return success(argv, cwd, **kwargs)

    worker.runner = runner
    worker.invoke(worker.create("Feature"))
    return root, store, worker, runtime, calls


def test_missing_artifact_stops_before_paid_review(tmp_path):
    _root, store, worker, runtime, calls = artifact_project(tmp_path, missing=True)
    out = worker.invoke(response="Approved")
    assert out["__interrupt__"][0].value["kind"] == "blocked"
    assert len(calls) == 1
    assert not any(role == "code_reviewer" for role, _ in runtime.calls)
    saved = store.load()
    assert all(r["outcome"] == "passed" for r in saved["verification_results"])
    assert saved["repair_count"] == 0
    worker.close()


def test_interrupted_artifact_does_not_repeat_commands_or_file_effects(tmp_path):
    root, store, worker, runtime, calls = artifact_project(tmp_path, interrupted=True)
    with pytest.raises(RuntimeError, match="producer interrupted"):
        worker.invoke(response="Approved")
    before = store.load()
    assert len(calls) == 1 and before["tasks"][0]["attempts"] == 1
    assert next(iter(before["artifact_jobs"].values()))["status"] == "pending"
    worker.close()
    from architech_pipeline.graph import Coordinator

    resumed = Coordinator(
        root,
        store,
        config=WorkflowConfig(profile="simple"),
        runtime=runtime,
        runner=success,
    )
    out = resumed.invoke()
    assert out["__interrupt__"][0].value["kind"] == "blocked"
    after = store.load()
    assert after["worker_calls"] == before["worker_calls"]
    assert after["repair_count"] == 0
    assert after["tasks"][0]["attempts"] == 1
    resumed.close()


def test_uncertain_review_cannot_retry_by_changing_duration(tmp_path):
    class Broken(Runtime):
        def run(self, *args):
            raise RuntimeError("unknown provider outcome")

    _, _, worker = coordinator(tmp_path, Broken())
    run = worker.create("Feature")
    with pytest.raises(RuntimeError, match="unknown provider"):
        worker._worker(run, "code_reviewer", "Review", {"results": [result()]})
    with pytest.raises(RuntimeError, match="Uncertain worker"):
        worker._worker(run, "code_reviewer", "Review", {"results": [result(99)]})
    assert run["worker_calls"] == 1
    worker.close()


def test_resume_reads_actual_legacy_langgraph_interrupts(tmp_path):
    from architech_pipeline.graph import Coordinator

    runtime = Runtime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    worker.graph.checkpointer.serde = JsonPlusSerializer()
    out = worker.invoke(worker.create("Feature"))
    assert out["__interrupt__"][0].value["kind"] == "approval"
    worker.close()
    resumed = Coordinator(
        root,
        store,
        config=WorkflowConfig(profile="simple"),
        runtime=runtime,
        runner=success,
    )
    out = resumed.invoke(response="Approved")
    assert out["run"]["pipeline_status"] == "completed"
    assert sum(role == "feature" for role, _ in runtime.calls) == 1
    with sqlite3.connect(store.directory / "graph.sqlite") as db:
        formats = {
            row[0] for row in db.execute("SELECT DISTINCT type FROM checkpoints")
        }
    assert "msgpack" in formats and "devloop-cas-v1" in formats
    resumed.close()


def test_explicit_artifact_retry_preserves_approval_changes_and_budgets(tmp_path):
    from architech_pipeline.artifacts import authorize_retry
    from architech_pipeline.graph import Coordinator

    root, store, worker, runtime, calls = artifact_project(tmp_path, interrupted=True)
    with pytest.raises(RuntimeError, match="producer interrupted"):
        worker.invoke(response="Approved")
    before = store.load()
    key = next(iter(before["artifact_jobs"]))
    worker.close()
    renders = []

    def runner(argv, cwd, **kwargs):
        if argv[0] == "render":
            renders.append(argv)
            Path(argv[1], "preview.txt").write_text("new mock")
        return success(argv, cwd, **kwargs)

    resumed = Coordinator(
        root,
        store,
        config=WorkflowConfig(profile="simple"),
        runtime=runtime,
        runner=runner,
    )
    prepared = authorize_retry(resumed, key)
    assert prepared["approval"] == before["approval"]
    assert prepared["worker_calls"] == before["worker_calls"]
    assert prepared["repair_count"] == 0
    with pytest.raises(ValueError, match="stale"):
        authorize_retry(resumed, key)
    out = resumed.invoke()
    assert out["run"]["pipeline_status"] == "completed"
    assert len(calls) == len(renders) == 1
    assert sum(role == "feature" for role, _ in runtime.calls) == 1
    assert len(out["run"]["artifact_jobs"]) == 2
    assert out["run"]["artifact_jobs"][key]["status"] == "pending"
    assert out["run"]["repair_count"] == 0
    resumed.close()
