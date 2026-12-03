import json
import tomllib
from pathlib import Path

import pytest

from architech_pipeline.config import WorkflowConfig, load_workflow
from architech_pipeline.evaluation import compare_runs, evaluate_run, load_recorded_run


def check(outcome="passed", candidate="a"):
    return {
        "argv": ["pytest"],
        "candidate_id": candidate,
        "outcome": outcome,
        "exit_code": 0 if outcome == "passed" else 1,
    }


def test_metrics_deduplicate_retained_checks_and_keep_unknown_telemetry():
    failed = check("failed")
    accepted = check("accepted_baseline", "b")
    run = {
        "pipeline_status": "completed",
        "worker_calls": 6,
        "repair_count": 1,
        "tasks": [
            {"status": "completed", "evidence": [{"checks": [failed, accepted]}]}
        ],
        "verification_results": [accepted],
        "baseline_results": [failed],
    }
    result = evaluate_run(run)
    assert result["completed"]
    assert result["completion_fraction"] == 1
    assert result["checks_recorded"] == 2
    assert result["checks_failed"] == 1
    assert result["accepted_baselines"] == 1
    assert result["baseline_checks_failed"] == 1
    assert result["human_interruptions"] is None
    assert result["elapsed_seconds"] is None
    assert result["cost_usd"] is None


def test_compare_only_measured_quantities_without_claiming_speedup():
    baseline = {
        "worker_calls": 10,
        "repair_count": 3,
        "human_interruptions": 2,
        "elapsed_seconds": 100,
        "cost_usd": 0.2,
    }
    candidate = {
        "worker_calls": 8,
        "repair_count": 1,
        "human_interruptions": 1,
        "elapsed_seconds": 120,
    }
    result = compare_runs(baseline, candidate)
    assert result["candidate_minus_baseline"]["worker_calls"] == -2
    assert result["candidate_minus_baseline"]["elapsed_seconds"] == 20
    assert result["candidate_minus_baseline"]["cost_usd"] is None
    assert "no causal improvement" in result["interpretation"]


@pytest.mark.parametrize("invalid", [-1, float("nan"), float("inf"), True, "unknown"])
def test_invalid_telemetry_is_unknown(invalid):
    result = evaluate_run(
        {
            "elapsed_seconds": invalid,
            "cost_usd": invalid,
            "human_interruptions": invalid,
        }
    )
    assert result["elapsed_seconds"] is None
    assert result["cost_usd"] is None
    assert result["human_interruptions"] is None


def test_load_report_offline(tmp_path):
    path = tmp_path / "report.json"
    path.write_text(json.dumps({"run_id": "recorded"}))
    assert load_recorded_run(path)["run_id"] == "recorded"
    path.write_text("[]")
    with pytest.raises(TypeError):
        load_recorded_run(path)


def test_packaging_and_example_are_valid_without_provider_installs(tmp_path):
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())
    assert project["project"]["requires-python"] == ">=3.11"
    assert (
        project["project"]["scripts"]["devloop"]
        == "architech_pipeline.legacy:devloop_main"
    )
    assert project["project"]["scripts"]["devloop-max"] == "architech_pipeline.cli:main"
    assert "ruff" not in project.get("tool", {})  # Preserve inherited lint rules.
    example = root / "examples" / "review.architech-pipeline.toml"
    (tmp_path / ".architech-pipeline.toml").write_text(example.read_text())
    assert load_workflow(tmp_path) == WorkflowConfig(critique_mode="lean")
    assert "live" in project["tool"]["pytest"]["ini_options"]["norecursedirs"]
