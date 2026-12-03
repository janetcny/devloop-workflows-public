"""End-to-end tracked graphs, durable interrupts, and automatic work-item loops."""

import json
import sys

import pytest

from architech_pipeline import graph as graph_module
from architech_pipeline.cli import main
from architech_pipeline.config import WorkflowConfig
from architech_pipeline.graph import Coordinator
from architech_pipeline.persistence import RunStore


def project(root):
    root.mkdir()
    (root / ".copilot-pipeline.toml").write_text(
        '[verification]\ncommands = [["project-check"]]\n'
    )


def items(count=2):
    return [
        {
            "id": f"T{index}",
            "title": f"Implement item {index}",
            "dependencies": [f"T{index - 1}"] if index > 1 else [],
            "allowed_paths": [f"item{index}.py"],
            "acceptance_criteria": [f"Item {index} works"],
            "checks": [["item-check", str(index)]],
            "specialist": "feature",
        }
        for index in range(1, count + 1)
    ]


class Runtime:
    def __init__(self, count=2, *, manual=False, bad_patch=False):
        self.count = count
        self.manual = manual
        self.bad_patch = bad_patch
        self.calls = []

    def run(self, role, instructions, payload):
        self.calls.append((role, payload))
        if instructions.startswith("Synthesize"):
            return {
                "plan": "Implement all requested work items with regression coverage.",
                "tasks": items(self.count),
                "commands": [
                    {
                        "argv": ["all-items-check"],
                        "purpose": "All requested items work together",
                    }
                ],
                "manual_checks": ["Observe device"] if self.manual else [],
                "baseline_policy": "require_clean",
                "objection_resolutions": [
                    {
                        "key": item["key"],
                        "disposition": {
                            "planning_input": "needs_input",
                            "execution_approval": "approval_gate",
                            "verification": "verification_requirement",
                        }.get(item.get("blocking_stage"), "proposed_decision"),
                        "proposal": "Proposed policy to implement and verify in T1",
                        "rationale": "Explicit handling for the reported concern",
                        "evidence": item["evidence"],
                        "task_ids": []
                        if item.get("blocking_stage")
                        in {"planning_input", "execution_approval"}
                        else ["T1"],
                    }
                    for item in payload.get("required_objections", [])
                ],
                "file_operations": [
                    {
                        "source": source,
                        "destination": None,
                        "action": "reference_only",
                        "task_id": None,
                        "allowed_metadata_edits": [],
                    }
                    for source in payload.get("file_catalog", {})
                    if source.startswith("__context__/")
                ],
            }
        if "Assess the proposed work" in instructions:
            return {
                "approach": f"{role} independent assessment",
                "findings": [],
                "objections": [],
            }
        if role in {"code_reviewer", "acceptance_reviewer"}:
            return {"passed": True, "findings": []}
        if role == "diagnostician":
            return {
                "route": "repair_implementation",
                "task_id": "T1",
                "reason": "Fix observed failure",
            }
        item = payload["item"]
        return {
            "changes": [
                {
                    "path": "unapproved.py"
                    if self.bad_patch
                    else item["allowed_paths"][0],
                    "content": f"VALUE = {item['id'][1:]}\n",
                }
            ],
            "summary": "Implemented",
        }


def success(command, root, **kwargs):
    return 0, "passed", ""


def coordinator(tmp_path, runtime=None, runner=success, **config):
    root = tmp_path / "project"
    project(root)
    store = RunStore(tmp_path / "run")
    worker = Coordinator(
        root,
        store,
        config=WorkflowConfig(profile="simple", **config),
        runtime=runtime or Runtime(),
        runner=runner,
    )
    return root, store, worker


def test_ten_dependent_items_are_implemented_and_reviewed_in_order(tmp_path):
    runtime = Runtime(10)
    root, store, worker = coordinator(tmp_path, runtime)
    commands = []

    def runner(command, cwd, **kwargs):
        commands.append(command)
        return success(command, cwd)

    worker.runner = runner
    with store.lease():
        result = worker.invoke(worker.create("Implement ten items"))
        assert result["__interrupt__"][0].value["kind"] == "approval"
        assert not (root / "item1.py").exists()
        result = worker.invoke(response="Approved")
    worker.close()
    state = result["run"]
    assert state["pipeline_status"] == "completed"
    assert [
        payload["item"]["id"] for role, payload in runtime.calls if role == "feature"
    ] == [f"T{i}" for i in range(1, 11)]
    assert all(
        task["status"] == "completed" and task["attempts"] == 1
        for task in state["tasks"]
    )
    assert all(
        task["final_candidate_id"] == state["candidate"]["id"]
        for task in state["tasks"]
    )
    assert (root / "item10.py").read_text() == "VALUE = 10\n"
    assert (
        commands.count(["all-items-check"]) == 1
    )  # Global acceptance only after all items.
    assert "10/10 completed" in (store.directory / "master-plan.md").read_text()


def test_pause_midway_then_resume_with_a_new_coordinator(tmp_path):
    runtime = Runtime(2)
    root, store, worker = coordinator(tmp_path, runtime)
    with store.lease():
        worker.invoke(worker.create("Two tasks", pause_after_item=True))
        result = worker.invoke(response="Approved")
    assert result["__interrupt__"][0].value["kind"] == "task_boundary"
    first_calls = len([call for call in runtime.calls if call[0] == "feature"])
    assert first_calls == 1
    assert store.load()["tasks"][0]["status"] == "completed"
    worker.close()
    resumed = Coordinator(
        root,
        RunStore(store.directory),
        config=WorkflowConfig(profile="simple"),
        runtime=runtime,
        runner=success,
    )
    with store.lease():
        result = resumed.invoke()
        assert result["__interrupt__"][0].value["completed"] == "T1"
        result = resumed.invoke(response="Continue")
        assert result["__interrupt__"][0].value["completed"] == "T2"
        result = resumed.invoke(response="Continue")
    resumed.close()
    assert result["run"]["pipeline_status"] == "completed"
    assert len([call for call in runtime.calls if call[0] == "feature"]) == 2


def test_workspace_drift_cannot_use_an_old_approval(tmp_path):
    root, store, worker = coordinator(tmp_path)
    with store.lease():
        worker.invoke(worker.create("Feature"))
        (root / "external.py").write_text("external edit\n")
        result = worker.invoke(response="Approved")
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "blocked"
    assert result["run"]["approval"] is None
    assert not (root / "item1.py").exists()


def test_proposed_writes_outside_approved_scope_are_rejected(tmp_path):
    root, store, worker = coordinator(tmp_path, Runtime(1, bad_patch=True))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        with pytest.raises(ValueError, match="Unapproved"):
            worker.invoke(response="Approved")
    worker.close()
    assert not (root / "unapproved.py").exists()


