"""Exercise real graph routing and local tools without API calls or Git pushes."""

import json
import sys

import pytest
from langchain_core.messages import AIMessage, ToolMessage

import copilot_pipeline as pipeline


def verification_plan(
    text="Plan", *, commands=None, manual_checks=None, policy="require_clean"
):
    contract = {
        "commands": commands
        if commands is not None
        else [{"argv": ["pytest"], "purpose": "Feature regression tests"}],
        "manual_checks": manual_checks or [],
        "baseline_policy": policy,
    }
    return text + "\n\n```verification\n" + json.dumps(contract) + "\n```"


class FakeModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.prompts = []
        self.tool_names = []

    def bind_tools(self, tools):
        self.tool_names.append([item.name for item in tools])
        return self

    def invoke(self, messages):
        self.prompts.append(list(messages))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if (
            isinstance(response, str)
            and "Return exactly one ```verification" in messages[0].content
        ):
            response = verification_plan(response)
        return AIMessage(content=response) if isinstance(response, str) else response


def initial_state():
    return {
        "task": "Implement a feature",
        "architecture_plan": "",
        "retry_count": 0,
        "error_log": "",
        "pipeline_status": "planning",
        "approved": False,
        "execution_error": "",
        "plan_checks": [],
        "manual_checks": [],
        "manual_results": [],
        "baseline_policy": "require_clean",
        "baseline_results": [],
        "verification_results": [],
    }


def invoke(
    monkeypatch, tmp_path, model, results, responses=("Approved",), baseline=None
):
    answers = iter(responses)
    checks = iter(
        (baseline if baseline is not None else [(0, "", ""), (0, "", "")]) + results
    )
    calls = []

    def fake_process(command, root, **_kwargs):
        assert root == tmp_path
        calls.append(command)
        return next(checks)

    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(pipeline, "run_process", fake_process)
    result = pipeline.build_pipeline(tmp_path, model).invoke(initial_state())
    return result, calls


def test_rejection_replans_before_execution(monkeypatch, tmp_path):
    model = FakeModel("First plan", "Revised plan", "Implemented")
    result, calls = invoke(
        monkeypatch,
        tmp_path,
        model,
        [(0, "ok", ""), (0, "passed", "")],
        responses=("Add edge case tests", "Approved"),
    )
    assert result["pipeline_status"] == "completed"
    assert result["architecture_plan"] == verification_plan("Revised plan")
    assert "Add edge case tests" in result["task"]
    assert "Add edge case tests" in model.prompts[1][1].content
    assert model.tool_names == [
        ["list_files", "read_file"],
        ["list_files", "read_file"],
        ["list_files", "read_file", "write_file", "run_command"],
    ]
    assert calls == [["ruff", "check", "."], ["pytest"]] * 2


@pytest.mark.parametrize("rejection", ["approved", "yes", "", "APPROVED"])
def test_only_approved_advances(monkeypatch, tmp_path, rejection):
    result, _ = invoke(
        monkeypatch,
        tmp_path,
        FakeModel("Plan", "Plan 2", "Done"),
        [(0, "", ""), (0, "", "")],
        (rejection, "Approved"),
    )
    assert result["architecture_plan"] == verification_plan("Plan 2")


def test_failures_pass_exact_context_and_clear_after_repair(monkeypatch, tmp_path):
    model = FakeModel("Plan", "Initial implementation", "Repaired")
    stdout = "test_example.py:17: AssertionError\nexpected 2, got 1\n"
    stderr = "collection warning\n"
    result, calls = invoke(
        monkeypatch,
        tmp_path,
        model,
        [
            (1, "F401 unused import\n", ""),
            (1, stdout, stderr),
            (0, "All checks passed", ""),
            (0, "2 passed", ""),
        ],
    )
    assert result["retry_count"] == 1
    assert result["pipeline_status"] == "completed"
    assert result["error_log"] == ""
    repair_prompt = model.prompts[2][1].content
    assert stdout in repair_prompt
    assert stderr in repair_prompt
    assert "F401 unused import\n" in repair_prompt
    assert calls == [["ruff", "check", "."], ["pytest"]] * 3


