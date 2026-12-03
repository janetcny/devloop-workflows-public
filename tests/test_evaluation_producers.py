"""Real producer/export integration with scripted workers; no live benchmarks.

Human responses below belong only to disposable test runs. The evaluator receives
unaltered exports and separately bound observer evidence, never a coordinator.
"""

import copy
import hashlib
import json
import socket
import subprocess
from pathlib import Path

import pytest

from architech_pipeline import graph as graph_module
from architech_pipeline import legacy
from architech_pipeline.config import WorkflowConfig
from architech_pipeline.graph import Coordinator
from architech_pipeline.persistence import RunStore
from tools import devloop_evaluation as adapter

GOOD = "VALUE = 1\n"
BAD = "VALUE = 0\n"


def digest_bytes(value):
    return hashlib.sha256(value).hexdigest()


def project(root):
    root.mkdir()
    (root / ".copilot-pipeline.toml").write_text(
        '[verification]\ncommands = [["project-check"]]\n', encoding="utf-8"
    )


def forbidden(*args, **kwargs):
    pytest.fail("Offline evaluation attempted an execution or provider effect")


class ScriptedBackend:
    """Exercise the linear CLI's actual Codex dispatch without auth or a model."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.executions = 0
        self.auth_checks = 0

    def check_auth(self, root):
        self.auth_checks += 1

    def generate(self, root, system, prompt, *, writable):
        if not writable:
            contract = {
                "commands": [{"argv": ["feature-check"], "purpose": "Feature works"}],
                "manual_checks": ["Observe device"] if self.scenario == "manual" else [],
                "baseline_policy": "require_clean",
            }
            return "Implement feature.\n```verification\n" + json.dumps(contract) + "\n```"
        self.executions += 1
        if self.scenario == "interrupted":
            raise KeyboardInterrupt("test-local execution interruption")
        content = BAD if self.scenario == "mismatch" else GOOD
        (root / "feature.py").write_text(content, encoding="utf-8")
        return "Implemented feature"


class ScriptedRuntime:
    """Only worker proposals are mocked; graph transitions and writes are real."""

    def __init__(self, scenario="normal", count=1):
        self.scenario = scenario
        self.count = count
        self.calls = []

    def run(self, role, instructions, payload):
        self.calls.append(role)
        if instructions.startswith("Synthesize"):
            return {
                "plan": "Implement and verify the requested feature.",
                "tasks": [
                    {
                        "id": f"T{index}",
                        "title": f"Feature {index}",
                        "dependencies": [f"T{index - 1}"] if index > 1 else [],
                        "allowed_paths": ["feature.py" if index == 1 else "second.py"],
                        "acceptance_criteria": ["Feature works"],
                        "checks": [["feature-check", str(index)]],
                        "specialist": "feature",
                    }
                    for index in range(1, self.count + 1)
                ],
                "commands": [{"argv": ["feature-check"], "purpose": "Final feature check"}],
                "manual_checks": ["Observe device"] if self.scenario == "manual" else [],
                "baseline_policy": "require_clean",
                "objection_resolutions": [],
                "file_operations": [],
            }
        if "Assess the proposed work" in instructions:
            return {"approach": "Independent test assessment", "findings": [], "objections": []}
        if role in {"code_reviewer", "acceptance_reviewer"}:
            return {"passed": True, "findings": []}
        if role == "diagnostician":
            return {"route": "repair_implementation", "task_id": "T1", "reason": "Repair failed check"}
        assert role == "feature"
        return {
            "changes": [{
                "path": payload["item"]["allowed_paths"][0],
                "content": BAD if self.scenario == "mismatch" else GOOD,
            }],
            "summary": "Implemented feature",
        }


def runner_for(root, scenario):
    calls = []
    failures = []

    def runner(command, cwd, **kwargs):
        assert Path(cwd) == root
        assert kwargs["timeout_seconds"] > 0
        calls.append(list(command))
        implemented = (root / "feature.py").exists()
        if implemented and (
            scenario in {"exhausted", "timeout"}
            or (scenario == "repair" and not failures)
        ):
            code = 124 if scenario == "timeout" else 1
            failures.append(code)
            return code, "partial tool output", "Timed out after 300s." if code == 124 else "broken"
        return 0, "passed", ""

    return runner, calls, failures


def linear_export(monkeypatch, tmp_path, scenario):
    root = tmp_path / "project"
    project(root)
    backend = ScriptedBackend(scenario)

    class Backend(ScriptedBackend):
        def __new__(cls):
            return backend

        def __init__(self):
            # The singleton was initialized above with this scenario. CLI
            # construction must preserve its counters and scripted behavior.
            pass

    # isinstance in ask_model must see the same class as the factory result.
    backend.__class__ = Backend
    runner, calls, failures = runner_for(root, scenario)
    answers = iter(("Approved", "Pending") if scenario == "manual" else ("Approved",))

    def response(prompt):
        if scenario == "approval":
            raise EOFError("test-local pending approval")
        return next(answers)

    report = tmp_path / "linear-report.json"
    monkeypatch.chdir(root)
    monkeypatch.setattr(legacy, "CodexBackend", Backend)
    monkeypatch.setattr(legacy, "run_process", runner)
    monkeypatch.setattr("builtins.input", response)
    code = legacy.main(["Feature", "--backend", "codex", "--report", str(report)])
    assert backend.auth_checks == 1
    assert report.exists()
    return root, report, code, backend, calls, failures


def tracked_worker(root, store, runtime, runner, config):
    return Coordinator(root, store, config=config, runtime=runtime, runner=runner)


def sidecar_for(root, source, identity):
    """The test observer hashes the actual artifact and copies a retained check.

    These are declared test observations, not authenticated live evidence. Missing
    final checks/artifacts remain absent; baseline checks are never substituted.
    """
    contract = {
        "schema_version": 1,
        "contract_id": "feature-acceptance",
        "requirements": [
            {"id": "check", "predicate": "check_pass", "argv": ["feature-check"]},
            {"id": "artifact", "predicate": "artifact_sha256", "artifact_id": "feature.py",
             "sha256": digest_bytes(GOOD.encode())},
        ],
    }
    sidecar = {
        "schema_version": 1,
        "attempt_id": identity,
        "metadata": {
            "scenario_id": identity, "category": "producer-integration", "variant": "mock",
            "repetition": 1, "split": "held_out", "execution_mode": "simulated",
            "model_version": "scripted-v1", "prompt_version": "fixture-v1",
            "code_version": "fixture-v1", "environment_version": "offline-v1",
        },
        "acceptance_contract": contract,
        "observers": [{"producer_id": "test-observer", "role": "external_observer"}],
        "observations": [],
    }

    def observe(requirement, kind, observed, reference):
        row = {
            "requirement_id": requirement, "producer_id": "test-observer",
            "evidence_kind": kind, "attempt_id": identity,
            "report_sha256": adapter.canonical_digest(source), "observed": observed,
            "source_receipt": {"reference": reference, "sha256": adapter.canonical_digest(observed)},
        }
        if source.get("candidate", {}).get("id"):
            row["candidate_id"] = source["candidate"]["id"]
        sidecar["observations"].append(row)

    for index, receipt in enumerate(source.get("verification_results", [])):
        if receipt["argv"] == ["feature-check"]:
            observe("check", "check_pass", copy.deepcopy(receipt), f"/verification_results/{index}")
    artifact = root / "feature.py"
    if artifact.exists():
        observe("artifact", "artifact_sha256", {
            "artifact_id": "feature.py", "exists": True, "sha256": digest_bytes(artifact.read_bytes()),
        }, "test-observer:artifact")
    return sidecar


def evaluate_export(monkeypatch, capsys, root, report, identity, workflow):
    raw = report.read_bytes()
    source = json.loads(raw)
    sidecar = sidecar_for(root, source, identity)
    metadata_path = report.parent / f"{identity}-observer.json"
    metadata_path.write_text(json.dumps(sidecar), encoding="utf-8")
    record = adapter.load_report(
        report, workflow=workflow, attempt_id=identity, metadata=sidecar["metadata"],
        acceptance_contract=sidecar["acceptance_contract"], observations=sidecar["observations"],
        observers=sidecar["observers"],
    )
    capsys.readouterr()
    # An evaluation command must be inert even though producers are importable.
    with monkeypatch.context() as guard:
        guard.setattr(Coordinator, "__init__", forbidden)
        guard.setattr(legacy, "build_pipeline", forbidden)
        guard.setattr(legacy, "run_process", forbidden)
        guard.setattr(socket, "create_connection", forbidden)
        guard.setattr(subprocess, "Popen", forbidden)
        assert adapter.main([
            "evaluate", "--report", str(report), "--metadata", str(metadata_path),
            "--workflow", workflow,
        ]) == 0
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["exit_code"] == 0
    assert result["record"] == record
    assert output.err and "Traceback" not in output.err
    assert report.read_bytes() == raw
    assert record["source"]["raw_file_sha256"] == digest_bytes(raw)
    assert record["source"]["report_sha256"] == adapter.canonical_digest(source)
    assert record["acceptance_details"]["current_candidate_id"] == source.get("candidate", {}).get("id")
    for name in ("provider_requests", "input_tokens", "output_tokens", "total_cost",
                 "end_to_end_seconds", "active_execution_seconds", "human_waiting_seconds",
                 "human_rescues", "plan_approvals", "manual_confirmations"):
        assert record["metrics"][name]["value"] is None
    return source, record, sidecar


@pytest.mark.parametrize("scenario,exit_code,status,accepted,repairs", [
    ("normal", 0, "completed", True, 0),
    ("repair", 0, "completed", True, 1),
    ("exhausted", 1, "failed", False, 3),
    ("timeout", 1, "failed", False, 3),
    ("manual", 2, "awaiting_manual", None, 0),
    ("approval", 130, "planning", None, 0),
    ("interrupted", 130, "planning", None, 0),
    ("mismatch", 0, "completed", False, 0),
])
def test_linear_actual_graph_and_incremental_cli_export(
    monkeypatch, tmp_path, capsys, scenario, exit_code, status, accepted, repairs,
):
    root, report, code, backend, calls, failures = linear_export(monkeypatch, tmp_path, scenario)
    assert code == exit_code
    source, record, _ = evaluate_export(monkeypatch, capsys, root, report, scenario, "linear")
    assert source["pipeline_status"] == status
    assert record["acceptance"] is accepted
    assert source["retry_count"] == repairs
    assert record["metrics"]["scheduled_repairs"]["value"] == repairs
    assert record["metrics"]["scheduled_repairs"]["completeness"] == "partial"
    assert record["metrics"]["reserved_worker_calls"]["value"] is None
    if scenario == "timeout":
        assert failures and set(failures) == {124}
        assert any(row["exit_code"] == 124 for row in source["verification_results"])
        # Exit 124 alone does not establish a complete attempt timeout count.
        assert record["metrics"]["confirmed_timeouts"]["value"] is None
    if scenario in {"approval", "interrupted"}:
        assert source["verification_results"] == []
        assert not (root / "feature.py").exists()
        assert backend.executions == (scenario == "interrupted")
        # This is the last streamed export, not a durable resume checkpoint.
        assert not list(tmp_path.rglob("*.sqlite*"))
        assert source["approved"] is (scenario == "interrupted")
    if scenario == "manual":
        assert source["manual_results"][0]["outcome"] == "pending"
    if scenario == "mismatch":
        assert record["declared_completed"] is True
        assert all(row["outcome"] == "passed" for row in source["verification_results"])
    assert calls


@pytest.mark.parametrize("scenario,accepted,repairs", [
    ("normal", True, 0), ("repair", True, 1), ("exhausted", None, 1),
    ("timeout", None, 0), ("manual", None, 0), ("approval", None, 0),
    ("mismatch", False, 0),
])
def test_tracked_real_coordinator_persistence_and_export(
    monkeypatch, tmp_path, capsys, scenario, accepted, repairs,
):
    root = tmp_path / "project"
    project(root)
    store = RunStore(tmp_path / "run")
    runtime = ScriptedRuntime(scenario)
    runner, calls, failures = runner_for(root, scenario)
    config = WorkflowConfig(profile="simple", max_repairs=1)
    worker = tracked_worker(root, store, runtime, runner, config)
    try:
        with store.lease():
            result = worker.invoke(worker.create("Feature"))
            assert result["__interrupt__"][0].value["kind"] == "approval"
            if scenario != "approval":
                result = worker.invoke(response="Approved")
        if scenario == "manual":
            assert result["__interrupt__"][0].value["kind"] == "manual"
        if scenario in {"exhausted", "timeout"}:
            assert result["__interrupt__"][0].value["kind"] == "blocked"
    finally:
        worker.close()
    report = store.directory / "report.json"
    source, record, sidecar = evaluate_export(monkeypatch, capsys, root, report, scenario, "tracked")
    assert source == store.load()
    assert source["repair_count"] == repairs
    assert record["metrics"]["scheduled_repairs"]["value"] == repairs
    assert record["metrics"]["reserved_worker_calls"]["value"] == source["worker_calls"]
    assert record["acceptance"] is accepted
    assert len(runtime.calls) <= source["worker_calls"]
    assert record["metrics"]["retained_worker_receipts"]["value"] == len(source["worker_jobs"])
    if scenario in {"repair", "exhausted"}:
        assert failures and "diagnostician" in runtime.calls
        assert runtime.calls.count("feature") == 2
    if scenario == "timeout":
        # Infrastructure failures pause before diagnosis or repair reservation.
        assert failures and set(failures) == {124}
        assert "diagnostician" not in runtime.calls
        assert runtime.calls.count("feature") == 1
        assert source["diagnosis_calls"] == 0
        assert source["pipeline_status"] == "blocked"
        assert source["resume_to"] == "verify"
        assert any(row["exit_code"] == 124 for row in source["verification_results"])
        assert record["metrics"]["confirmed_timeouts"]["value"] is None
    if scenario == "approval":
        assert "feature" not in runtime.calls
        assert not (root / "feature.py").exists()
    if scenario == "normal":
        # Reject stale external evidence without mutating the producer report.
        receipt = copy.deepcopy(sidecar["observations"])
        for row in receipt:
            row["candidate_id"] = "older-candidate"
        stale = adapter.normalize_report(
            source, attempt_id=scenario, acceptance_contract=sidecar["acceptance_contract"],
            observations=receipt, observers=sidecar["observers"],
        )
        assert stale["acceptance"] is None
    if scenario == "mismatch":
        assert record["declared_completed"] is True
        assert all(task["status"] == "completed" for task in source["tasks"])
    assert calls


def test_tracked_task_boundary_resumes_from_disk_without_repeating_completed_work(
    monkeypatch, tmp_path, capsys,
):
    root = tmp_path / "project"
    project(root)
    directory = tmp_path / "run"
    store = RunStore(directory)
    runtime = ScriptedRuntime(count=2)
    config = WorkflowConfig(profile="simple")
    runner, _, _ = runner_for(root, "normal")
    worker = tracked_worker(root, store, runtime, runner, config)
    try:
        with store.lease():
            worker.invoke(worker.create("Two features", pause_after_item=True))
            result = worker.invoke(response="Approved")
        assert result["__interrupt__"][0].value["kind"] == "task_boundary"
        assert runtime.calls.count("feature") == 1
    finally:
        worker.close()
    # Copy the producer export verbatim before later saves replace it.
    paused_report = tmp_path / "paused.json"
    paused_report.write_bytes((directory / "report.json").read_bytes())
    before, paused, _ = evaluate_export(monkeypatch, capsys, root, paused_report, "resumed", "tracked")
    assert paused["acceptance"] is None
    assert before["tasks"][0]["status"] == "completed"
    reopened = RunStore(directory)
    resumed = tracked_worker(root, reopened, runtime, runner, config)
    try:
        with reopened.lease():
            result = resumed.invoke()
            assert result["__interrupt__"][0].value["completed"] == "T1"
            result = resumed.invoke(response="Continue")
            assert result["__interrupt__"][0].value["completed"] == "T2"
            result = resumed.invoke(response="Continue")
        assert result["run"]["pipeline_status"] == "completed"
    finally:
        resumed.close()
    after, completed, _ = evaluate_export(
        monkeypatch, capsys, root, directory / "report.json", "resumed", "tracked",
    )
    assert after["run_id"] == before["run_id"]
    assert runtime.calls.count("feature") == 2
    assert after["tasks"][0]["attempts"] == before["tasks"][0]["attempts"] == 1
    assert after["worker_calls"] >= before["worker_calls"]
    assert completed["acceptance"] is True
    with pytest.raises(adapter.ValidationError, match="snapshot"):
        adapter.select_attempts([paused, completed])
    selected = adapter.select_attempts(
        [paused, completed], selections={"resumed": completed["snapshot_id"]},
    )
    assert len(selected) == 1
    assert selected[0]["metrics"]["reserved_worker_calls"]["value"] == after["worker_calls"]


def test_tracked_applied_effect_interruption_reconciles_without_another_worker(
    monkeypatch, tmp_path, capsys,
):
    root = tmp_path / "project"
    project(root)
    store = RunStore(tmp_path / "run")
    runtime = ScriptedRuntime()
    config = WorkflowConfig(profile="simple")
    runner, _, _ = runner_for(root, "normal")
    apply = graph_module.apply_changes

    def interrupted(*args, **kwargs):
        apply(*args, **kwargs)
        raise RuntimeError("test-local process loss after file effect")

    worker = tracked_worker(root, store, runtime, runner, config)
    try:
        with store.lease():
            worker.invoke(worker.create("Feature"))
            with monkeypatch.context() as effects:
                effects.setattr(graph_module, "apply_changes", interrupted)
                with pytest.raises(RuntimeError, match="process loss"):
                    worker.invoke(response="Approved")
        assert (root / "feature.py").read_text() == GOOD
        assert runtime.calls.count("feature") == 1
    finally:
        worker.close()
    # The persisted checkpoint and effect journal, not a fabricated final state,
    # decide whether the already-applied proposal needs another worker call.
    reopened = RunStore(store.directory)
    resumed = tracked_worker(root, reopened, runtime, runner, config)
    try:
        with reopened.lease():
            result = resumed.invoke()
        assert result["run"]["pipeline_status"] == "completed"
    finally:
        resumed.close()
    source, record, _ = evaluate_export(
        monkeypatch, capsys, root, store.directory / "report.json", "effect-resume", "tracked",
    )
    assert record["acceptance"] is True
    assert source["tasks"][0]["attempts"] == 1
    assert runtime.calls.count("feature") == 1
