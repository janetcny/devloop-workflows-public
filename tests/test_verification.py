"""Project verification, baseline policies, acceptance contracts, and manual gates."""

import json
import sys

import pytest
from langchain_core.messages import AIMessage

import copilot_pipeline as pipeline


def plan(*, commands=None, manuals=None, policy="require_clean"):
    contract = {
        "commands": commands
        if commands is not None
        else [{"argv": ["feature-check"], "purpose": "Check the requested feature"}],
        "manual_checks": manuals or [],
        "baseline_policy": policy,
    }
    return (
        "Feature implementation and regression-test plan\n```verification\n"
        + json.dumps(contract)
        + "\n```"
    )


def configure(
    root, *, commands=None, manual_checks=None, policy="require_clean", timeout=300
):
    root.joinpath(".copilot-pipeline.toml").write_text(
        "[verification]\n"
        f"commands = {json.dumps(commands if commands is not None else [['project-check']])}\n"
        f"manual_checks = {json.dumps(manual_checks or [])}\n"
        f"baseline_policy = {json.dumps(policy)}\n"
        f"timeout_seconds = {timeout}\n"
    )


class Model:
    def __init__(self, architecture, actions=None):
        self.architecture = architecture
        self.actions = iter(actions if actions is not None else ["Implemented"] * 4)
        self.messages = []

    def bind_tools(self, _tools):
        return self

    def invoke(self, messages):
        self.messages.append(list(messages))
        if "Return exactly one ```verification" in messages[0].content:
            return AIMessage(content=self.architecture)
        action = next(self.actions)
        return AIMessage(content=action) if isinstance(action, str) else action


def run(
    monkeypatch, root, *, architecture=None, outputs=None, answers=None, model=None
):
    configure(root) if not (root / ".copilot-pipeline.toml").exists() else None
    results = iter(outputs or [])
    calls = []

    def fake_process(command, cwd, **kwargs):
        assert cwd == root
        calls.append((command, kwargs))
        return next(results, (0, "", ""))

    replies = iter(answers if answers is not None else ["Approved"])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    monkeypatch.setattr(pipeline, "run_process", fake_process)
    model = model or Model(architecture if architecture is not None else plan())
    state = {
        "task": "Add feature",
        "architecture_plan": "",
        "retry_count": 0,
        "error_log": "",
        "pipeline_status": "planning",
        "approved": False,
        "execution_error": "",
    }
    result = pipeline.build_pipeline(root, model).invoke(
        state, config={"recursion_limit": 100}
    )
    return result, calls, model


def test_target_project_config_and_plan_commands_are_both_run(monkeypatch, tmp_path):
    configure(
        tmp_path,
        commands=[["pio", "test", "-e", "native"], ["pio", "run", "-e", "esp32s3"]],
        timeout=901,
    )
    result, calls, _ = run(monkeypatch, tmp_path)
    assert result["pipeline_status"] == "completed"
    assert [command for command, _ in calls] == [
        ["pio", "test", "-e", "native"],
        ["pio", "run", "-e", "esp32s3"],
        ["feature-check"],
        ["pio", "test", "-e", "native"],
        ["pio", "run", "-e", "esp32s3"],
        ["feature-check"],
    ]
    assert all(kwargs["timeout_seconds"] == 901 for _, kwargs in calls)


def test_missing_config_preserves_default_project_checks(tmp_path):
    assert pipeline.load_verification(tmp_path)["commands"] == [
        ["ruff", "check", "."],
        ["pytest"],
    ]


@pytest.mark.parametrize(
    "body",
    [
        "[verification]\ncommands = 'pytest'",
        "[verification]\ncommands = ['pytest']",
        "[verification]\ncommands = [[]]",
        "[verification]\ncommands = [[1]]",
        "[verification]\ncommands = [['']]",
        "[verification]\ncommands = []",
        "[verification]\ntimeout_seconds = true",
        "[verification]\ntimeout_seconds = 0",
        "[verification]\nbaseline_policy = 'skip_all'",
        "[verification]\nmanual_checks = 'inspect device'",
        "[verification]\ncommand = [['pytest']]",
        "[other]\ncommands = [['pytest']]",
    ],
)
def test_invalid_config_stops_before_any_command(monkeypatch, tmp_path, body):
    (tmp_path / ".copilot-pipeline.toml").write_text(body)

    def unexpected(*args, **kwargs):
        pytest.fail("Invalid configuration must not execute commands")

    monkeypatch.setattr(pipeline, "run_process", unexpected)
    with pytest.raises((ValueError, TypeError)):
        pipeline.build_pipeline(tmp_path, Model(plan()))