def test_model_supplied_completed_status_is_discarded(tmp_path):
    class LyingRuntime(Runtime):
        def run(self, role, instructions, payload):
            result = super().run(role, instructions, payload)
            if instructions.startswith("Synthesize"):
                result["tasks"][0].update(
                    status="completed", attempts=999, evidence=["invented"]
                )
            return result

    _, store, worker = coordinator(tmp_path, LyingRuntime(1))
    with store.lease():
        result = worker.invoke(worker.create("Feature"))
    worker.close()
    task = result["run"]["tasks"][0]
    assert task["status"] == "pending"
    assert task["attempts"] == 0
    assert task["evidence"] == []


def test_review_profile_conducts_independent_discussion_before_planning(tmp_path):
    runtime = Runtime(1)
    _, store, worker = coordinator(tmp_path, runtime, critique_rounds=1)
    worker.config = WorkflowConfig(
        profile="review", critique_rounds=1, critique_mode="full"
    )
    with store.lease():
        result = worker.invoke(worker.create("Feature"))
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "approval"
    assert len(runtime.calls) == 9  # Four assessments, four critiques, synthesis.
    assert all("prior_assessments" not in payload for _, payload in runtime.calls[:4])
    assert result["run"]["discussion"]["status"] == "ready"


def test_diagnosis_precedes_repairs_and_budget_is_shared(tmp_path):
    runtime = Runtime(1)
    root, store, worker = coordinator(tmp_path, runtime)

    def failing(command, cwd, **kwargs):
        if (root / "item1.py").exists():
            return 1, "broken behavior", ""
        return 0, "", ""

    worker.runner = failing
    with store.lease():
        worker.invoke(worker.create("Feature"))
        result = worker.invoke(response="Approved")
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "blocked"
    assert result["run"]["repair_count"] == 3
    roles = [role for role, _ in runtime.calls]
    assert roles.count("feature") == 4
    assert roles.count("diagnostician") >= 1
    assert roles.index("diagnostician") < roles.index(
        "feature", roles.index("feature") + 1
    )


def test_manual_confirmation_is_bound_to_final_candidate(tmp_path):
    _root, store, worker = coordinator(tmp_path, Runtime(1, manual=True))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        result = worker.invoke(response="Approved")
        assert result["__interrupt__"][0].value["kind"] == "manual"
        result = worker.invoke(response="Passed")
    worker.close()
    assert result["run"]["pipeline_status"] == "completed"
    assert (
        result["run"]["manual_results"][0]["candidate_id"]
        == result["run"]["candidate"]["id"]
    )


def test_cli_pause_and_status_do_not_invoke_another_model(
    monkeypatch, tmp_path, capsys
):
    root = tmp_path / "project"
    project(root)
    monkeypatch.chdir(root)
    runtime = Runtime(2)
    run_dir = tmp_path / "saved"
    replies = iter(["Approved", "Pause"])
    assert (
        main(
            [
                "Two items",
                "--profile",
                "simple",
                "--run-dir",
                str(run_dir),
                "--pause-after-item",
            ],
            runtime=runtime,
            runner=success,
            input_fn=lambda _: next(replies),
        )
        == 2
    )
    state = RunStore(run_dir).load()
    assert state["tasks"][0]["status"] == "completed"
    assert state["tasks"][1]["status"] == "pending"
    calls = len(runtime.calls)
    assert main(["--status", str(run_dir)]) == 0
    assert "1/2 completed" in capsys.readouterr().out
    assert len(runtime.calls) == calls
    replies = iter(["Continue", "Continue"])
    assert (
        main(
            ["--resume", str(run_dir)],
            runtime=runtime,
            runner=success,
            input_fn=lambda _: next(replies),
        )
        == 0
    )


