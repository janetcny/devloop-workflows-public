"""Planning proportionality, evolving work, conversation views and scope fences."""

import copy
import json
from unittest.mock import patch

import pytest
from test_copilot_pipeline import initial_state
from test_graph_v2 import Runtime, coordinator, items, success
from test_verification import configure, plan

from architech_pipeline import legacy
from architech_pipeline.cli import main
from architech_pipeline.guardrails import (
    dependency_change_paths,
    inspect_plan,
    linear_scope,
    revision_changes,
    task_contract,
    undeclared_dependencies,
)
from architech_pipeline.persistence import RunStore
from architech_pipeline.progress import (
    ask_with_progress,
    render_card,
    render_mermaid,
    snapshot,
)


def approved_state():
    tasks = items(2)
    for task in tasks:
        task.update(status="pending", request_basis="Requested behavior")
    tasks[0]["status"] = "completed"
    return {
        "run_id": "r",
        "tasks": tasks,
        "approved_task_contracts": {t["id"]: task_contract(t) for t in tasks},
        "pipeline_status": "executing",
        "next": "implement",
        "candidate": {"id": "c"},
        "plan_revision": 1,
        "manual_checks": ["Check device"],
        "verification_results": [],
        "repair_count": 0,
    }


def declaration(path="pyproject.toml"):
    return {
        "kind": "dependency",
        "description": "One required package",
        "reason": "The requested behavior requires its API",
        "paths": [path],
    }


def test_complexity_checks_are_advisory_and_do_not_claim_semantic_proof():
    tasks = items(2)
    tasks[1]["allowed_paths"] = tasks[0]["allowed_paths"]
    tasks[1]["acceptance_criteria"] = tasks[0]["acceptance_criteria"] * 2
    commands = [{"argv": ["pytest"]}] * 2
    report = inspect_plan(tasks, commands)
    assert {w["rule"] for w in report["warnings"]} == {
        "outcome_linkage",
        "duplicate_criteria",
        "possible_fragmentation",
        "duplicate_checks",
    }
    assert "not proof" in report["note"]
    tasks = items(1)
    tasks[0]["request_basis"] = "Implements the requested result"
    assert not inspect_plan(tasks)["warnings"]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"kind": "dependency"},
        {"kind": "dependency", "description": "x", "reason": "", "paths": ["item1.py"]},
    ],
)
def test_invalid_design_declarations_do_not_reach_approval(bad):
    with pytest.raises(ValueError):
        inspect_plan(items(1), design_changes=[bad])


def test_dependency_changes_require_approved_reasons_but_metadata_edits_do_not():
    before = {"pyproject.toml": '[project]\nname="a"\ndependencies=[]\n'}
    metadata = [
        {"path": "pyproject.toml", "content": '[project]\nname="b"\ndependencies=[]\n'}
    ]
    assert not dependency_change_paths(metadata, before)
    changes = [
        {
            "path": "pyproject.toml",
            "content": '[project]\nname="a"\ndependencies=["newlib"]\n',
        }
    ]
    assert undeclared_dependencies(changes, before, []) == ["pyproject.toml"]
    assert not undeclared_dependencies(changes, before, [declaration()])
    with pytest.raises(ValueError, match="tracked work"):
        inspect_plan(items(1), design_changes=[declaration()])


def test_stable_ids_allow_added_work_but_reject_renumbering_and_reassignment():
    old = items(1)
    new = items(2)
    change = revision_changes(old, new)
    assert change["added"] == ["T2"] and change["previous_total"] == 1
    renamed = copy.deepcopy(old)
    renamed[0]["id"] = "T9"
    with pytest.raises(ValueError, match="stable"):
        revision_changes(old, renamed)
    different = items(1)
    different[0]["title"] = "Different work"
    with pytest.raises(ValueError, match="reassigned"):
        revision_changes([], different, retired=old)
    assert revision_changes([], old, retired=old)["added"] == ["T1"]


def test_proposed_additions_do_not_silently_change_approved_denominator():
    state = approved_state()
    state["tasks"].append(items(3)[2])
    state["approval"] = None
    state["next"] = "approval"
    state["task_changes"] = {
        "added": ["T3"],
        "removed": [],
        "changed": [],
        "previous_total": 2,
        "proposed_total": 3,
    }
    view = snapshot(state)
    assert (view["completed"], view["approved_total"], view["proposed"]) == (1, 2, 1)
    card = render_card(state)
    assert "2 → 3" in card and "T3" in card and "proposed" in card
    state["approved_task_contracts"] = {
        t["id"]: task_contract(t) for t in state["tasks"]
    }
    assert snapshot(state)["approved_total"] == 3
    assert snapshot(state)["completed"] == 1