@pytest.mark.parametrize(
    "architecture",
    [
        "A prose plan with no executable verification contract",
        "```verification\n{}\n```",
        "```verification\nnot JSON\n```",
        "```verification\n{}",
        plan() + "\n" + plan(),
        plan(commands=[], manuals=[]),
        plan(commands=[{"argv": ["pytest"]}]),
        plan(commands=[{"argv": "pytest", "purpose": "Test feature"}]),
        plan(commands=[{"argv": ["pytest"], "purpose": ""}]),
    ],
)
def test_invalid_plan_never_reaches_approval_or_execution(
    monkeypatch, tmp_path, architecture
):
    result, calls, model = run(
        monkeypatch, tmp_path, architecture=architecture, answers=[]
    )
    assert result["pipeline_status"] == "failed"
    assert len(model.messages) == 1
    assert [command for command, _ in calls] == [["project-check"]]


def test_new_acceptance_command_gets_baseline_before_implementation(
    monkeypatch, tmp_path
):
    result, calls, model = run(
        monkeypatch,
        tmp_path,
        outputs=[
            (0, "", ""),
            (4, "New test file not found", ""),
            (0, "", ""),
            (0, "1 passed", ""),
        ],
    )
    assert result["pipeline_status"] == "completed"
    assert result["baseline_results"][1]["exit_code"] == 4
    assert result["verification_results"][1]["exit_code"] == 0
    assert "New test file not found" in model.messages[1][1].content
    assert [command for command, _ in calls] == [
        ["project-check"],
        ["feature-check"],
    ] * 2


def test_duplicate_check_runs_once_and_cannot_be_waived(monkeypatch, tmp_path):
    configure(tmp_path, commands=[["feature-check"]])
    result, calls, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(policy="allow_unchanged"),
        outputs=[(1, "unchanged failure", "")] * 5,
    )
    assert len(calls) == 5  # One baseline plus four implementations' checks.
    assert result["pipeline_status"] == "failed"
    assert result["verification_results"][0]["source"] == "plan"


def test_allow_unchanged_reports_baseline_failure_without_repairing_it(
    monkeypatch, tmp_path
):
    existing = (1, "existing unrelated lint error\n", "diagnostic\n")
    result, _, model = run(
        monkeypatch,
        tmp_path,
        architecture=plan(policy="allow_unchanged"),
        outputs=[existing, (0, "", ""), existing, (0, "feature passed", "")],
    )
    assert result["pipeline_status"] == "completed"
    assert result["retry_count"] == 0
    assert result["error_log"] == ""
    assert result["verification_results"][0]["outcome"] == "accepted_baseline"
    assert "existing unrelated lint error\\n" in model.messages[0][1].content
    assert "accepted unchanged baseline failure" in pipeline.validation_markdown(result)


@pytest.mark.parametrize("code", [1, 2, 4, 5, 124, 127])
def test_require_clean_never_waives_existing_failures(monkeypatch, tmp_path, code):
    failure = (code, "existing problem", "details")
    result, _, _ = run(
        monkeypatch,
        tmp_path,
        outputs=[failure, (0, "", "")] + [failure, (0, "", "")] * 4,
    )
    assert result["pipeline_status"] == "failed"
    assert result["retry_count"] == 3


@pytest.mark.parametrize(
    "after",
    [
        (1, "new regression", "old stderr"),
        (1, "old failure", "new stderr"),
        (2, "old failure", "old stderr"),
    ],
)
def test_changed_failure_is_a_regression_under_allow_unchanged(
    monkeypatch, tmp_path, after
):
    result, _, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(policy="allow_unchanged"),
        outputs=[(1, "old failure", "old stderr"), (0, "", "")]
        + [after, (0, "", "")] * 4,
    )
    assert result["pipeline_status"] == "failed"
    assert after[1] in result["error_log"]
    assert after[2] in result["error_log"]


