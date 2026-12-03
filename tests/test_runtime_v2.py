"""Offline regression coverage for worker capabilities and workflow configuration."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

import copilot_pipeline
from architech_pipeline import legacy
from architech_pipeline.config import WorkflowConfig, load_workflow
from architech_pipeline.runtime import (
    WorkerOutputError,
    WorkerRuntime,
    parse_worker_output,
)
from architech_pipeline.typesafe_adapter import TypeSafeDecisionService


def test_legacy_facade_has_identical_module_identity():
    assert copilot_pipeline is legacy


def test_workflow_defaults_and_project_override(tmp_path):
    assert load_workflow(tmp_path) == WorkflowConfig()
    (tmp_path / ".architech-pipeline.toml").write_text(
        'schema_version = 1\n[workflow]\nprofile="simple"\nmax_repairs=1\n'
    )
    assert load_workflow(tmp_path).profile == "simple"
    assert load_workflow(tmp_path, "review").profile == "review"
    assert load_workflow(tmp_path).max_repairs == 1


@pytest.mark.parametrize(
    "text",
    [
        "[workflow]\nunknown=1",
        "[verification]\ncommands=[]",
        "schema_version=true",
        '[workflow]\ndecision_mode="active"',
        "[workflow]\nconcurrency=3",
        "[workflow]\ncritique_rounds=3",
        "[workflow]\nmax_repairs=101",
        "[workflow]\nper_call_timeout=0",
        "[workflow]\nplanning_call_limit=true",
        "[workflow]\nprofile=[]",
    ],
)
def test_invalid_config_rejected(tmp_path, text):
    (tmp_path / ".architech-pipeline.toml").write_text(text)
    with pytest.raises((TypeError, ValueError)):
        load_workflow(tmp_path)


def test_codex_workers_are_readonly_and_json_only(tmp_path):
    calls = []

    class Backend:
        def generate(self, root, system, prompt, *, writable):
            calls.append((root, system, json.loads(prompt), writable))
            return '{"files":[{"path":"x.py","content":"pass"}]}'

    worker = WorkerRuntime(tmp_path, codex_backend=Backend())
    assert worker.run("implementer", "Return files", {"task": "feature"})["files"]
    assert calls[0][0] == tmp_path
    assert calls[0][3] is False
    assert "Never edit files" in calls[0][1]
    assert calls[0][2]["payload"] == {"task": "feature"}
    assert not (tmp_path / "x.py").exists()


def test_openai_worker_has_no_tools(tmp_path):
    class Model:
        def invoke(self, messages):
            assert len(messages) == 2
            return AIMessage(content='{"assessment":"ok"}')

    assert WorkerRuntime(tmp_path, "openai", llm=Model()).run(
        "reviewer", "Review", {}
    ) == {"assessment": "ok"}


@pytest.mark.parametrize(
    "text", ["[]", "null", '{"x":NaN}', '{"x":1,"x":2}', 'text {"x":1}', "{"]
)
def test_malformed_worker_results_fail_closed(text):
    with pytest.raises(WorkerOutputError):
        parse_worker_output(text)


def test_fenced_json_object_supported():
    assert parse_worker_output('```json\n{"ok":true}\n```') == {"ok": True}


def test_noncompat_cli_delegates_without_initializing_providers(monkeypatch):
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "architech_pipeline.cli",
        SimpleNamespace(main=lambda argv: calls.append(argv) or 2),
    )
    assert legacy.main(["--profile", "review", "task"]) == 2
    assert calls == [["--profile", "review", "task"]]


@pytest.mark.parametrize(
    "arguments",
    [["--status", "saved"], ["--list-runs"], ["--pause-after-item", "task"]],
)
def test_tracker_commands_dispatch_from_original_script(monkeypatch, arguments):
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "architech_pipeline.cli",
        SimpleNamespace(main=lambda argv: calls.append(argv) or 2),
    )
    assert legacy.main(arguments) == 2
    assert calls == [arguments]


def test_project_workflow_configuration_opts_in_existing_shortcut(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".architech-pipeline.toml").write_text('[workflow]\nprofile="review"\n')
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "architech_pipeline.cli",
        SimpleNamespace(main=lambda argv: calls.append(argv) or 2),
    )
    assert legacy.main(["--backend", "codex", "task"]) == 2
    assert len(calls) == 1


def test_typesafe_evaluator_cannot_mutate_request():
    request = {"state": {"x": 1}}

    def evaluate(detached):
        detached["state"]["x"] = 2
        return {"answer": "investigate"}

    assert TypeSafeDecisionService(evaluate).evaluate(request) == {
        "answer": "investigate"
    }
    assert request["state"]["x"] == 1


def test_typesafe_sdk_mapping_is_lazy_and_preserves_noul_semantics(monkeypatch):
    class Question:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class Client:
        def system_one(self, *, state, questions):
            assert state == {"failure": "example"}
            assert set(questions) == {"route", "scope", "severity"}
            return SimpleNamespace(
                choices={
                    "route": SimpleNamespace(
                        choice="inspect",
                        probabilities={"inspect": 0.8, "repair": 0.2},
                        confidence=0.8,
                    )
                },
                nouls={"scope": SimpleNamespace(noul=0.3)},
                scores={
                    "severity": SimpleNamespace(
                        score=1, probabilities=[0.2, 0.8], confidence=0.8
                    )
                },
            )

    monkeypatch.setitem(
        sys.modules,
        "typesafe_sdk",
        SimpleNamespace(
            Choice=Question, Noul=Question, Score=Question, TypeSafeClient=Client
        ),
    )
    service = TypeSafeDecisionService(client=Client())
    result = service.evaluate(
        {
            "state": {"failure": "example"},
            "questions": {
                "route": {
                    "kind": "choice",
                    "instructions": "Next?",
                    "criteria": {"inspect": "Inspect", "repair": "Repair"},
                },
                "scope": {"kind": "noul", "instructions": "Scope changed?"},
                "severity": {
                    "kind": "score",
                    "instructions": "Severity?",
                    "criteria": ["low", "high"],
                },
            },
        }
    )
    assert result["questions"]["route"]["value"] == "inspect"
    assert "confidence" not in result["questions"]["scope"]


def test_typesafe_missing_key_is_actionable(monkeypatch, tmp_path):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="TYPESAFE_API_KEY"):
        TypeSafeDecisionService().evaluate({})


def test_child_commands_do_not_inherit_provider_keys(tmp_path, monkeypatch):
    for name in ("OPENAI_API_KEY", "TYPESAFE_API_KEY", "CODEX_API_KEY"):
        monkeypatch.setenv(name, "synthetic-placeholder")
    command = [
        sys.executable,
        "-c",
        "import os; print([k for k in ('OPENAI_API_KEY','TYPESAFE_API_KEY','CODEX_API_KEY') if k in os.environ])",
    ]
    assert legacy.run_process(command, tmp_path) == (0, "[]\n", "")


def test_codex_cli_and_backend_errors_work_without_optional_openai(tmp_path):
    script = """
import builtins
from pathlib import Path
original = builtins.__import__
def without_openai(name, *args, **kwargs):
    if name == "langchain_openai":
        raise ModuleNotFoundError("Optional backend absent")
    return original(name, *args, **kwargs)
builtins.__import__ = without_openai
from architech_pipeline.cli import main
from architech_pipeline.runtime import WorkerRuntime
assert main(["--list-runs"]) == 0
try:
    WorkerRuntime(Path.cwd(), "openai").run("reviewer", "Review", {})
except RuntimeError as exc:
    assert "architech-devloop[openai]" in str(exc)
else:
    raise AssertionError("Missing optional backend was accepted")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