def test_max_three_repairs_then_halt(monkeypatch, tmp_path):
    model = FakeModel("Plan", "Initial", "Repair 1", "Repair 2", "Repair 3")
    result, calls = invoke(
        monkeypatch, tmp_path, model, [(1, "lint error", ""), (1, "test error", "")] * 4
    )
    assert result["pipeline_status"] == "failed"
    assert result["retry_count"] == 3
    assert len(calls) == 10
    assert len(model.prompts) == 5


def test_third_repair_can_succeed(monkeypatch, tmp_path):
    result, _ = invoke(
        monkeypatch,
        tmp_path,
        FakeModel("Plan", "Initial", "Repair 1", "Repair 2", "Repair 3"),
        [(1, "lint", ""), (1, "test", "")] * 3 + [(0, "", ""), (0, "", "")],
    )
    assert result["pipeline_status"] == "completed"
    assert result["retry_count"] == 3


def test_execution_exceptions_cannot_be_masked_by_green_checks(monkeypatch, tmp_path):
    result, _ = invoke(
        monkeypatch,
        tmp_path,
        FakeModel("Plan", *[RuntimeError("API down")] * 4),
        [(0, "", ""), (0, "", "")] * 4,
    )
    assert result["pipeline_status"] == "failed"
    assert "Execution failed: RuntimeError: API down" in result["error_log"]


def test_planning_failure_stops_before_gate(monkeypatch, tmp_path):
    def unexpected_input(_):
        pytest.fail("Planning failure must not reach the gate")

    monkeypatch.setattr("builtins.input", unexpected_input)
    monkeypatch.setattr(pipeline, "run_process", lambda *_, **__: (0, "", ""))
    result = pipeline.build_pipeline(
        tmp_path, FakeModel(RuntimeError("API down"))
    ).invoke(initial_state())
    assert result["pipeline_status"] == "failed"
    assert "API down" in result["error_log"]


def test_model_tools_actually_write_files_and_start_commands_at_root(
    monkeypatch, tmp_path
):
    write = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "write_file",
                "args": {"path": "src/example.py", "content": "VALUE = 42\n"},
                "id": "write-1",
                "type": "tool_call",
            }
        ],
    )
    command = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "run_command",
                "args": {"command": "pwd"},
                "id": "command-1",
                "type": "tool_call",
            }
        ],
    )
    model = FakeModel("Plan", write, command, "Done")
    result, calls = invoke(
        monkeypatch, tmp_path, model, [(0, str(tmp_path), ""), (0, "", ""), (0, "", "")]
    )
    assert result["pipeline_status"] == "completed"
    assert (tmp_path / "src/example.py").read_text() == "VALUE = 42\n"
    assert calls[2] == "pwd"
    tool_reply = model.prompts[3][-1]
    assert isinstance(tool_reply, ToolMessage)
    assert json.loads(tool_reply.content)["stdout"] == str(tmp_path)


@pytest.mark.parametrize("path", ["../outside.py", ".git/config", "link/outside.py"])
def test_file_tool_rejects_escaping_paths(monkeypatch, tmp_path, path):
    (tmp_path / "link").symlink_to(tmp_path.parent, target_is_directory=True)
    write = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "write_file",
                "args": {"path": path, "content": "oops"},
                "id": "write-1",
                "type": "tool_call",
            }
        ],
    )
    model = FakeModel("Plan", write, "Done")
    invoke(monkeypatch, tmp_path, model, [(0, "", ""), (0, "", "")])
    assert "Tool failed: ValueError" in model.prompts[2][-1].content


def test_real_subprocess_captures_streams_and_root(tmp_path):
    command = [
        sys.executable,
        "-c",
        (
            "import os, sys; print(os.getcwd()); "
            "print('failure', file=sys.stderr); sys.exit(7)"
        ),
    ]
    code, stdout, stderr = pipeline.run_process(command, tmp_path)
    assert code == 7
    assert stdout.strip() == str(tmp_path)
    assert stderr == "failure\n"