def test_stale_checks_and_manual_evidence_never_appear_current():
    state = approved_state()
    state["verification_results"] = [
        {"outcome": "passed", "candidate_id": "old"},
        {"outcome": "accepted_baseline", "candidate_id": "c"},
    ]
    state["manual_results"] = [
        {"check": "Check device", "outcome": "passed", "candidate_id": "old"}
    ]
    state["pipeline_status"] = "awaiting_device"
    view = snapshot(state)
    assert view["verification"]["passed"] == 0
    assert view["verification"]["stale_or_unknown"] == 1
    assert view["verification"]["accepted_baseline"] == 1
    assert view["device_deferred"] and view["manual_remaining"] == ["Check device"]
    assert view["integration"] == "not recorded"


def test_linear_progress_does_not_invent_tasks_or_resume():
    view = snapshot({"pipeline_status": "verifying", "progress_stage": "verify_node"})
    assert not view["tracked"] and view["stage"] == "Verification"
    assert view["resume_command"] is None
    assert render_mermaid({}).startswith("flowchart TD")


def test_untrusted_task_titles_cannot_inject_html_or_table_rows():
    state = approved_state()
    state["tasks"][0]["title"] = "<script>alert(1)</script>\n|bad|\x1b[31m"
    card = render_card(state)
    assert "<script>" not in card and "\x1b" not in card
    assert "&lt;script&gt;" in card and "\\|bad\\|" in card


def test_progress_queries_at_a_gate_do_not_submit_feedback_or_approval(capsys):
    answers = iter(
        ["show progress", "what changed?", "where did we pause?", "Approved"]
    )
    state = approved_state()
    before = copy.deepcopy(state)
    assert ask_with_progress(lambda _: next(answers), "> ", state) == "Approved"
    assert state == before
    assert capsys.readouterr().out.count("### Devloop Max progress") == 3


def test_readonly_progress_uses_checkpoint_not_stale_export_or_live_project(
    tmp_path, capsys
):
    state = approved_state()
    store = RunStore(tmp_path / "run")
    state["tasks"][0]["status"] = "running"
    store.save(state)
    state["tasks"][0]["status"] = "completed"
    store.save(state, export=False)
    before = store.path.read_bytes()
    with patch(
        "architech_pipeline.cli.Coordinator",
        side_effect=AssertionError("no controller"),
    ):
        assert (
            main(["--progress", str(store.directory), "--progress-format", "json"]) == 0
        )
    view = json.loads(capsys.readouterr().out)
    assert view["completed"] == 1
    assert store.path.read_bytes() == before
    assert json.loads((store.directory / "progress.json").read_text())["completed"] == 0


def test_linear_progress_command_never_authenticates_or_launches(tmp_path, capsys):
    path = tmp_path / "linear.json"
    path.write_text(
        json.dumps(
            {"pipeline_status": "awaiting_manual", "manual_checks": ["Check device"]}
        )
    )
    with patch.object(
        legacy.CodexBackend, "check_auth", side_effect=AssertionError("no auth")
    ):
        assert legacy.devloop_main(["--progress", str(path)]) == 0
    assert "Linear workflow" in capsys.readouterr().out


def test_real_cli_gate_queries_keep_the_same_plan_and_worker_budget(tmp_path):
    root = tmp_path / "project"
    from test_graph_v2 import project

    project(root)
    runtime = Runtime(1)
    answers = iter(["show progress", "what changed?", "Approved"])
    with patch("pathlib.Path.cwd", return_value=root):
        assert (
            main(
                ["Feature", "--profile", "simple", "--run-dir", str(tmp_path / "run")],
                runtime=runtime,
                runner=success,
                input_fn=lambda _: next(answers),
            )
            == 0
        )
    state = RunStore(tmp_path / "run").load()
    assert state["plan_revision"] == 1 and state["worker_calls"] == 6
    assert state["tasks"][0]["status"] == "completed"


def test_replanning_adds_work_and_preserves_completed_item_and_counters(tmp_path):
    runtime = Runtime(1)
    _root, store, worker = coordinator(tmp_path, runtime)
    worker.invoke(worker.create("Feature", pause_after_item=True))
    out = worker.invoke(response="Approved")
    run = out["run"]
    spent = run["worker_calls"]
    runtime.count = 2
    run["feedback"] = "Add the second item"
    worker.node_plan(run)
    assert run["task_changes"]["added"] == ["T2"]
    assert run["tasks"][0]["status"] == "completed"
    assert run["tasks"][0]["attempts"] == 1
    assert run["approval"] is None and run["worker_calls"] == spent + 1
    assert snapshot(run)["proposed"] == 1
    assert (store.directory / "progress.md").exists()
    worker.close()