def test_real_pytest_checks_generated_code(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    check = [sys.executable, "-m", "pytest", "-q"]
    (root / ".copilot-pipeline.toml").write_text(
        "[verification]\ncommands = " + json.dumps([check])
    )
    (root / "test_feature.py").write_text(
        "def test_feature():\n    from feature import double\n    assert double(3) == 6\n"
    )

    class RealRuntime(Runtime):
        def run(self, role, instructions, payload):
            if instructions.startswith("Synthesize"):
                task = items(1)[0]
                task.update(allowed_paths=["feature.py"], checks=[check])
                return {
                    "plan": "Implement doubling",
                    "tasks": [task],
                    "commands": [{"argv": check, "purpose": "Double correctly"}],
                    "manual_checks": [],
                    "baseline_policy": "require_clean",
                }
            if role == "feature":
                return {
                    "changes": [
                        {
                            "path": "feature.py",
                            "content": "def double(value):\n    return value * 2\n",
                        }
                    ],
                    "summary": "Implemented doubling",
                }
            return super().run(role, instructions, payload)

    store = RunStore(tmp_path / "run")
    worker = Coordinator(
        root, store, config=WorkflowConfig(profile="simple"), runtime=RealRuntime()
    )
    with store.lease():
        worker.invoke(worker.create("Implement doubling"))
        result = worker.invoke(response="Approved")
    worker.close()
    assert result["run"]["pipeline_status"] == "completed"
    assert result["run"]["baseline_results"][0]["exit_code"] == 1
    assert result["run"]["verification_results"][0]["exit_code"] == 0
    assert "1 passed" in result["run"]["verification_results"][0]["stdout"]


def test_interrupted_applied_write_is_reconciled_without_another_model_call(
    tmp_path, monkeypatch
):
    runtime = Runtime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    apply = graph_module.apply_changes

    def interrupted(*args, **kwargs):
        apply(*args, **kwargs)
        raise RuntimeError("Simulated process loss after file effect")

    with store.lease():
        worker.invoke(worker.create("Feature"))
        monkeypatch.setattr(graph_module, "apply_changes", interrupted)
        with pytest.raises(RuntimeError, match="process loss"):
            worker.invoke(response="Approved")
    assert (root / "item1.py").exists()
    worker.close()
    monkeypatch.setattr(graph_module, "apply_changes", apply)
    resumed = Coordinator(
        root,
        store,
        config=WorkflowConfig(profile="simple"),
        runtime=runtime,
        runner=success,
    )
    with store.lease():
        result = resumed.invoke()
    resumed.close()
    assert result["run"]["pipeline_status"] == "completed"
    assert result["run"]["tasks"][0]["attempts"] == 1
    assert sum(role == "feature" for role, _ in runtime.calls) == 1


def test_returning_to_manual_gate_reruns_automated_checks(tmp_path):
    root, store, worker = coordinator(tmp_path, Runtime(1, manual=True))
    checks = []

    def runner(command, cwd, **kwargs):
        checks.append(command)
        return success(command, cwd)

    worker.runner = runner
    with store.lease():
        worker.invoke(worker.create("Feature"))
        result = worker.invoke(response="Approved")
    assert result["__interrupt__"][0].value["kind"] == "manual"
    before = len(checks)
    worker.close()
    resumed = Coordinator(
        root,
        store,
        config=WorkflowConfig(profile="simple"),
        runtime=Runtime(1, manual=True),
        runner=runner,
    )
    with store.lease():
        result = resumed.invoke()
        assert len(checks) > before
        assert result["__interrupt__"][0].value["kind"] == "manual"
        result = resumed.invoke(response="Passed")
    resumed.close()
    assert result["run"]["pipeline_status"] == "completed"


def test_feedback_reaches_discussion_and_does_not_reset_planning_budget(tmp_path):
    runtime = Runtime(1)
    _, store, worker = coordinator(tmp_path, runtime)
    worker.config = WorkflowConfig(
        profile="review",
        critique_rounds=1,
        planning_call_limit=12,
        critique_mode="full",
    )
    with store.lease():
        worker.invoke(worker.create("Feature"))
        result = worker.invoke(response="Include migration handling")
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "clarification"
    discussion_calls = [payload for _, payload in runtime.calls if "context" in payload]
    assert any(
        payload["context"].get("developer_feedback") == "Include migration handling"
        for payload in discussion_calls
    )
    assert len(runtime.calls) <= 12


@pytest.mark.parametrize(
    "field,value", [("coordinator_fingerprint", "old-code"), ("workflow", {})]
)
def test_resume_rejects_changed_runtime_or_frozen_settings(tmp_path, field, value):
    _, store, worker = coordinator(tmp_path)
    with store.lease():
        state = worker.create("Feature")
        state[field] = value
        store.save(state)
        with pytest.raises(ValueError, match="mismatch|frozen"):
            worker.invoke()
    worker.close()


@pytest.mark.parametrize(
    "missing", ["approval", "verification_results", "reviews", "manual_results"]
)
def test_completion_requires_each_independent_evidence_gate(tmp_path, missing):
    _, store, worker = coordinator(tmp_path, Runtime(1, manual=True))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        worker.invoke(response="Approved")
        result = worker.invoke(response="Passed")
        state = result["run"]
        state[missing] = None if missing == "approval" else []
        with pytest.raises(ValueError, match="Completion requires"):
            worker.node_complete(state)
    worker.close()


def test_project_control_files_require_explicit_developer_authorization(tmp_path):
    class ConfigRuntime(Runtime):
        def run(self, role, instructions, payload):
            result = super().run(role, instructions, payload)
            if instructions.startswith("Synthesize"):
                result["tasks"][0]["allowed_paths"] = [".copilot-pipeline.toml"]
            return result

    _, store, worker = coordinator(tmp_path, ConfigRuntime(1))
    with store.lease(), pytest.raises(ValueError, match="allow-control-file"):
        worker.invoke(worker.create("Change project verification"))
    worker.close()


def test_explicit_control_file_scope_still_requires_plan_approval(tmp_path):
    class ConfigRuntime(Runtime):
        def run(self, role, instructions, payload):
            result = super().run(role, instructions, payload)
            if instructions.startswith("Synthesize"):
                result["tasks"][0]["allowed_paths"] = [".copilot-pipeline.toml"]
            return result

    root, store, worker = coordinator(tmp_path, ConfigRuntime(1))
    before = (root / ".copilot-pipeline.toml").read_bytes()
    with store.lease():
        result = worker.invoke(
            worker.create(
                "Change verification", control_paths=[".copilot-pipeline.toml"]
            )
        )
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "approval"
    assert result["run"]["approval"] is None
    assert (root / ".copilot-pipeline.toml").read_bytes() == before


def test_explicit_planning_refresh_preserves_baseline_and_consumed_calls(
    tmp_path, monkeypatch
):
    class CitationRuntime(Runtime):
        def run(self, role, instructions, payload):
            if "Assess the proposed work" in instructions:
                good = payload["context"].get("planning_generation") == 1
                return {
                    "approach": role,
                    "findings": [
                        {
                            "statement": "Observed recipe definition",
                            "kind": "observed",
                            "evidence": [
                                "src/game/recipes.h:1" if good else "missing.h"
                            ],
                        }
                    ],
                    "objections": [],
                }
            return super().run(role, instructions, payload)

    runtime = CitationRuntime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    worker.config = WorkflowConfig(profile="review", critique_rounds=0)
    (root / "src/game").mkdir(parents=True)
    (root / "src/game/recipes.h").write_text("recipe\n")
    with store.lease():
        initial = worker.invoke(worker.create("Feature"))
        assert initial["__interrupt__"][0].value["kind"] == "clarification"
        baseline = store.load()["baseline_results"]
        assert store.load()["worker_calls"] == 4
        monkeypatch.setattr(
            graph_module, "coordinator_fingerprint", lambda: "new-coordinator-revision"
        )
        with pytest.raises(ValueError, match="mismatch"):
            worker.invoke()
        worker.refresh_planning()
        assert store.load()["worker_calls"] == 4
        assert store.load()["discussion_checkpoint"]["calls"] == 4
        result = worker.invoke()
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "approval"
    assert result["run"]["baseline_results"] == baseline
    assert result["run"]["worker_calls"] == 9  # Four previous, four new, synthesis.
    assert result["run"]["approval"] is None
    assert not (root / "item1.py").exists()


def test_planning_refresh_cannot_migrate_approved_execution(tmp_path):
    _, store, worker = coordinator(tmp_path, Runtime(1))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        worker.invoke(response="Approved")
        with pytest.raises(ValueError, match="untouched initial"):
            worker.refresh_planning()
    worker.close()


@pytest.mark.parametrize(
    "failure", ["typed_rejection", "recorded_rpc_rejection", "unknown"]
)
def test_planning_refresh_only_recovers_definite_input_rejections(tmp_path, failure):
    from architech_pipeline.legacy import CodexInputRejected

    class RejectedRuntime(Runtime):
        def run(self, role, instructions, payload):
            if "Assess the proposed work" in instructions:
                if failure == "typed_rejection":
                    raise CodexInputRejected("Preflight rejected oversized request")
                if failure == "recorded_rpc_rejection":
                    raise RuntimeError(
                        'Codex exited 1\nError: turn/start: turn/start failed: Input exceeds the maximum length of 1048576 characters. (code -32602), data: {"input_error_code":"input_too_large","max_chars":1048576,"actual_chars":1078022}\n'
                    )
                raise RuntimeError("Provider connection lost; outcome unknown")
            return super().run(role, instructions, payload)

    root, store, worker = coordinator(tmp_path, RejectedRuntime(1))
    worker.config = WorkflowConfig(profile="review", critique_rounds=0)
    with store.lease():
        worker.invoke(worker.create("Feature"))
        saved = store.load()
        assert saved["worker_calls"] == 4
        assert saved["repair_count"] == 0
        if failure == "unknown":
            with pytest.raises(ValueError, match="uncertain worker"):
                worker.refresh_planning()
            assert store.load() == saved
        else:
            worker.refresh_planning()
            assert store.load()["worker_calls"] == 4
            assert all(
                job["status"] == "rejected"
                for job in store.load()["worker_jobs"].values()
            )
            worker.runtime = Runtime(1)
            result = worker.invoke()
            assert result["__interrupt__"][0].value["kind"] == "approval"
            assert result["run"]["worker_calls"] == 9
            assert result["run"]["repair_count"] == 0
            assert result["run"]["baseline_results"] == saved["baseline_results"]
            assert not (root / "item1.py").exists()
    worker.close()


def test_codex_context_uses_frozen_tree_instead_of_inline_source(tmp_path):
    root, store, worker = coordinator(tmp_path)
    (root / "large_generated.h").write_text("x" * 1_078_022)
    with store.lease():
        run = worker.create("Feature")
        context = worker._context(run)
    worker.close()
    assert context["files"] == {}
    assert context["file_catalog"]["large_generated.h"]["content_available"] is True
    assert context["file_catalog"]["large_generated.h"]["size"] == 1_078_022


def exhausted_initial_run(tmp_path):
    class MissingContext(Runtime):
        def run(self, role, instructions, payload):
            if "Assess the proposed work" in instructions:
                return {
                    "approach": role,
                    "findings": [
                        {
                            "statement": "Missing source",
                            "kind": "observed",
                            "evidence": ["not-cataloged.txt"],
                        }
                    ],
                    "objections": [],
                }
            return super().run(role, instructions, payload)

    root, store, worker = coordinator(tmp_path, MissingContext(1))
    worker.config = WorkflowConfig(profile="review", critique_rounds=0)
    worker.invoke(worker.create("Feature"))
    run = store.load()
    run["worker_calls"] = 19
    run["discussion_checkpoint"]["calls"] = 19
    worker.graph.update_state(
        {"configurable": {"thread_id": run["run_id"]}},
        {"run": run},
        as_node="discussion",
    )
    store.save(run)
    document = tmp_path / "direction.txt"
    document.write_text("Developer direction, not plan approval\n")
    manifest = tmp_path / "context.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "files": [
                    {
                        "id": "direction",
                        "source": str(document),
                        "description": "Operator-supplied direction",
                    }
                ],
            }
        )
    )
    return root, store, worker, manifest