def test_missing_command_becomes_failure(tmp_path):
    code, _, stderr = pipeline.run_process(
        ["/nonexistent/copilot-executable"], tmp_path
    )
    assert code == 127
    assert stderr


def test_timeout_retains_partial_output(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "COMMAND_TIMEOUT", 0.2)
    code, stdout, stderr = pipeline.run_process(
        [
            sys.executable,
            "-c",
            "import time; print('started', flush=True); time.sleep(20)",
        ],
        tmp_path,
    )
    assert code == 124
    assert "started" in stdout
    assert "Timed out" in stderr


def test_interrupt_at_gate_propagates(monkeypatch, tmp_path):
    def cancel(_):
        raise EOFError

    monkeypatch.setattr("builtins.input", cancel)
    monkeypatch.setattr(pipeline, "run_process", lambda *_, **__: (0, "", ""))
    with pytest.raises(EOFError):
        pipeline.build_pipeline(tmp_path, FakeModel("Plan")).invoke(initial_state())


def test_stream_updates_support_cli_accumulation(monkeypatch, tmp_path):
    monkeypatch.setattr("builtins.input", lambda _: "Approved")
    monkeypatch.setattr(pipeline, "run_process", lambda *_, **__: (0, "", ""))
    state = initial_state()
    for update in pipeline.build_pipeline(tmp_path, FakeModel("Plan", "Done")).stream(
        state, stream_mode="updates", config={"recursion_limit": sys.maxsize}
    ):
        for delta in update.values():
            state.update(delta)
    assert state["pipeline_status"] == "completed"
    assert state["architecture_plan"] == verification_plan("Plan")
    assert state["error_log"] == ""


@pytest.mark.parametrize("checks_pass", [True, False])
def test_cli_pr_runs_only_after_success(monkeypatch, tmp_path, checks_pass):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "copilot_pipeline.py",
            "Add feature",
            "--create-pr",
            "--branch",
            "feature/test",
        ],
    )
    monkeypatch.setattr("builtins.input", lambda _: "Approved")
    model = FakeModel("Plan", "Initial", "Repair 1", "Repair 2", "Repair 3")
    monkeypatch.setattr(pipeline, "ChatOpenAI", lambda **_: model)
    monkeypatch.setattr(
        pipeline,
        "run_process",
        lambda *_, **__: (0, "", "") if checks_pass else (1, "bad", ""),
    )
    actions = []
    monkeypatch.setattr(
        pipeline,
        "prepare_pr_branch",
        lambda root, branch: actions.append(("prepare", root, branch)),
    )

    def create_pr(root, state, branch):
        assert state["pipeline_status"] == "completed"
        assert state["error_log"] == ""
        actions.append(("pr", root, branch))

    monkeypatch.setattr(pipeline, "create_draft_pr", create_pr)
    assert pipeline.main() == (0 if checks_pass else 1)
    assert [action[0] for action in actions] == (
        ["prepare", "pr"] if checks_pass else ["prepare"]
    )


def test_pr_refuses_dirty_repository(monkeypatch, tmp_path):
    commands = []

    def checked(command, root):
        commands.append(command)
        return str(root) if command[1] == "rev-parse" else "?? unrelated.txt"

    monkeypatch.setattr(pipeline, "checked", checked)
    with pytest.raises(RuntimeError, match="clean working tree"):
        pipeline.prepare_pr_branch(tmp_path, "feature/test")
    assert len(commands) == 2  # No branch, commit, or push on a dirty checkout.


def test_pr_body_uses_file_and_commands_use_argument_lists(monkeypatch, tmp_path):
    commands = []

    def checked(command, root):
        assert root == tmp_path
        commands.append(command)
        if command[1] == "branch":
            return "feature/test"
        if command[1] == "status":
            return " M example.py"
        if command[:3] == ["gh", "pr", "create"]:
            body = pipeline.Path(command[command.index("--body-file") + 1]).read_text()
            assert "Approved architecture" in body
            assert "`ruff check .` passed" in body
            assert "`pytest` passed" in body
            return "https://github.com/example/repo/pull/1"
        return ""

    monkeypatch.setattr(pipeline, "checked", checked)
    state = initial_state()
    state.update(
        architecture_plan="Approved architecture",
        pipeline_status="completed",
        verification_results=[
            {"argv": ["ruff", "check", "."], "outcome": "passed", "exit_code": 0},
            {"argv": ["pytest"], "outcome": "passed", "exit_code": 0},
        ],
    )
    pipeline.create_draft_pr(tmp_path, state, "feature/test")
    assert ["git", "push", "--set-upstream", "origin", "feature/test"] in commands
    assert "--draft" in commands[-1]


