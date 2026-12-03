"""The simple shortcut must never opt into the tracked coordinator implicitly."""

import json
import sys
from types import SimpleNamespace

import pytest

from architech_pipeline import legacy


@pytest.mark.parametrize("configured", [False, True])
def test_devloop_stays_linear_and_defaults_to_codex(monkeypatch, tmp_path, configured):
    monkeypatch.chdir(tmp_path)
    if configured:
        (tmp_path / ".architech-pipeline.toml").write_text(
            '[workflow]\nprofile="review"\n'
        )

    def unexpected_tracker(*args, **kwargs):
        pytest.fail("devloop must not enter the tracked coordinator")

    monkeypatch.setitem(
        sys.modules, "architech_pipeline.cli", SimpleNamespace(main=unexpected_tracker)
    )
    calls = []
    backend = SimpleNamespace(check_auth=lambda root: calls.append(("auth", root)))
    monkeypatch.setattr(legacy, "CodexBackend", lambda: backend)

    class LinearGraph:
        def stream(self, state, **kwargs):
            calls.append(("task", state["task"]))
            yield {"finish": {"pipeline_status": "completed"}}

    def build(root, model):
        assert root == tmp_path
        assert model is backend
        return LinearGraph()

    monkeypatch.setattr(legacy, "build_pipeline", build)
    report = tmp_path / "report.json"
    assert legacy.devloop_main(["Add feature", "--report", str(report)]) == 0
    assert calls == [("auth", tmp_path), ("task", "Add feature")]
    assert json.loads(report.read_text())["pipeline_status"] == "completed"


@pytest.mark.parametrize(
    "arguments", [["--profile", "review", "task"], ["--resume", "saved"]]
)
def test_devloop_rejects_max_options(arguments):
    with pytest.raises(SystemExit) as exc:
        legacy.devloop_main(arguments)
    assert exc.value.code == 2


def test_devloop_help_describes_linear_workflow(capsys):
    with pytest.raises(SystemExit) as exc:
        legacy.devloop_main(["--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "Linear Devloop" in help_text
    assert "--resume" not in help_text
    assert "devloop-max" in help_text