def test_exhaustion_requires_explicit_extension_and_preserves_all_counters(tmp_path):
    root, store, worker, manifest = exhausted_initial_run(tmp_path)
    with store.lease():
        original = store.load()
        with pytest.raises(ValueError, match="explicitly extend"):
            worker.refresh_planning(evidence_manifest=manifest)
        assert store.load() == original
        with pytest.raises(ValueError, match="requires a reason"):
            worker.refresh_planning(evidence_manifest=manifest, extra_planning_calls=16)
        worker.refresh_planning(
            evidence_manifest=manifest,
            extra_planning_calls=16,
            extension_reason="Missing authored source evidence supplied",
        )
        refreshed = store.load()
        assert refreshed["worker_calls"] == 19
        assert refreshed["discussion_checkpoint"]["calls"] == 19
        assert refreshed["repair_count"] == 0
        assert refreshed["workflow"]["planning_call_limit"] == 36
        assert refreshed["budget_extensions"][0]["consumed_before"] == 19
        assert refreshed["baseline_results"] == original["baseline_results"]
        context = worker._context(refreshed)
        assert context["file_catalog"]["__context__/direction/direction.txt"][
            "content_available"
        ]
        worker.runtime = Runtime(1)
        result = worker.invoke()
        assert result["__interrupt__"][0].value["kind"] == "approval"
        assert result["run"]["worker_calls"] == 24
        assert result["run"]["approval"] is None
        assert not (root / "item1.py").exists()
    worker.close()


def test_prepare_only_cli_supplies_context_and_budget_without_auth_or_model_calls(
    tmp_path, monkeypatch
):
    _root, store, worker, manifest = exhausted_initial_run(tmp_path)
    worker.close()
    monkeypatch.setattr(
        graph_module.legacy.CodexBackend,
        "check_auth",
        lambda *a: pytest.fail("Preparation must not call authentication"),
    )
    code = main(
        [
            "--resume",
            str(store.directory),
            "--refresh-planning",
            "--evidence-manifest",
            str(manifest),
            "--extend-planning-calls",
            "16",
            "--extension-reason",
            "Missing context supplied",
            "--prepare-only",
        ]
    )
    assert code == 2
    run = store.load()
    assert run["pipeline_status"] == "paused"
    assert run["next"] == "discussion"
    assert run["worker_calls"] == 19
    assert run["workflow"]["planning_call_limit"] == 36
    assert run["external_evidence"] is not None


@pytest.mark.parametrize("investigate", [False, True])
def test_lean_recovery_uses_only_six_or_seven_calls_and_preserves_legacy_config(
    tmp_path, investigate
):
    root, store, worker, manifest = exhausted_initial_run(tmp_path)
    with store.lease():
        original = store.load()
        original["workflow"].pop(
            "critique_mode"
        )  # Simulate a saved pre-upgrade config.
        worker.graph.update_state(
            {"configurable": {"thread_id": original["run_id"]}},
            {"run": original},
            as_node="discussion",
        )
        store.save(original)
        worker.refresh_planning(
            evidence_manifest=manifest,
            extra_planning_calls=6,
            extension_reason="Developer selected lean planning",
            planning_review_mode="lean",
        )
        prepared = store.load()
        assert prepared["workflow"]["critique_mode"] == "lean"
        assert prepared["workflow"]["critique_rounds"] == 1
        assert prepared["workflow"]["planning_call_limit"] == 26
        assert prepared["worker_calls"] == 19

        class LeanRuntime(Runtime):
            def run(self, role, instructions, payload):
                result = super().run(role, instructions, payload)
                if (
                    investigate
                    and role == "critical_reviewer"
                    and "Assess the proposed work" in instructions
                ):
                    result["objections"] = [
                        {
                            "id": "risk",
                            "statement": "Check the supplied configuration",
                            "blocking": True,
                            "disposition": "resolved"
                            if payload["stage"].startswith("investigation")
                            else "investigate",
                            "evidence": [".copilot-pipeline.toml:1"],
                        }
                    ]
                return result

        worker.runtime = LeanRuntime(1)
        result = worker.invoke()
        assert result["__interrupt__"][0].value["kind"] == "approval"
        assert result["run"]["worker_calls"] == 25 + int(investigate)
        assert result["run"]["discussion_checkpoint"]["calls"] == 24 + int(investigate)
        assert result["run"]["approval"] is None
        assert result["run"]["repair_count"] == 0
        assert not (root / "item1.py").exists()
    worker.close()