@pytest.mark.parametrize(
    "writable,sandbox", [(False, "read-only"), (True, "workspace-write")]
)
def test_codex_uses_stdin_and_the_correct_sandbox(
    monkeypatch, tmp_path, writable, sandbox
):
    def fake_process(command, root, *, input_text, timeout_seconds):
        assert root == tmp_path
        assert command[:2] == ["codex", "exec"]
        assert command[command.index("--sandbox") + 1] == sandbox
        assert input_text == "System instructions\n\nTask and exact error log"
        assert command[-1] == "-"
        assert "Task and exact error log" not in command
        assert timeout_seconds == 900
        pipeline.Path(command[command.index("--output-last-message") + 1]).write_text(
            "Result"
        )
        return 0, "Result", "Progress output"

    monkeypatch.setattr(pipeline, "run_process", fake_process)
    result = pipeline.CodexBackend().generate(
        tmp_path, "System instructions", "Task and exact error log", writable=writable
    )
    assert result == "Result"


@pytest.mark.parametrize("failure", ["nonzero", "missing", "empty"])
def test_codex_failures_are_not_success(monkeypatch, tmp_path, failure):
    def fake_process(command, _root, **_kwargs):
        if failure == "empty":
            pipeline.Path(
                command[command.index("--output-last-message") + 1]
            ).write_text("")
        return (1 if failure == "nonzero" else 0), "", "CLI diagnostic"

    monkeypatch.setattr(pipeline, "run_process", fake_process)
    with pytest.raises(RuntimeError):
        pipeline.CodexBackend().generate(tmp_path, "System", "Task", writable=False)


def test_codex_cli_needs_no_api_key_and_keeps_gate_and_repair_flow(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["copilot_pipeline.py", "--backend", "codex", "Fix sprite tools"]
    )
    monkeypatch.setattr("builtins.input", lambda _: "Approved")
    calls = []
    outputs = iter(
        [
            (0, "", ""),
            (0, "", ""),
            (1, "lint failure", ""),
            (1, "test failure", ""),
            (0, "", ""),
            (0, "", ""),
        ]
    )

    def fake_process(command, _root, **_kwargs):
        if command == ["codex", "login", "status"]:
            return 0, "", "Logged in using ChatGPT\n"
        return next(outputs)

    def generate(_self, root, system, prompt, *, writable):
        assert root == tmp_path
        calls.append((writable, prompt))
        return (
            verification_plan("Approved architecture")
            if not writable
            else "Repaired files"
        )

    monkeypatch.setattr(pipeline, "run_process", fake_process)
    monkeypatch.setattr(pipeline.CodexBackend, "generate", generate)
    assert pipeline.main() == 0
    assert [writable for writable, _ in calls] == [False, True, True]
    assert "lint failure" in calls[-1][1]
    assert "test failure" in calls[-1][1]


def test_codex_subscription_backend_rejects_api_key_login(monkeypatch, tmp_path):
    monkeypatch.setattr(
        pipeline, "run_process", lambda *_: (0, "Logged in using an API key", "")
    )
    with pytest.raises(RuntimeError, match="sign in with ChatGPT"):
        pipeline.CodexBackend().check_auth(tmp_path)


def test_real_subprocess_accepts_prompt_through_stdin(tmp_path):
    code, stdout, stderr = pipeline.run_process(
        [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
        tmp_path,
        input_text="Prompt with `literal` $(text)\nand newlines",
    )
    assert code == 0
    assert stdout == "Prompt with `literal` $(text)\nand newlines\n"
    assert stderr == ""
