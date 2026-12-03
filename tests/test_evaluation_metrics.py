"""Offline arithmetic and snapshot tests; no provider usage is implied."""

import copy

import pytest

from tools import devloop_evaluation as adapter


def record(identity="attempt", verdict=True, status="completed", **metadata):
    source = {
        "task": identity, "pipeline_status": status, "retry_count": 2,
        "verification_results": [],
    }
    contract = {
        "schema_version": 1, "contract_id": "suite-v1", "requirements": [
            {"id": "check", "predicate": "check_pass", "argv": ["pytest"]},
        ],
    }
    observed = {"argv": ["pytest"], "exit_code": 0 if verdict else 1,
                "outcome": "passed" if verdict else "failed"}
    observation = {
        "requirement_id": "check", "producer_id": "external",
        "evidence_kind": "check_pass", "attempt_id": identity,
        "report_sha256": adapter.canonical_digest(source),
        "source_receipt": {"reference": "offline:receipt",
                           "sha256": adapter.canonical_digest(observed)},
        "observed": observed,
    }
    return adapter.normalize_report(
        source, attempt_id=identity, acceptance_contract=contract,
        observations=[] if verdict is None else [observation],
        observers=[{"producer_id": "external", "role": "external_observer"}],
        metadata={
            "scenario_id": "normal", "category": "normal", "variant": "baseline",
            "repetition": 1, "split": "held_out", "execution_mode": "simulated",
            "model_version": "model", "prompt_version": "prompt",
            "code_version": "code", "environment_version": "environment", **metadata,
        },
    )


def measurement(row, name, value, unit="count", completeness="complete"):
    row["metrics"][name] = adapter._metric(
        value, unit=unit, scope=name, digest=row["source"]["report_sha256"],
        completeness=completeness, mode=row["metadata"]["execution_mode"],
        reason="Explicit simulated measurement",
    )
    return row


def test_failed_costs_are_included_in_success_cost_and_all_attempt_denominator():
    success = measurement(record("success"), "total_cost", 2, "USD")
    failure = measurement(record("failure", False), "total_cost", 3, "USD")
    result = adapter.aggregate_attempts([success, failure])
    assert result["attempts"] == result["success_rate_denominator"] == 2
    assert result["verified_successes"] == result["verified_failures"] == 1
    assert result["success_rate"] == 0.5
    assert result["total_cost"] == result["cost_per_success"] == 5
    assert result["cost_basis"] == "synthetic"
    assert result["metrics"]["total_cost"]["coverage"]["complete"] == 2


def test_pending_and_unknown_attempts_are_not_removed_or_counted_as_success():
    rows = [record("success"), record("failure", False), record("unknown", None),
            record("manual", True, "awaiting_manual"), record("blocked", None, "blocked")]
    result = adapter.aggregate_attempts(rows)
    assert result["attempts"] == 5
    assert result["verified_successes"] == 1
    assert result["verified_failures"] == 1
    assert result["unknown_acceptance"] == 3
    assert result["pending_workflows"] == 2
    assert result["success_rate"] == 0.2
    assert result["acceptance_coverage"]["fraction"] == 0.4
    assert result["acceptance_coverage"]["known_requirements"] == 3


def test_empty_and_zero_success_ratios_are_null():
    empty = adapter.aggregate_attempts([])
    assert empty["success_rate"] is empty["total_cost"] is empty["cost_per_success"] is None
    assert empty["success_rate_denominator"] == 0
    failed = adapter.aggregate_attempts([measurement(record("failure", False), "total_cost", 3, "USD")])
    assert failed["total_cost"] == 3
    assert failed["success_rate"] == 0
    assert failed["cost_per_success"] is None


@pytest.mark.parametrize("state", ["unknown", "invalid", "partial"])
def test_incomplete_costs_have_subtotals_but_never_complete_total_or_ratio(state):
    first = measurement(record("a"), "total_cost", 2, "USD")
    second = measurement(record("b", False), "total_cost", 3, "USD", state)
    result = adapter.aggregate_attempts([first, second])
    assert result["total_cost"] is result["cost_per_success"] is None
    assert result["metrics"]["total_cost"]["coverage"][state] == 1
    assert result["measured_cost_subtotals_by_unit"] == {"USD": 5 if state == "partial" else 2}


def test_different_currencies_and_scopes_cannot_form_totals_or_quantiles():
    first = measurement(record("a"), "total_cost", 2, "USD")
    second = measurement(record("b"), "total_cost", 3, "EUR")
    result = adapter.aggregate_attempts([first, second])
    assert result["total_cost"] is result["cost_unit"] is None
    assert result["measured_cost_subtotals_by_unit"] == {"EUR": 3, "USD": 2}
    second["metrics"]["total_cost"].update(unit="USD", scope="subscription estimate")
    metric = adapter.aggregate_attempts([first, second])["metrics"]["total_cost"]
    assert metric["total"] is metric["p50"] is None


@pytest.mark.parametrize("values,p50,p95", [
    ([], None, None), ([7], 7, 7), ([4, 1, 3, 2], 2, 4),
    (list(range(1, 21)), 10, 19),
])
def test_nearest_rank_boundaries(values, p50, p95):
    assert adapter.nearest_rank(values, 0.5) == p50
    assert adapter.nearest_rank(values, 0.95) == p95


@pytest.mark.parametrize("values,percentile", [
    ([True], 0.5), ([-1], 0.5), ([float("nan")], 0.5),
    ([1], 0), ([1], 1.1), ([1], True),
])
def test_invalid_percentiles_and_samples_reject(values, percentile):
    with pytest.raises(adapter.ValidationError):
        adapter.nearest_rank(values, percentile)