def test_model_cannot_write_to_external_context_namespace(tmp_path):
    class BadPlan(Runtime):
        def run(self, role, instructions, payload):
            result = super().run(role, instructions, payload)
            if instructions.startswith("Synthesize"):
                result["tasks"][0]["allowed_paths"] = [
                    "__context__/direction/direction.txt"
                ]
            return result

    _, store, worker = coordinator(tmp_path, BadPlan(1))
    with store.lease(), pytest.raises(ValueError, match="read-only"):
        worker.invoke(worker.create("Feature"))
    worker.close()


class AwaitingPlan(Runtime):
    def __init__(self, stage="execution_approval"):
        super().__init__(1)
        self.stage = stage

    def run(self, role, instructions, payload):
        result = super().run(role, instructions, payload)
        if role == "critical_reviewer" and "Assess the proposed work" in instructions:
            result["objections"] = [
                {
                    "id": "approval",
                    "statement": "Present a consolidated plan before implementation",
                    "blocking": True,
                    "blocking_stage": self.stage,
                    "disposition": "developer_input",
                    "evidence": [".copilot-pipeline.toml"],
                }
            ]
        return result


def test_approval_stage_objection_reaches_plan_approval_without_consensus_loop(
    tmp_path,
):
    root, store, worker = coordinator(tmp_path, AwaitingPlan())
    worker.config = WorkflowConfig(
        profile="review", critique_mode="lean", critique_rounds=1, planning_call_limit=6
    )
    with store.lease():
        result = worker.invoke(worker.create("Propose decisions for approval"))
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "approval"
    assert result["run"]["worker_calls"] == 6
    assert result["run"]["approval"] is None
    assert result["run"]["discussion"]["objections"][0]["blocking"]
    assert result["run"]["objection_resolutions"][0]["disposition"] == "approval_gate"
    assert not (root / "item1.py").exists()


def test_genuine_missing_input_produces_draft_questions_without_approval(tmp_path):
    root, store, worker = coordinator(tmp_path, AwaitingPlan("planning_input"))
    worker.config = WorkflowConfig(
        profile="review", critique_mode="lean", critique_rounds=1
    )
    with store.lease():
        result = worker.invoke(worker.create("Feature"))
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "clarification"
    assert result["run"]["architecture_plan"]
    assert result["run"]["planning_questions"]
    assert result["run"]["approval"] is None
    assert not (root / "item1.py").exists()


def test_direct_synthesis_reuses_complete_blocked_reviews_and_reserved_call(tmp_path):
    root, store, worker = coordinator(tmp_path, AwaitingPlan())
    worker.config = WorkflowConfig(
        profile="review", critique_mode="lean", critique_rounds=1, planning_call_limit=6
    )
    with store.lease():
        run = worker.create("Feature")
        worker.node_baseline(run)
        worker.node_discussion(run)
        assert run["discussion"]["status"] == "exhausted"
        run.update(next="clarification", pipeline_status="paused")
        worker.graph.update_state(
            {"configurable": {"thread_id": run["run_id"]}},
            {"run": run},
            as_node="discussion",
        )
        store.save(run)
        before = store.load()
        worker.prepare_synthesis()
        assert store.load()["worker_calls"] == 5
        result = worker.invoke()
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "approval"
    assert result["run"]["worker_calls"] == 6
    assert result["run"]["baseline_results"] == before["baseline_results"]
    assert result["run"]["repair_count"] == 0
    assert result["run"]["workflow"]["planning_call_limit"] == 6
    assert not (root / "item1.py").exists()


@pytest.mark.parametrize("tamper", [None, "receipt", "scope", "pending"])
def test_saved_proposal_recovery_preserves_receipt_budget_and_approval(
    tmp_path, tamper
):
    class MalformedDraft(Runtime):
        def run(self, role, instructions, payload):
            value = super().run(role, instructions, payload)
            if instructions.startswith("Synthesize"):
                value["tasks"][0]["checks"] = [["item-check", [7]]]
            return value

    root, store, worker = coordinator(tmp_path, MalformedDraft())
    with store.lease():
        with pytest.raises(ValueError, match="argv"):
            worker.invoke(worker.create("Feature"))
        before = store.load()
        receipt = next(iter(before["planning_call_reservations"]))
        original = before["worker_jobs"][receipt]["result"]
        import copy

        proposal = copy.deepcopy(original)
        proposal["tasks"][0]["checks"] = [["item-check", ["1"]]]
        if tamper == "scope":
            proposal["tasks"][0]["allowed_paths"] = ["../outside.py"]
        artifact = tmp_path / "proposal.json"
        artifact.write_text(
            json.dumps(
                {
                    "source_receipt": "forged" if tamper == "receipt" else receipt,
                    "reason": "Correct argv encoding without modifying the provider receipt",
                    "proposal": proposal,
                }
            )
        )
        if tamper == "pending":
            before["worker_jobs"]["uncertain"] = {"status": "pending"}
            store.save(before)
        if tamper:
            with pytest.raises(ValueError):
                worker.prepare_plan_proposal(artifact)
            worker.close()
            return
        worker.prepare_plan_proposal(artifact)

        class NoDispatch:
            def run(self, *args):
                raise AssertionError("Recovery must not dispatch a provider")

        worker.runtime = NoDispatch()
        result = worker.invoke()
        after = store.load()
    worker.close()
    assert result["__interrupt__"][0].value["kind"] == "approval"
    assert after["worker_jobs"][receipt]["result"] == original
    assert after["worker_calls"] == before["worker_calls"]
    assert after["planning_calls"] == before["planning_calls"]
    assert after["approval"] is None
    assert after["repair_count"] == 0
    assert (
        after["history"][-2]["unapproved_plan_proposal"]["origin"]
        == "operator_proposal"
    )
    assert not store.has_effects()
    assert not (root / "item1.py").exists()


def test_informational_reviews_pass_and_blocking_reviews_reach_diagnosis(tmp_path):
    class Informational(Runtime):
        def run(self, role, instructions, payload):
            if role in {"code_reviewer", "acceptance_reviewer"}:
                self.calls.append((role, payload))
                return {
                    "passed": True,
                    "findings": [
                        {
                            "statement": "Candidate checks passed",
                            "blocking": False,
                            "evidence": ["item1.py"],
                        }
                    ],
                }
            return super().run(role, instructions, payload)

    _, store, worker = coordinator(tmp_path, Informational(1))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        result = worker.invoke(response="Approved")
    assert result["run"]["pipeline_status"] == "completed"
    worker.close()


