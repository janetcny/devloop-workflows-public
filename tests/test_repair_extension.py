"""Explicit extensions preserve exhausted-run evidence and reject unrelated drift."""

import copy
import hashlib
import json
from pathlib import Path

import pytest
from test_graph_v2 import Runtime, coordinator, success

from architech_pipeline import graph as graph_module
from architech_pipeline.cli import main
from architech_pipeline.config import WorkflowConfig
from architech_pipeline.evidence import capture_snapshot, snapshot_diff


def source_hashes():
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(graph_module.__file__).parent.glob("*.py"))
    }


def exhausted(tmp_path):
    def failed_check(argv, root, **kwargs):
        return (1, "defect", "") if argv[0] == "item-check" else success(argv, root)

    runtime = Runtime(1)
    root, store, worker = coordinator(
        tmp_path, runtime, runner=failed_check, max_repairs=0
    )
    worker.invoke(worker.create("Feature"))
    result = worker.invoke(response="Approved")
    assert result["__interrupt__"][0].value["kind"] == "blocked"
    run = store.load()
    packet = {
        "run_id": run["run_id"], "candidate_id": run["candidate"]["id"],
        "plan_digest": run["plan_digest"],
        "previous_fingerprint": run["coordinator_fingerprint"],
        "expected_limit": 0, "expected_spent": 0, "extra_repairs": 3,
        "reason": "Operator explicitly authorizes three more repairs",
        "source_hashes": source_hashes(), "workspace_updates": {},
    }
    return root, store, worker, runtime, packet


def manifest(tmp_path, packet):
    path = tmp_path / "extension.json"
    path.write_text(json.dumps(packet))
    return path


def test_exhausted_run_resumes_with_original_approval_and_spent_counters(tmp_path):
    _root, store, worker, runtime, packet = exhausted(tmp_path)
    try:
        before = store.load()
        with store.lease():
            worker.extend_repair_budget(manifest(tmp_path, packet))
        after = store.load()
        for key in (
            "approval", "tasks", "plan_digest", "worker_jobs", "worker_calls",
            "planning_calls", "diagnosis_calls", "repair_count", "baseline_results",
            "candidate", "error_log",
        ):
            assert after[key] == before[key]
        assert after["workflow"]["max_repairs"] == 3
        assert after["next"] == "diagnose"
        assert after["history"][-1]["repair_budget_extension"]["spent_repairs"] == 0
        assert worker.config.max_repairs == 3
        assert worker.graph.get_state({"configurable": {"thread_id": after["run_id"]}}).next == ("diagnose",)
        calls_before = list(runtime.calls)
        with pytest.raises(ValueError):
            worker.extend_repair_budget(manifest(tmp_path, packet))
        assert runtime.calls == calls_before
        worker.runner = success
        result = worker.invoke()
        assert result["run"]["pipeline_status"] == "completed"
        assert result["run"]["repair_count"] == 1
        assert result["run"]["approval"] == before["approval"]
    finally:
        worker.close()


@pytest.mark.parametrize("tamper", [
    "reason", "extra", "boolean", "limit", "spent", "run", "candidate",
    "plan", "fingerprint", "sources", "drift", "effect", "worker",
])
def test_invalid_extension_does_not_modify_checkpoint(tmp_path, tamper):
    root, store, worker, runtime, packet = exhausted(tmp_path)
    try:
        if tamper == "reason":
            packet["reason"] = " "
        elif tamper == "extra":
            packet["extra_repairs"] = 21
        elif tamper == "boolean":
            packet["extra_repairs"] = True
        elif tamper in {"limit", "spent"}:
            packet[f"expected_{tamper}"] = 1
        elif tamper == "sources":
            packet["source_hashes"]["graph.py"] = "wrong"
        elif tamper == "drift":
            (root / "item1.py").write_text("unapproved edits")
        elif tamper == "effect":
            store.begin_effect("uncertain", {"unresolved": True})
        elif tamper == "worker":
            state = store.load()
            state["worker_jobs"]["uncertain"] = {"status": "pending"}
            config = {"configurable": {"thread_id": state["run_id"]}}
            worker.graph.update_state(config, {"run": state}, as_node="diagnose")
            store.save(state)
        else:
            field = {"run": "run_id", "candidate": "candidate_id", "plan": "plan_digest", "fingerprint": "previous_fingerprint"}[tamper]
            packet[field] = "wrong"
        before = store.load()
        calls_before = list(runtime.calls)
        with pytest.raises(ValueError):
            worker.extend_repair_budget(manifest(tmp_path, packet))
        assert store.load() == before
        assert runtime.calls == calls_before
    finally:
        worker.close()


