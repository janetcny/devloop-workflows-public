"""Offline adapter contract tests; no workflow or provider is launched."""

import ast
import hashlib
import json
from pathlib import Path

import pytest

from architech_pipeline.evaluation import evaluate_run
from tools import devloop_evaluation as adapter


def linear(**changes):
    return {
        "task": "offline fixture", "pipeline_status": "completed",
        "retry_count": 1, "verification_results": [], **changes,
    }


def tracked(**changes):
    return {
        "schema_version": 1, "task": "offline fixture", "run_id": "run",
        "pipeline_status": "completed", "tasks": [], "repair_count": 2,
        "worker_calls": 4, **changes,
    }


def test_canonical_identity_and_raw_bundle_provenance(tmp_path):
    report = linear(task="unicode: 雪")
    path = tmp_path / "bundle.json"
    raw = json.dumps({"a/b": [report]}, ensure_ascii=False, indent=3).encode()
    path.write_bytes(raw)
    result = adapter.load_report(path, pointer="/a~1b/0", attempt_id="attempt")
    expected = hashlib.sha256(json.dumps(
        report, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    ).encode()).hexdigest()
    assert result["source"]["report_sha256"] == expected
    assert result["source"]["raw_file_sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["source"]["bundle_pointer"] == "/a~1b/0"
    assert result["snapshot_id"] == expected
    assert result["attempt_id"] == "attempt"
    assert adapter.canonical_digest(dict(reversed(list(report.items())))) == expected


@pytest.mark.parametrize("factory,workflow,repairs", [
    (linear, "linear", 1), (tracked, "tracked", 2),
])
def test_adapters_preserve_existing_evaluator(factory, workflow, repairs):
    source = factory()
    before = json.dumps(source, sort_keys=True)
    result = adapter.normalize_report(source)
    assert result["source"]["workflow"] == workflow
    assert result["legacy_summary"] == evaluate_run(source)
    assert result["metrics"]["scheduled_repairs"]["value"] == repairs
    assert result["metrics"]["scheduled_repairs"]["completeness"] == "partial"
    assert result["declared_completed"] is True
    assert result["acceptance"] is None
    assert result["attempt_id"] is None
    assert all(value is None for value in result["metadata"].values())
    assert json.dumps(source, sort_keys=True) == before
    assert adapter.evaluate_run is evaluate_run


@pytest.mark.parametrize("status", [
    "awaiting_manual", "blocked", "interrupted", "planning", "failed",
])
def test_pending_or_failed_exports_do_not_become_success(status):
    result = adapter.normalize_report(linear(pipeline_status=status))
    assert result["declared_completed"] is False
    assert result["acceptance"] is None


def test_retained_checks_are_observations_not_acceptance():
    check = {"argv": ["pytest"], "exit_code": 1, "outcome": "accepted_baseline"}
    source = tracked(
        tasks=[{"status": "completed", "evidence": [{"checks": [check]}]}],
        verification_results=[check], baseline_results=[check],
    )
    result = adapter.normalize_report(source)
    assert result["legacy_summary"]["accepted_baselines"] == 1
    assert result["legacy_summary"]["baseline_checks_failed"] == 1
    assert result["acceptance"] is None


def test_reservations_repairs_archives_and_parallel_effort_have_separate_scopes():
    result = adapter.normalize_report(tracked(
        worker_jobs={"a": {"elapsed_seconds": 5}, "b": {"elapsed_seconds": 7}},
        history=[{"explicit_worker_retry": "a", "previous": {"elapsed_seconds": 3}}],
        telemetry={"node_seconds": {"build": 8}, "check_wall_seconds": 2},
    ))
    metrics = result["metrics"]
    assert metrics["reserved_worker_calls"]["value"] == 4
    assert metrics["provider_requests"]["value"] is None
    assert metrics["worker_effort_seconds"]["value"] == 15
    assert metrics["worker_effort_seconds"]["coverage"]["measured"] == 3
    assert metrics["worker_effort_seconds"]["completeness"] == "partial"
    assert metrics["archived_retry_receipts"]["value"] == 1
    assert metrics["retry_executions"]["value"] is None
    assert metrics["end_to_end_seconds"]["value"] is None
    assert metrics["automated_node_seconds"]["value"] == 8
    assert metrics["human_waiting_seconds"]["value"] is None


@pytest.mark.parametrize("invalid", [-1, True, "3", [], {}, 10 ** 400])
def test_invalid_optional_numbers_are_unknown_with_explicit_reason(invalid):
    result = adapter.normalize_report(tracked(
        worker_calls=invalid, cost_usd=invalid, elapsed_seconds=invalid,
        telemetry={"check_wall_seconds": invalid},
    ))
    for name in ("reserved_worker_calls", "reported_cost_usd",
                 "reported_elapsed_seconds", "check_wall_seconds"):
        assert result["metrics"][name]["value"] is None
        assert result["metrics"][name]["completeness"] == "invalid"
    assert result["legacy_summary"]["elapsed_seconds"] is None


@pytest.mark.parametrize("factory", [linear, tracked])
@pytest.mark.parametrize("duration_source,message", [
    ("workers", "Nonfinite worker effort arithmetic"),
    ("nodes", "Nonfinite node timing arithmetic"),
])
@pytest.mark.parametrize("durations", [
    [10 ** 308, 10 ** 308, 1.0],
    [1e308, 1e308],
    [10 ** 308, 10 ** 308],
])
def test_duration_sum_overflow_is_a_validation_error(
    factory, duration_source, message, durations,
):
    # Every input is finite; only accumulation exceeds the numeric boundary.
    assert all(adapter._number(value) for value in durations)
    if duration_source == "workers":
        patch = {"worker_jobs": {
            str(index): {"elapsed_seconds": value}
            for index, value in enumerate(durations)
        }}
    else:
        patch = {"telemetry": {"node_seconds": {
            str(index): value for index, value in enumerate(durations)
        }}}
    source = factory(**patch)
    before = json.dumps(source, sort_keys=True)
    with pytest.raises(adapter.ValidationError, match=message):
        adapter.normalize_report(source)
    assert json.dumps(source, sort_keys=True) == before


def test_partial_duration_coverage_does_not_silently_drop_bad_receipts():
    result = adapter.normalize_report(tracked(worker_jobs={
        "a": {"elapsed_seconds": 4}, "b": {}, "c": {"elapsed_seconds": "bad"},
    }))
    metric = result["metrics"]["worker_effort_seconds"]
    assert metric["value"] == 4
    assert metric["coverage"] == {
        "retained_receipts": 3, "measured": 1, "unknown": 1, "invalid": 1,
    }
    assert metric["completeness"] == "partial"
    assert result["metrics"]["total_cost"]["value"] is None


@pytest.mark.parametrize("patch", [
    {"tasks": {}}, {"tasks": [None]},
    {"tasks": [{"evidence": {}}]},
    {"tasks": [{"evidence": [{"checks": [None]}]}]},
    {"baseline_results": [None]}, {"verification_results": {}},
    {"verification_results": [{"argv": "pytest"}]},
    {"verification_results": [{"exit_code": True}]},
    {"worker_jobs": []}, {"worker_jobs": {"a": []}},
    {"worker_jobs": {"a": {"result": []}}},
    {"history": [None]},
    {"history": [{"explicit_worker_retry": "a", "previous": []}]},
    {"telemetry": []}, {"telemetry": {"node_seconds": []}},
])
def test_consumed_nested_structures_are_validated(patch):
    with pytest.raises(adapter.ValidationError):
        adapter.normalize_report(tracked(**patch))


@pytest.mark.parametrize("version", [None, True, "1", 0, 2])
def test_unknown_source_versions_rejected(version):
    with pytest.raises(adapter.ValidationError):
        adapter.normalize_report(tracked(schema_version=version))
    with pytest.raises(adapter.ValidationError):
        adapter.normalize_report(linear(schema_version=version))


def test_ambiguous_signatures_require_explicit_adapter():
    source = tracked(retry_count=1)
    with pytest.raises(adapter.ValidationError):
        adapter.normalize_report(source)
    assert adapter.normalize_report(source, workflow="tracked")["source"]["workflow"] == "tracked"
    with pytest.raises(adapter.ValidationError):
        adapter.normalize_report({"pipeline_status": "completed", "task": "x"})
    with pytest.raises(adapter.ValidationError):
        adapter.normalize_report(linear(), workflow="tracked")


def test_derived_operator_summaries_are_not_run_exports():
    for field in ("verification_boundaries", "orchestration_cost"):
        with pytest.raises(adapter.ValidationError):
            adapter.normalize_report(tracked(**{field: {}}), workflow="tracked")


@pytest.mark.parametrize("raw", [
    b'{"a":1,"a":2}', b'{"a":{"b":1,"b":2}}',
    b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e999}', b'\xff', b'{',
])
def test_invalid_json_duplicate_keys_and_nonfinite_numbers_rejected(tmp_path, raw):
    path = tmp_path / "input.json"
    path.write_bytes(raw)
    with pytest.raises(adapter.ValidationError):
        adapter.read_json(path)


def test_depth_file_cumulative_and_attempt_limits(tmp_path, monkeypatch):
    path = tmp_path / "input.json"
    path.write_text("[" * 65 + "0" + "]" * 65)
    with pytest.raises(adapter.ValidationError):
        adapter.read_json(path)
    path.write_text("{}")
    monkeypatch.setattr(adapter, "MAX_FILE_BYTES", 1)
    with pytest.raises(adapter.ValidationError):
        adapter.read_json(path)
    monkeypatch.setattr(adapter, "MAX_FILE_BYTES", 16)
    monkeypatch.setattr(adapter, "MAX_TOTAL_BYTES", 3)
    budget = adapter.InputBudget()
    adapter.read_json(path, budget=budget)
    with pytest.raises(adapter.ValidationError):
        adapter.read_json(path, budget=budget)
    budget = adapter.InputBudget()
    monkeypatch.setattr(adapter, "MAX_ATTEMPTS", 1)
    budget.reserve_attempt()
    with pytest.raises(adapter.ValidationError):
        budget.reserve_attempt()


@pytest.mark.parametrize("pointer", ["x", "/~2", "/~", "/01", "/-", "/-1", "/2"])
def test_pointer_failures_are_validation_errors(pointer):
    with pytest.raises(adapter.ValidationError):
        adapter.select_pointer([{}, {}], pointer)


@pytest.mark.parametrize("metadata", [
    {"repetition": True}, {"repetition": 0}, {"split": "test"},
    {"execution_mode": "offline"}, {"scenario_id": ""}, {"extra": 1},
])
def test_invalid_metadata_rejected(metadata):
    with pytest.raises(adapter.ValidationError):
        adapter.normalize_report(linear(), metadata=metadata)


def test_simulated_metadata_is_explicit_and_missing_values_remain_null():
    result = adapter.normalize_report(linear(), metadata={
        "scenario_id": "normal", "execution_mode": "simulated", "repetition": 1,
    })
    assert result["metadata"]["model_version"] is None
    assert result["metrics"]["scheduled_repairs"]["provenance"]["kind"] == "simulated"
    assert result["source"]["raw_file_sha256"] is None


def test_adapter_imports_only_pure_standard_library_and_existing_evaluator():
    tree = ast.parse(Path(adapter.__file__).read_text())
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(node.module)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"eval", "exec", "compile", "__import__"}
    assert set(imports) <= {
        "__future__", "argparse", "hashlib", "json", "math", "pathlib", "sys",
        "architech_pipeline.evaluation",
    }


def test_frozen_coordinator_sources_and_entrypoint_are_unchanged():
    root = Path(__file__).resolve().parents[1]

    def source_hashes():
        paths = [*sorted((root / "architech_pipeline").glob("*.py")),
                 root / "copilot_pipeline.py"]
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}

    before = source_hashes()
    adapter.normalize_report(linear())
    adapter.evaluate_run(linear())
    assert source_hashes() == before