def test_metric_coverage_and_complete_sample_quantiles_are_explicit():
    rows = [record(str(index)) for index in range(4)]
    measurement(rows[0], "end_to_end_seconds", 10, "seconds")
    measurement(rows[1], "end_to_end_seconds", 20, "seconds", "partial")
    measurement(rows[3], "end_to_end_seconds", "invalid", "seconds")
    metric = adapter.aggregate_attempts(rows)["metrics"]["end_to_end_seconds"]
    assert metric["coverage"] == {
        "eligible": 4, "measured": 2, "complete": 1, "partial": 1,
        "unknown": 1, "invalid": 1, "complete_fraction": 0.25,
    }
    assert metric["sample_count"] == 1
    assert metric["p50"] == metric["p95"] == 10
    assert metric["total"] is None
    assert metric["measured_subtotals_by_unit"] == {"seconds": 30}


def test_parallel_effort_and_event_scopes_remain_independent():
    source = {
        "schema_version": 1, "run_id": "run", "task": "fixture",
        "pipeline_status": "completed", "tasks": [], "repair_count": 2,
        "worker_calls": 4, "worker_jobs": {
            "a": {"elapsed_seconds": 5}, "b": {"elapsed_seconds": 7},
        },
    }
    row = adapter.normalize_report(source, attempt_id="tracked",
                                   metadata={"execution_mode": "simulated"})
    for name, value in (("retry_executions", 1), ("provider_requests", 9),
                        ("human_rescues", 1), ("plan_approvals", 2),
                        ("manual_confirmations", 3), ("confirmed_timeouts", 1),
                        ("confirmed_failures", 2), ("input_tokens", 100),
                        ("output_tokens", 20)):
        measurement(row, name, value, "tokens" if "tokens" in name else "count")
    metrics = adapter.aggregate_attempts([row])["metrics"]
    assert metrics["worker_effort_seconds"]["measured_subtotals_by_unit"] == {"seconds": 12}
    assert metrics["end_to_end_seconds"]["sample_count"] == 0
    assert metrics["active_execution_seconds"]["total"] is None
    assert metrics["human_waiting_seconds"]["total"] is None
    assert metrics["scheduled_repairs"]["measured_subtotals_by_unit"] == {"count": 2}
    assert metrics["scheduled_repairs"]["total"] is None
    assert metrics["reserved_worker_calls"]["measured_subtotals_by_unit"] == {"count": 4}
    for name, expected in (("retry_executions", 1), ("provider_requests", 9),
                           ("human_rescues", 1), ("plan_approvals", 2),
                           ("manual_confirmations", 3), ("confirmed_timeouts", 1)):
        assert metrics[name]["total"] == expected


def test_identical_exports_deduplicate_without_mutating_inputs():
    row = record()
    duplicate = copy.deepcopy(row)
    duplicate["source"].update(raw_file_sha256="a" * 64, bundle_pointer="/reports/0")
    for metric in duplicate["metrics"].values():
        metric["provenance"]["pointer"] = "/reports/0/measurement"
    before = copy.deepcopy([row, duplicate])
    assert adapter.aggregate_attempts([row, duplicate])["attempts"] == 1
    assert [row, duplicate] == before


def test_resumed_cumulative_snapshots_require_selection_and_are_never_summed():
    first = measurement(record(), "total_cost", 2, "USD")
    resumed = copy.deepcopy(first)
    resumed.update(snapshot_id="resumed")
    resumed["source"]["report_sha256"] = "b" * 64
    measurement(resumed, "total_cost", 5, "USD")
    with pytest.raises(adapter.ValidationError, match="snapshot selection"):
        adapter.aggregate_attempts([first, resumed])
    for selector in ("resumed", {"report_sha256": "b" * 64},
                     {"snapshot_id": "resumed", "report_sha256": "b" * 64}):
        result = adapter.aggregate_attempts([first, resumed], selections={"attempt": selector})
        assert result["attempts"] == 1
        assert result["total_cost"] == 5


@pytest.mark.parametrize("selection", ["missing", {}, {"extra": "x"},
                                         {"report_sha256": "invalid"}])
def test_invalid_or_unresolved_snapshot_selection_rejects(selection):
    with pytest.raises(adapter.ValidationError):
        adapter.select_attempts([record()], selections={"attempt": selection})


def test_unknown_selection_conflicting_snapshot_and_missing_attempt_reject():
    row = record()
    with pytest.raises(adapter.ValidationError):
        adapter.select_attempts([row], selections={"other": "snapshot"})
    conflict = copy.deepcopy(row)
    conflict["metadata"]["repetition"] = 2
    with pytest.raises(adapter.ValidationError, match="Conflicting"):
        adapter.select_attempts([row, conflict])
    row["attempt_id"] = None
    with pytest.raises(adapter.ValidationError):
        adapter.aggregate_attempts([row])


def test_mixed_modes_capacity_and_arithmetic_overflow_reject(monkeypatch):
    with pytest.raises(adapter.ValidationError, match="cohorts"):
        adapter.aggregate_attempts([record("a"), record("b", execution_mode="live")])
    rows = [measurement(record(str(index)), "total_cost", 1e308, "USD") for index in range(2)]
    with pytest.raises(adapter.ValidationError, match="arithmetic"):
        adapter.aggregate_attempts(rows)
    monkeypatch.setattr(adapter, "MAX_ATTEMPTS", 1)
    with pytest.raises(adapter.ValidationError, match="capacity"):
        adapter.select_attempts([record("a"), record("b")])