@pytest.mark.parametrize(
    "tamper", [None, "digest", "flags", "candidate", "drift", "pending_effect"]
)
def test_review_validation_failure_keeps_verification_and_cached_resume(
    tmp_path, tamper
):
    class BrokenReview(Runtime):
        def run(self, role, instructions, payload):
            if role in {"code_reviewer", "acceptance_reviewer"}:
                self.calls.append((role, payload))
                return {
                    "passed": True,
                    "findings": [
                        {"statement": "Checks passed", "evidence": ["item1.py"]}
                    ],
                }
            return super().run(role, instructions, payload)

    runtime = BrokenReview(1)
    root, store, worker = coordinator(tmp_path, runtime)
    with store.lease():
        worker.invoke(worker.create("Feature"))
        with pytest.raises(ValueError, match="blocking"):
            worker.invoke(response="Approved")
        before = store.load()
        assert before["verification_results"]
        assert all(r["exit_code"] == 0 for r in before["verification_results"])
        before.update(pipeline_status="blocked", error_log="Invalid legacy review")
        store.save(before)
        rows = {
            j["role"]: {
                "receipt": k,
                "result_digest": graph_module.digest(j["result"]),
                "blocking": [False],
            }
            for k, j in before["worker_jobs"].items()
            if j["role"] in {"code_reviewer", "acceptance_reviewer"}
        }
        manifest = tmp_path / "recovery.json"
        manifest.write_text(
            json.dumps(
                {
                    "reason": "Explicit audit: these notes report passing checks only",
                    "previous_fingerprint": before["coordinator_fingerprint"],
                    "candidate_id": before["candidate"]["id"],
                    "task_id": before["current_task"],
                    "plan_digest": before["plan_digest"],
                    "reviews": rows,
                }
            )
        )
        if tamper:
            bad = json.loads(manifest.read_text())
            if tamper == "digest":
                bad["reviews"]["code_reviewer"]["result_digest"] = "wrong"
            elif tamper == "flags":
                bad["reviews"]["code_reviewer"]["blocking"] = [True]
            elif tamper == "candidate":
                bad["candidate_id"] = "wrong"
            elif tamper == "drift":
                (root / "item1.py").write_text("drift")
            else:
                store.begin_effect("uncertain-effect", {})
            manifest.write_text(json.dumps(bad))
            with pytest.raises(ValueError):
                worker.prepare_review_recovery(manifest)
            assert store.load()["approval"] == before["approval"]
            assert store.load()["worker_calls"] == before["worker_calls"]
            worker.close()
            return
        worker.prepare_review_recovery(manifest)
        after = store.load()
        for key in [
            "approval",
            "tasks",
            "worker_jobs",
            "worker_calls",
            "planning_calls",
            "repair_count",
            "baseline_results",
        ]:
            assert after[key] == before[key]

        def no_checks(*args, **kwargs):
            raise AssertionError("Cached verification must not repeat commands")

        worker.runner = no_checks

        class NoDispatch:
            def run(self, *args, **kwargs):
                raise AssertionError("Cached review must not dispatch")

        worker.runtime = NoDispatch()
        # Stop at task_done: no later final verification or implementation effects.
        snapshot = worker.graph.get_state(
            {"configurable": {"thread_id": after["run_id"]}}
        )
        state = snapshot.values["run"]
        worker.graph.invoke(
            None,
            {"configurable": {"thread_id": state["run_id"]}},
            interrupt_after=["verify"],
        )
        recovered = store.load()
        assert recovered["next"] == "task_done"
        assert all(
            not f["blocking"] for r in recovered["reviews"] for f in r["findings"]
        )
        assert recovered["worker_jobs"] == before["worker_jobs"]
        assert (root / "item1.py").read_text() == "VALUE = 1\n"
    worker.close()


def test_genuine_blocking_review_routes_to_diagnosis_without_completing_task(tmp_path):
    class Blocked(Runtime):
        def run(self, role, instructions, payload):
            if role in {"code_reviewer", "acceptance_reviewer"}:
                return {
                    "passed": False,
                    "findings": [
                        {
                            "statement": "Required behavior is missing",
                            "blocking": True,
                            "evidence": ["item1.py"],
                        }
                    ],
                }
            if role == "diagnostician":
                return {
                    "route": "stop",
                    "task_id": "T1",
                    "reason": "Unresolved blocking behavior",
                }
            return super().run(role, instructions, payload)

    _, store, worker = coordinator(tmp_path, Blocked(1))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        result = worker.invoke(response="Approved")
        run = result["run"]
    worker.close()
    assert all(not review["passed"] for review in run["reviews"])
    assert run["tasks"][0]["status"] != "completed"
    assert run["diagnosis_calls"] == 1
    assert run["repair_count"] == 0
    assert run["verification_results"]