def test_audited_source_and_workspace_migration_keeps_task_effects(tmp_path):
    root, store, worker, _runtime, packet = exhausted(tmp_path)
    try:
        before = store.load()
        # Model the old graph.py preimage without modifying installed sources.
        old_sources = source_hashes()
        old_sources["graph.py"] = "0" * 64
        old_fingerprint = graph_module.digest(old_sources)
        before["coordinator_fingerprint"] = old_fingerprint
        config = {"configurable": {"thread_id": before["run_id"]}}
        worker.graph.update_state(config, {"run": before}, as_node="diagnose")
        store.save(before)
        path = root / "tests" / "test_repair_extension.py"
        path.parent.mkdir()
        path.write_text("# explicitly audited recovery test\n")
        current = capture_snapshot(root)
        packet.update(previous_fingerprint=old_fingerprint, source_hashes=old_sources)
        packet["workspace_updates"] = {
            relative: {
                "before": before["candidate"]["files"].get(relative),
                "after": current["files"].get(relative),
            }
            for relative in snapshot_diff(before["candidate"], current)
        }
        worker.extend_repair_budget(manifest(tmp_path, packet))
        after = store.load()
        assert after["coordinator_fingerprint"] == graph_module.coordinator_fingerprint()
        assert after["candidate"] == current
        assert after["approval"] == before["approval"]
        assert after["tasks"] == before["tasks"]
        assert after["worker_jobs"] == before["worker_jobs"]
        assert (root / "item1.py").read_text() == "VALUE = 1\n"
        assert after["operator_authorizations"][-1]["workspace_updates"] == packet["workspace_updates"]
    finally:
        worker.close()


def test_prepare_only_cli_extends_without_model_calls(tmp_path):
    _root, store, worker, runtime, packet = exhausted(tmp_path)
    worker.close()
    before = copy.deepcopy(runtime.calls)
    assert main([
        "--resume", str(store.directory), "--extend-repair-budget",
        str(manifest(tmp_path, packet)), "--prepare-only",
    ], runtime=runtime) == 2
    assert runtime.calls == before
    assert store.load()["workflow"]["max_repairs"] == 3
    assert store.load()["repair_count"] == 0


@pytest.mark.parametrize("extra", [[], ["--status", "saved"], ["--profile", "review"]])
def test_cli_extension_rejects_unrelated_actions(extra):
    args = ["--extend-repair-budget", "audit.json"]
    if extra:
        args += ["--resume", "saved", *extra]
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2


def test_config_default_stays_bounded_and_higher_limits_are_explicit():
    assert WorkflowConfig().max_repairs == 3
    assert WorkflowConfig(max_repairs=12).max_repairs == 12
    with pytest.raises(ValueError):
        WorkflowConfig(max_repairs=101)


@pytest.mark.parametrize("tamper", [None, "limit", "spent", "missing", "boolean", "not_exhausted"])
def test_diagnosis_only_extension_preserves_repairs_and_spent_calls(tmp_path, tamper):
    from dataclasses import replace

    _root, store, worker, runtime, packet = exhausted(tmp_path)
    try:
        worker.config = replace(worker.config, max_repairs=12)
        before = store.load()
        before.update(workflow=worker.config.to_dict(), repair_count=8, diagnosis_calls=8)
        if tamper == "not_exhausted":
            before["diagnosis_calls"] = 7
        config = {"configurable": {"thread_id": before["run_id"]}}
        worker.graph.update_state(config, {"run": before}, as_node="diagnose")
        store.save(before)
        packet.update(
            expected_limit=12, expected_spent=8, extra_repairs=0,
            extra_diagnoses=4, expected_diagnosis_limit=8,
            expected_diagnosis_spent=before["diagnosis_calls"],
        )
        if tamper in {"limit", "spent"}:
            packet[f"expected_diagnosis_{tamper}"] = 9
        elif tamper == "missing":
            del packet["expected_diagnosis_spent"]
        elif tamper == "boolean":
            packet["extra_diagnoses"] = True
        calls = list(runtime.calls)
        path = manifest(tmp_path, packet)
        if tamper:
            with pytest.raises(ValueError):
                worker.extend_repair_budget(path)
            assert store.load() == before
        else:
            worker.extend_repair_budget(path)
            after = store.load()
            assert after["workflow"]["diagnosis_call_limit"] == 12
            assert after["workflow"]["max_repairs"] == 12
            for key in ("approval", "tasks", "worker_jobs", "worker_calls", "repair_count", "diagnosis_calls"):
                assert after[key] == before[key]
            audit = after["operator_authorizations"][-1]
            assert (audit["previous_diagnosis_limit"], audit["new_diagnosis_limit"], audit["spent_diagnoses"]) == (8, 12, 8)
            with pytest.raises(ValueError):
                worker.extend_repair_budget(path)
        assert runtime.calls == calls
    finally:
        worker.close()