@pytest.mark.parametrize("code", [2, 4, 5, 124, 127])
def test_infrastructure_failures_never_waived(monkeypatch, tmp_path, code):
    failure = (code, "same output", "")
    result, _, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(policy="allow_unchanged"),
        outputs=[failure, (0, "", "")] + [failure, (0, "", "")] * 4,
    )
    assert result["pipeline_status"] == "failed"


def test_plan_checks_must_pass_even_if_project_baseline_is_accepted(
    monkeypatch, tmp_path
):
    project = (1, "known project issue", "")
    feature = (1, "new feature broken", "")
    result, _, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(policy="allow_unchanged"),
        outputs=[project, feature] + [project, feature] * 4,
    )
    assert result["pipeline_status"] == "failed"
    assert result["verification_results"][0]["outcome"] == "accepted_baseline"
    assert "new feature broken" in result["error_log"]
    assert "known project issue" not in result["error_log"]


def test_manual_checks_merge_and_require_individual_confirmation(monkeypatch, tmp_path):
    configure(tmp_path, manual_checks=["Check device", "Check display"])
    result, _, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(manuals=["Check display", "Check button"]),
        answers=["Approved", "Passed", "Passed", "Passed"],
    )
    assert result["pipeline_status"] == "completed"
    assert result["manual_checks"] == ["Check device", "Check display", "Check button"]
    assert all(item["outcome"] == "passed" for item in result["manual_results"])


@pytest.mark.parametrize("answer", ["Pending", "", "yes", "passed"])
def test_unconfirmed_manual_checks_never_complete(monkeypatch, tmp_path, answer):
    result, _, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(manuals=["Check device"]),
        answers=["Approved", answer],
    )
    assert result["pipeline_status"] == "awaiting_manual"
    assert result["manual_results"][0]["outcome"] == "pending"


def test_manual_failure_repairs_then_rechecks_all_manuals(monkeypatch, tmp_path):
    result, calls, model = run(
        monkeypatch,
        tmp_path,
        architecture=plan(manuals=["Check device", "Check button"]),
        answers=["Approved", "Passed", "Failed: button is stuck", "Passed", "Passed"],
    )
    assert result["pipeline_status"] == "completed"
    assert result["retry_count"] == 1
    assert "button is stuck" in model.messages[2][1].content
    assert len(calls) == 6  # Both baselines, then two rounds of both checks.
    assert all(item["outcome"] == "passed" for item in result["manual_results"])


def test_manual_failures_share_bounded_repair_budget(monkeypatch, tmp_path):
    result, _, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(manuals=["Check device"]),
        answers=["Approved"] + ["Failed: still broken"] * 4,
    )
    assert result["pipeline_status"] == "failed"
    assert result["retry_count"] == 3
    assert "still broken" in result["error_log"]


def test_manual_only_projects_supported(monkeypatch, tmp_path):
    configure(tmp_path, commands=[], manual_checks=["Check device"])
    result, calls, _ = run(
        monkeypatch,
        tmp_path,
        architecture=plan(commands=[], manuals=["Check device"]),
        answers=["Approved", "Passed"],
    )
    assert calls == []
    assert result["pipeline_status"] == "completed"


def test_repair_cannot_change_frozen_verification_commands(monkeypatch, tmp_path):
    configure(tmp_path)

    class ConfigChangingModel(Model):
        def invoke(self, messages):
            if "Return exactly one ```verification" not in messages[0].content:
                configure(tmp_path, commands=[["bypass-check"]])
            return super().invoke(messages)

    result, calls, _ = run(monkeypatch, tmp_path, model=ConfigChangingModel(plan()))
    assert result["pipeline_status"] == "completed"
    assert all(command != ["bypass-check"] for command, _ in calls)
    assert calls[-2][0] == ["project-check"]