@pytest.mark.parametrize(
    "tamper", [None, "receipt", "digest", "drift", "pending_effect"]
)
def test_empty_implementation_recovery_uses_compact_worker_and_replays_effect_once(
    tmp_path, monkeypatch, tamper
):
    class CompactRuntime(Runtime):
        def run(self, role, instructions, payload):
            if role == "feature":
                self.calls.append((role, payload))
                if not payload.get("return_recovery"):
                    return {
                        "changes": [],
                        "summary": "Full-file output exceeds response budget",
                    }
                assert "compact edits" in instructions
                return {
                    "changes": [
                        {
                            "path": "item1.py",
                            "base_sha256": payload["file_catalog"]["item1.py"][
                                "sha256"
                            ],
                            "edits": [{"old": "VALUE = 0", "new": "VALUE = 1"}],
                        }
                    ],
                    "summary": "One exact compact edit",
                }
            return super().run(role, instructions, payload)

    runtime = CompactRuntime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    (root / "item1.py").write_text("VALUE = 0\n")
    with store.lease():
        worker.invoke(worker.create("Feature"))
        with pytest.raises(ValueError, match="no file changes"):
            worker.invoke(response="Approved")
        before = store.load()
        before.update(
            pipeline_status="blocked",
            error_log="ValueError: Implementation returned no file changes",
        )
        store.save(before)
        receipt = next(
            k for k, j in before["worker_jobs"].items() if j["role"] == "feature"
        )
        manifest = {
            "receipt": receipt,
            "result_digest": graph_module.digest(
                before["worker_jobs"][receipt]["result"]
            ),
            "previous_fingerprint": before["coordinator_fingerprint"],
            "reason": "Use compact return without resetting budgets or changing approved scope",
        }
        if tamper == "receipt":
            manifest["receipt"] = "unknown"
        elif tamper == "digest":
            manifest["result_digest"] = "wrong"
        elif tamper == "drift":
            (root / "item1.py").write_text("external drift")
        elif tamper == "pending_effect":
            store.begin_effect("unknown", {})
        path = tmp_path / "return-recovery.json"
        path.write_text(json.dumps(manifest))
        if tamper:
            with pytest.raises(ValueError):
                worker.prepare_implementation_recovery(path)
            assert store.load()["approval"] == before["approval"]
            assert store.load()["worker_calls"] == before["worker_calls"]
            worker.close()
            return
        worker.prepare_implementation_recovery(path)
        prepared = store.load()
        for key in [
            "approval",
            "tasks",
            "candidate",
            "worker_jobs",
            "worker_calls",
            "repair_count",
            "planning_calls",
        ]:
            assert prepared[key] == before[key]
        original_apply = graph_module.apply_changes

        def interrupted(*args, **kwargs):
            original_apply(*args, **kwargs)
            raise RuntimeError("Lost process after compact effect")

        monkeypatch.setattr(graph_module, "apply_changes", interrupted)
        with pytest.raises(RuntimeError, match="compact effect"):
            worker.graph.invoke(
                None,
                {"configurable": {"thread_id": prepared["run_id"]}},
                interrupt_after=["implement"],
            )
        assert (root / "item1.py").read_text() == "VALUE = 1\n"
        monkeypatch.setattr(graph_module, "apply_changes", original_apply)
        worker.graph.invoke(
            None,
            {"configurable": {"thread_id": prepared["run_id"]}},
            interrupt_after=["implement"],
        )
        after = store.load()
        assert after["next"] == "verify"
        assert after["tasks"][0]["attempts"] == 1
        assert after["repair_count"] == 0
        assert after["worker_calls"] == before["worker_calls"] + 1
        assert after["worker_jobs"][receipt] == before["worker_jobs"][receipt]
        assert len([role for role, payload in runtime.calls if role == "feature"]) == 2
    worker.close()


@pytest.mark.parametrize("recheck_passes", [True, False])
def test_review_context_refresh_reuses_checks_and_passed_role_retains_blockers(
    tmp_path, monkeypatch, recheck_passes
):
    class ContextRuntime(Runtime):
        def run(self, role, instructions, payload):
            if role in {"code_reviewer", "acceptance_reviewer"}:
                self.calls.append((role, payload))
                if role == "code_reviewer":
                    return {
                        "passed": True,
                        "findings": [
                            {
                                "statement": "Source behavior matches",
                                "blocking": False,
                                "evidence": ["item1.py"],
                            }
                        ],
                    }
                if not payload.get("previous_review"):
                    return {
                        "passed": False,
                        "findings": [
                            {
                                "statement": "Approval and pre-edit source are not evidenced",
                                "blocking": True,
                                "evidence": [],
                            }
                        ],
                    }
                assert payload["previous_review"]["passed"] is False
                assert payload["review_context"]["approval"] in payload["file_catalog"]
                assert (
                    "__review__/approved_baseline/item1.py" in payload["file_catalog"]
                )
                assert (
                    payload["file_catalog"]["__review__/approved_baseline/item1.py"][
                        "sha256"
                    ]
                    != payload["file_catalog"]["item1.py"]["sha256"]
                )
                return {
                    "passed": recheck_passes,
                    "findings": [
                        {
                            "statement": "Reassessed preserved approval and source"
                            if recheck_passes
                            else "A genuine preservation concern remains",
                            "blocking": not recheck_passes,
                            "evidence": [
                                "__review__/approval.json",
                                "__review__/approved_baseline/item1.py",
                            ],
                        }
                    ],
                }
            return super().run(role, instructions, payload)

    runtime = ContextRuntime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    (root / "item1.py").write_text("VALUE = 0\n")
    validator = graph_module.validate_review

    def old_validator(value, context):
        if any(not f["evidence"] for f in value["findings"]):
            raise ValueError("Old empty evidence validation")
        return validator(value, context)

    with store.lease():
        worker.invoke(worker.create("Feature"))
        monkeypatch.setattr(graph_module, "validate_review", old_validator)
        with pytest.raises(ValueError, match="Old empty"):
            worker.invoke(response="Approved")
        monkeypatch.setattr(graph_module, "validate_review", validator)
        before = store.load()
        before.update(
            pipeline_status="blocked", error_log="Old empty evidence validation"
        )
        store.save(before)
        rows = {
            j["role"]: {"receipt": k, "result_digest": graph_module.digest(j["result"])}
            for k, j in before["worker_jobs"].items()
            if j["role"] in {"code_reviewer", "acceptance_reviewer"}
        }
        path = tmp_path / "review-refresh.json"
        path.write_text(
            json.dumps(
                {
                    "previous_fingerprint": before["coordinator_fingerprint"],
                    "reason": "Supply actual coordinator approval and frozen preimages; retain objections",
                    "reviews": rows,
                }
            )
        )
        worker.prepare_review_context_refresh(path)
        prepared = store.load()
        for key in [
            "approval",
            "tasks",
            "candidate",
            "worker_jobs",
            "worker_calls",
            "repair_count",
            "verification_results",
            "baseline_results",
        ]:
            assert prepared[key] == before[key]
        packet = prepared["review_packet"]
        approval = json.loads(
            (
                __import__("pathlib").Path(packet["directory"])
                / "__review__/approval.json"
            ).read_text()
        )
        assert approval["approval"] == before["approval"]
        assert "deferred" in approval["physical_device_checks"]

        def no_checks(*args, **kwargs):
            raise AssertionError("Review refresh must reuse passing command evidence")

        worker.runner = no_checks
        worker.graph.invoke(
            None,
            {"configurable": {"thread_id": prepared["run_id"]}},
            interrupt_after=["verify"],
        )
        after = store.load()
        assert after["next"] == ("task_done" if recheck_passes else "diagnose")
        assert after["worker_calls"] == before["worker_calls"] + 1
        assert after["repair_count"] == before["repair_count"]
        for key, job in before["worker_jobs"].items():
            assert after["worker_jobs"][key] == job
        assert len([r for r, p in runtime.calls if r == "code_reviewer"]) == 1
        assert len([r for r, p in runtime.calls if r == "acceptance_reviewer"]) == 2
    worker.close()