@pytest.mark.parametrize("declared", [False, True])
def test_max_dependency_fence_prevents_unapproved_physical_writes(tmp_path, declared):
    class DependencyRuntime(Runtime):
        def run(self, role, instructions, payload):
            if instructions.startswith("Synthesize"):
                value = super().run(role, instructions, payload)
                value["tasks"][0]["allowed_paths"] = ["pyproject.toml"]
                value["tasks"][0]["request_basis"] = "Requested feature"
                value["design_changes"] = [declaration()] if declared else []
                return value
            if role == "feature":
                self.calls.append((role, payload))
                return {
                    "changes": [
                        {
                            "path": "pyproject.toml",
                            "content": '[project]\ndependencies=["newlib"]\n',
                        }
                    ]
                }
            return super().run(role, instructions, payload)

    runtime = DependencyRuntime(1)
    root, store, worker = coordinator(tmp_path, runtime)
    before = "[project]\ndependencies=[]\n"
    (root / "pyproject.toml").write_text(before)
    worker.invoke(worker.create("Feature"))
    out = worker.invoke(response="Approved")
    if declared:
        assert out["run"]["pipeline_status"] == "completed"
        assert "newlib" in (root / "pyproject.toml").read_text()
    else:
        assert out["__interrupt__"][0].value["kind"] == "blocked"
        assert (root / "pyproject.toml").read_text() == before
        assert not store.has_effects()
        assert out["run"]["repair_count"] == 0
    worker.close()


def scope_block(paths):
    return (
        "\n```scope\n"
        + json.dumps(
            {
                "allowed_paths": paths,
                "acceptance_criteria": ["Requested behavior"],
                "design_changes": [],
            }
        )
        + "\n```"
    )


@pytest.mark.parametrize("provider_failure", [False, True])
def test_linear_codex_scope_violation_halts_without_repair_or_rollback(
    monkeypatch, tmp_path, provider_failure
):
    configure(tmp_path)
    replies = iter(["show progress", "Approved"])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    monkeypatch.setattr(legacy, "run_process", lambda *_a, **_k: (0, "ok", ""))

    class Backend(legacy.CodexBackend):
        def generate(self, root, system, prompt, *, writable):
            if not writable:
                return plan() + scope_block(["allowed.py"])
            (root / "unapproved.py").write_text("inspect me")
            if provider_failure:
                raise RuntimeError("connection lost after write")
            return "Done"

    result = legacy.build_pipeline(tmp_path, Backend()).invoke(initial_state())
    assert result["pipeline_status"] == "failed"
    assert result["retry_count"] == 0
    assert "unapproved.py" in result["execution_scope_error"]
    assert (tmp_path / "unapproved.py").read_text() == "inspect me"


@pytest.mark.parametrize(
    "text", ["```scope\n{}\n```", "```scope\n{}", scope_block(["../escape"])]
)
def test_malformed_scope_is_rejected_before_approval(text):
    with pytest.raises(ValueError):
        linear_scope(text)


def test_new_linear_scope_roundtrips_without_adding_a_task_graph():
    assert linear_scope(scope_block(["feature.py"]))["allowed_paths"] == ["feature.py"]
    assert linear_scope(plan()) is None  # Explicit compatibility boundary.


def test_bounded_cards_keep_later_active_work_visible():
    state = approved_state()
    state["tasks"] = items(20)
    for task in state["tasks"]:
        task["status"] = "completed"
    state["tasks"][-1]["status"] = "running"
    state["approved_task_contracts"] = {
        t["id"]: task_contract(t) for t in state["tasks"]
    }
    card = render_card(state, max_rows=4)
    assert "T20" in card and "16 more tasks" in card


def test_completed_retired_work_remains_visible_until_removal_is_approved():
    state = approved_state()
    retired = state["tasks"].pop(0)
    state["retired_tasks"] = [retired]
    state["approval"] = None
    assert snapshot(state)["completed"] == 1
    assert "T1 (completed)" in render_card(state)
    state["approved_task_contracts"] = {
        t["id"]: task_contract(t) for t in state["tasks"]
    }
    assert snapshot(state)["completed"] == 0
    assert snapshot(state)["retired"][0]["status"] == "completed"