def test_pending_manual_cli_saves_report_and_blocks_pr(monkeypatch, tmp_path):
    configure(tmp_path)
    report = tmp_path / "report.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--backend",
            "codex",
            "Task",
            "--report",
            str(report),
            "--create-pr",
            "--branch",
            "feature/test",
        ],
    )
    monkeypatch.setattr(pipeline.CodexBackend, "check_auth", lambda *_: None)
    monkeypatch.setattr(
        pipeline.CodexBackend,
        "generate",
        lambda *_, writable: (
            "Implemented" if writable else plan(manuals=["Check device"])
        ),
    )
    monkeypatch.setattr(pipeline, "run_process", lambda *_, **__: (0, "", ""))
    monkeypatch.setattr(pipeline, "prepare_pr_branch", lambda *_: None)

    def unexpected_pr(*args):
        pytest.fail("A pending manual check must block PR creation")

    monkeypatch.setattr(pipeline, "create_draft_pr", unexpected_pr)
    answers = iter(["Approved", "Pending"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert pipeline.main() == 2
    state = json.loads(report.read_text())
    assert state["pipeline_status"] == "awaiting_manual"
    assert state["manual_results"][0]["outcome"] == "pending"
    assert len(state["baseline_results"]) == 2


def test_cancelled_manual_gate_report_is_still_pending(monkeypatch, tmp_path):
    configure(tmp_path)
    report = tmp_path / "report.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["pipeline", "--backend", "codex", "Task", "--report", str(report)]
    )
    monkeypatch.setattr(pipeline.CodexBackend, "check_auth", lambda *_: None)
    monkeypatch.setattr(
        pipeline.CodexBackend,
        "generate",
        lambda *_, writable: (
            "Implemented" if writable else plan(manuals=["Check device"])
        ),
    )
    monkeypatch.setattr(pipeline, "run_process", lambda *_, **__: (0, "", ""))

    def answer(prompt):
        if "Approved" in prompt:
            return "Approved"
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", answer)
    assert pipeline.main() == 130
    assert json.loads(report.read_text())["pipeline_status"] == "awaiting_manual"


@pytest.mark.parametrize("status", ["failed", "awaiting_manual", "verifying"])
def test_pr_helper_rejects_incomplete_state(tmp_path, status):
    with pytest.raises(RuntimeError, match="completed verification"):
        pipeline.create_draft_pr(
            tmp_path, {"pipeline_status": status, "error_log": ""}, "feature/test"
        )


def test_pr_validation_reports_custom_checks_and_waivers():
    state = {
        "verification_results": [
            {
                "argv": ["pio", "test", "-e", "native"],
                "exit_code": 0,
                "outcome": "passed",
            },
            {"argv": ["lint"], "exit_code": 1, "outcome": "accepted_baseline"},
        ],
        "manual_results": [
            {"check": "Check device", "outcome": "passed", "notes": "Confirmed"}
        ],
    }
    markdown = pipeline.validation_markdown(state)
    assert "pio test -e native" in markdown
    assert "accepted unchanged baseline failure" in markdown
    assert "Check device" in markdown
    assert "ruff" not in markdown


def test_actual_project_specific_pytest_baseline_and_repair(monkeypatch, tmp_path):
    """Real pytest runs fail before the graph writes the fix, then pass afterward."""
    argv = [sys.executable, "-m", "pytest", "-q", "test_feature.py"]
    configure(tmp_path, commands=[argv])
    (tmp_path / "feature.py").write_text("def double(value):\n    return value\n")
    (tmp_path / "test_feature.py").write_text(
        "from feature import double\n\ndef test_double():\n    assert double(3) == 6\n"
    )
    write = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "write_file",
                "args": {
                    "path": "feature.py",
                    "content": "def double(value):\n    return value * 2\n",
                },
                "id": "fix-1",
                "type": "tool_call",
            }
        ],
    )
    model = Model(
        plan(commands=[{"argv": argv, "purpose": "Double a value correctly"}]),
        [write, "Fixed"],
    )
    monkeypatch.setattr("builtins.input", lambda _: "Approved")
    state = {
        "task": "Fix doubling",
        "architecture_plan": "",
        "retry_count": 0,
        "error_log": "",
        "pipeline_status": "planning",
        "approved": False,
        "execution_error": "",
    }
    result = pipeline.build_pipeline(tmp_path, model).invoke(state)
    assert result["pipeline_status"] == "completed"
    assert result["baseline_results"][0]["exit_code"] == 1
    assert "AssertionError" in result["baseline_results"][0]["stdout"]
    assert result["verification_results"][0]["exit_code"] == 0
    assert "1 passed" in result["verification_results"][0]["stdout"]