def test_render_packet_survives_docs_only_changes_but_not_source_changes(tmp_path):
    import shutil
    from pathlib import Path

    from architech_pipeline.evidence import capture_snapshot
    from architech_pipeline.review_context import build_review_context

    root, store, worker = coordinator(tmp_path, Runtime(1))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        worker.invoke(response="Approved")
        run = store.load()
        original = run["review_packet"]
        attached = tmp_path / "attached-review"
        shutil.copytree(original["directory"], attached)
        renders = attached / "__review__/renders/inspection"
        renders.mkdir(parents=True)
        (renders / "visual-inspection.json").write_text('{"kind":"test fixture"}')
        run["review_packet"] = original | {
            "directory": str(attached),
            "snapshot": capture_snapshot(attached),
        }
        first = build_review_context(store, run)
        assert first["render_input_files"]
        assert (Path(first["directory"]) / "__review__/render-evidence.json").exists()
        run["review_packet"] = first
        (root / "docs").mkdir()
        (root / "docs/note.md").write_text("Documentation only")
        run["candidate"] = capture_snapshot(root)
        second = build_review_context(store, run)
        assert (
            Path(second["directory"])
            / "__review__/renders/inspection/visual-inspection.json"
        ).exists()
        run["review_packet"] = second
        (root / "item1.py").write_text("VALUE = 2\n")
        run["candidate"] = capture_snapshot(root)
        third = build_review_context(store, run)
        assert third["render_input_files"] is None
        assert not (Path(third["directory"]) / "__review__/renders").exists()
    worker.close()


def test_manual_groups_checkpoint_desktop_before_device_and_allow_explicit_deferral(
    tmp_path,
):
    class Grouped(Runtime):
        def run(self, role, instructions, payload):
            value = super().run(role, instructions, payload)
            if instructions.startswith("Synthesize"):
                value["manual_checks"] = [
                    "Inspect layout",
                    "Inspect animations",
                    "Confirm on physical device",
                ]
            return value

    _root, store, worker = coordinator(tmp_path, Grouped(1))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        result = worker.invoke(response="Approved")
        gate = result["__interrupt__"][0].value
        assert gate["category"] == "desktop"
        assert gate["checks"] == ["Inspect layout", "Inspect animations"]
        assert not gate["can_defer"]
        result = worker.invoke(response="Passed")
        assert result["__interrupt__"][0].value["category"] == "device"
        # Both desktop confirmations are in the checkpoint, not just hidden in replay.
        assert len(store.load()["manual_results"]) == 2
        result = worker.invoke(response="Defer")
        run = result["run"]
        assert run["pipeline_status"] == "awaiting_device"
        assert run["final_pass"] and run["approval"]
        assert all(t["status"] == "completed" for t in run["tasks"])
        assert len(run["manual_results"]) == 2
        assert (
            run["assurance_report"]["delivery"]["device_validation"]["status"]
            == "deferred"
        )
        assert run["assurance_report"]["delivery"]["handoff"]["status"] == "prepared"
        assert not run["assurance_report"]["delivery"]["fully_delivered"]
        with pytest.raises(ValueError, match="manual"):
            worker.node_complete(run)
        # Returning from a deferral rechecks evidence and asks for device confirmation.
        result = worker.invoke()
        assert result["__interrupt__"][0].value["category"] == "device"
        result = worker.invoke(response="Passed")
        assert result["run"]["pipeline_status"] == "completed"
        assert (
            result["run"]["assurance_report"]["delivery"]["integration"]["status"]
            == "not_requested"
        )
    worker.close()


def test_approval_shows_size_warnings_and_cost_report_records_reuse(tmp_path):
    _root, store, worker = coordinator(tmp_path, Runtime(1))
    with store.lease():
        result = worker.invoke(worker.create("Feature"))
        gate = result["__interrupt__"][0].value
        assert gate["task_sizing"][0]["task_id"] == "T1"
        assert gate["task_sizing"][0]["estimate_missing"]
        assert gate["plan_delta"]["material"]
        run = store.load()
        # Replaying an exact synthesis request consumes no new provider attempt.
        worker.node_plan(run)
        report = run["assurance_report"]
        assert run["telemetry"]["cache_hits"]["approval"] >= 1
        assert report["orchestration_cost"]["worker_calls_spent"] == run["worker_calls"]
        assert all(
            j.get("elapsed_seconds", -1) >= 0 for j in run["worker_jobs"].values()
        )
    worker.close()


@pytest.mark.parametrize("unsafe", [None, "drift", "pending_worker"])
def test_verified_handoff_upgrade_preserves_approval_and_budgets(
    tmp_path, monkeypatch, unsafe
):
    _root, store, worker = coordinator(tmp_path, Runtime(1, manual=True))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        worker.invoke(response="Approved")
        before = store.load()
        before.update(
            coordinator_fingerprint="old-frozen-code", pipeline_status="awaiting_manual"
        )
        before["workflow"].pop("max_task_paths")
        before["workflow"].pop("max_task_response_bytes")
        worker.graph.update_state(
            {"configurable": {"thread_id": before["run_id"]}},
            {"run": before},
            as_node="final_verify",
        )
        store.save(before)
        if unsafe == "drift":
            (_root / "item1.py").write_text("outside change")
        elif unsafe == "pending_worker":
            before["worker_jobs"]["uncertain"] = {"status": "pending"}
            store.save(before)
        if unsafe:
            with pytest.raises(ValueError):
                worker.prepare_handoff_upgrade()
            assert store.load()["coordinator_fingerprint"] == "old-frozen-code"
        else:
            worker.prepare_handoff_upgrade()
            after = store.load()
            for key in [
                "approval",
                "tasks",
                "candidate",
                "verification_results",
                "reviews",
                "worker_jobs",
                "worker_calls",
                "repair_count",
                "manual_results",
            ]:
                assert after[key] == before[key]
            assert (
                after["coordinator_fingerprint"]
                == graph_module.coordinator_fingerprint()
            )
            assert after["next"] == "delivery"
            assert after["assurance_schema"] == 1
            result = worker.invoke()
            assert result["__interrupt__"][0].value["kind"] == "manual"
    worker.close()


@pytest.mark.parametrize("feedback", ["", "Please revise this"])
def test_existing_approval_carries_only_for_equivalent_contract_without_feedback(
    tmp_path, feedback
):
    _root, store, worker = coordinator(tmp_path, Runtime(1))
    with store.lease():
        worker.invoke(worker.create("Feature"))
        run = store.load()
        old_digest = run["plan_digest"]
        run["approval"] = {
            "source": "developer",
            "plan_digest": old_digest,
            "candidate_id": run["candidate"]["id"],
        }
        run["feedback"] = feedback
        store.save(run)
        worker.node_plan(run)
        assert not run["plan_delta"]["material"]
        if feedback:
            assert run["approval"] is None and run["next"] == "approval"
        else:
            assert run["approval"]["carried_forward_from"] == old_digest
            assert run["next"] == "select"
    worker.close()
