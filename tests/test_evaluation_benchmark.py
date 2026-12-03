"""Fixed simulated replay: fixture integrity, evidence, coverage and regression.

Repeated fixture exports exercise evaluator behavior, not independent live runs.
Pending gates deliberately make the default success regression inconclusive.
"""

import copy
import hashlib
import itertools
import json
import subprocess
from pathlib import Path

import pytest

from tools import devloop_evaluation as adapter

ROOT = Path(__file__).resolve().parents[1] / "examples" / "evaluation"
MANIFEST = ROOT / "manifest.json"
NAMES = (
    "normal_completion", "repair", "bounded_failure", "tool_timeout",
    "interrupted_resumed", "pending_human_gate", "acceptance_mismatch",
)
EXPECTED = (True, True, False, False, True, None, False)


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def selected(bundle, reference):
    # Independent review of this suite's deliberately simple bundle pointers.
    prefix, field, index = reference["pointer"].split("/")
    assert prefix == "" and field == "exports" and str(int(index)) == index
    return bundle[field][int(index)]


def copy_suite(tmp_path):
    for name in ("manifest.json", "reports.json", "sidecars.json"):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    path = tmp_path / "manifest.json"
    return path, json.loads(path.read_text()), json.loads((tmp_path / "sidecars.json").read_text())


def save(path, manifest, sidecars=None):
    if sidecars is not None:
        side_path = path.parent / "sidecars.json"
        side_path.write_text(json.dumps(sidecars), encoding="utf-8")
        raw = hashlib.sha256(side_path.read_bytes()).hexdigest()
        for attempt in manifest["attempts"]:
            attempt["sidecar"]["raw_file_sha256"] = raw
    path.write_text(json.dumps(manifest), encoding="utf-8")


def replay(path, capsys, regression=False):
    arguments = ["benchmark", "--manifest", str(path)]
    if regression:
        arguments.append("--regression")
    code = adapter.main(arguments)
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert code == result["exit_code"]
    assert captured.err and "Traceback" not in captured.err
    return code, result


def test_independent_manifest_matrix_splits_bindings_and_inert_schema():
    manifest = json.loads(MANIFEST.read_text())
    reports = json.loads((ROOT / "reports.json").read_text())
    sidecars = json.loads((ROOT / "sidecars.json").read_text())
    assert reports["schema_version"] == sidecars["schema_version"] == 1
    assert len(reports["exports"]) == 16  # Fourteen final shapes plus two interrupted snapshots.
    assert len(sidecars["exports"]) == len(manifest["attempts"]) == 42
    assert len({row["attempt_id"] for row in manifest["attempts"]}) == 42
    assert manifest["scenarios"] == [
        {"scenario_id": name, "category": name,
         "split": "development" if index < 2 else "held_out",
         "contract_id": "state" if index == 6 else "check"}
        for index, name in enumerate(NAMES)
    ]
    assert manifest["comparison"] == {
        "baseline": {"workflow": "linear", "variant": "baseline"},
        "candidate": {"workflow": "tracked", "variant": "candidate"},
        "treatment_dimensions": [],
    }
    matrix = set()
    pointers = set()
    expectations = {row["attempt_id"]: row for row in manifest["expectations"]}
    for attempt in manifest["attempts"]:
        assert set(attempt) <= {
            "attempt_id", "scenario_id", "workflow", "report", "sidecar", "snapshot_id",
        }
        for field, filename, bundle in (
            ("report", "reports.json", reports), ("sidecar", "sidecars.json", sidecars),
        ):
            reference = attempt[field]
            assert reference["path"] == filename
            assert reference["raw_file_sha256"] == hashlib.sha256((ROOT / filename).read_bytes()).hexdigest()
            assert set(reference) == ({"path", "pointer", "raw_file_sha256", "report_sha256"}
                                      if field == "report" else {"path", "pointer", "raw_file_sha256"})
            value = selected(bundle, reference)
            if field == "report":
                assert digest(value) == reference["report_sha256"]
        sidecar = selected(sidecars, attempt["sidecar"])
        pointers.add(attempt["sidecar"]["pointer"])
        assert set(sidecar) == {"schema_version", "metadata", "observers", "observations", "measurements"}
        metadata = sidecar["metadata"]
        index = NAMES.index(attempt["scenario_id"])
        expected_status = (
            "failed" if index in (2, 3) else
            "awaiting_manual_confirmation" if index == 5 else "completed"
        )
        expected = expectations[attempt["attempt_id"]]
        assert set(expected) == {"attempt_id", "acceptance", "workflow_status"}
        assert expected["acceptance"] is EXPECTED[index]
        assert expected["workflow_status"] == expected_status
        report = selected(reports, attempt["report"])
        assert report["pipeline_status"] == expected_status
        assert metadata == {
            "scenario_id": NAMES[index], "category": NAMES[index],
            "variant": "baseline" if attempt["workflow"] == "linear" else "candidate",
            "repetition": metadata["repetition"],
            "split": "development" if index < 2 else "held_out", "execution_mode": "simulated",
            "model_version": "mock-v1", "prompt_version": "mock-v1",
            "code_version": "mock-v1", "environment_version": "mock-v1",
        }
        matrix.add((NAMES[index], attempt["workflow"], metadata["repetition"]))
        contract = manifest["contracts"][manifest["scenarios"][index]["contract_id"]]
        assert contract["schema_version"] == 1 and contract["requirements"]
        assert sidecar["observers"] == [{"producer_id": "mock", "role": "external_observer"}]
        assert sidecar["observations"]
        for row in sidecar["observations"] + sidecar["measurements"]:
            assert row["attempt_id"] == attempt["attempt_id"]
            assert row["report_sha256"] == attempt["report"]["report_sha256"]
            assert row["producer_id"] == "mock"
            assert row["source_receipt"]["reference"].startswith("simulated:")
        for observation in sidecar["observations"]:
            assert observation["source_receipt"]["sha256"] == digest(observation["observed"])
        if index == 4:
            assert attempt["snapshot_id"] == manifest["selections"][attempt["attempt_id"]] == "resumed"
        else:
            assert "snapshot_id" not in attempt and attempt["attempt_id"] not in manifest["selections"]
    assert matrix == set(itertools.product(NAMES, ("linear", "tracked"), (1, 2, 3)))
    assert len(pointers) == 42 and len(manifest["selections"]) == 6
    assert len(manifest["expectations"]) == 42
    assert {row["attempt_id"] for row in manifest["expectations"]} == {
        row["attempt_id"] for row in manifest["attempts"]
    }
    rules = manifest["regression"]
    assert len(rules) == 6
    assert rules[0]["scope"] == "overall" and rules[0]["minimum_pairs"] == 15
    assert {row["category"] for row in rules[1:]} == set(NAMES[2:])
    for row in rules:
        assert row["metric"] == "success_rate" and row["statistic"] == "rate"
        assert row["direction"] == "higher_better" and row["mode"] == "absolute"
        assert row["maximum_regression"] == 0
        if row["scope"] == "category":
            assert row["minimum_pairs"] == 3


def test_actual_normalization_acceptance_and_per_category_metrics():
    manifest, records = adapter.load_manifest(MANIFEST)
    assert len(records) == 42
    for row in records:
        index = NAMES.index(row["metadata"]["scenario_id"])
        assert row["acceptance"] is EXPECTED[index]
        assert row["acceptance_details"]["requirements"][0]["verdict"] is (index not in (2, 3, 6))
        if index == 6:
            assert row["declared_completed"] and row["acceptance"] is False
        if index == 5:
            assert not row["declared_completed"] and row["acceptance"] is None
    comparison = adapter.compare_attempts(records, manifest["comparison"])
    assert comparison["matched_pairs"] == 21 and comparison["unmatched"] == []
    assert sum(pair["split"] == "development" for pair in comparison["pairs"]) == 6
    assert sum(pair["split"] == "held_out" for pair in comparison["pairs"]) == 15
    assert set(comparison["cohorts"]) == {"simulated"}
    cohort = comparison["cohorts"]["simulated"]
    for category, result in cohort["per_category"].items():
        assert result["matched_pairs"] == 3 and result["selected_attempts"] == 6
        for arm in ("baseline", "candidate"):
            assert result[arm]["attempts"] == 3
            assert result[arm]["verified_successes"] == (3 if EXPECTED[NAMES.index(category)] is True else 0)
    for arm in ("baseline", "candidate"):
        result = cohort[arm]
        assert result["attempts"] == result["success_rate_denominator"] == 21
        assert result["verified_successes"] == result["verified_failures"] == 9
        assert result["unknown_acceptance"] == result["pending_workflows"] == 3
        assert result["success_rate"] == pytest.approx(9 / 21)
        assert result["acceptance_coverage"]["known_attempts"] == 18
        assert result["cost_basis"] == "synthetic"
        assert result["total_cost"] is result["cost_per_success"] is None
        timing = result["metrics"]["end_to_end_seconds"]
        assert timing["sample_count"] == 18 and timing["coverage"]["partial"] == 3
        assert timing["p50"] == 10 and timing["p95"] == 20 and timing["total"] is None
        for metric in ("provider_requests", "input_tokens", "output_tokens", "total_cost",
                       "active_execution_seconds", "human_waiting_seconds", "human_rescues",
                       "plan_approvals", "manual_confirmations", "retry_executions"):
            assert result["metrics"][metric]["coverage"]["unknown"] == 21
        repairs = result["metrics"]["scheduled_repairs"]
        assert repairs["coverage"]["partial"] == 21 and repairs["total"] is None
        assert repairs["measured_subtotals_by_unit"] == {"count": 12}
        timeouts = result["metrics"]["confirmed_timeouts"]
        assert timeouts["coverage"]["complete"] == 3 and timeouts["coverage"]["unknown"] == 18
        assert timeouts["measured_subtotals_by_unit"] == {"count": 3}


def test_read_only_cli_seed_pass_is_distinct_from_regression_and_task_success(capsys, monkeypatch):
    before = {path.name: path.read_bytes() for path in ROOT.iterdir()}

    def forbidden(*args, **kwargs):
        raise AssertionError("Offline replay must not launch subprocesses")

    monkeypatch.setattr(subprocess, "run", forbidden)
    code, result = replay(MANIFEST, capsys)
    assert code == 0
    assert result["seed_expectations"] == {"checked": 42, "failed_attempt_ids": [], "status": "pass"}
    assert "offline import replay" in result["execution"]
    assert all(row["selected_attempts"] == 6 for row in result["scenario_coverage"])
    code, result = replay(MANIFEST, capsys, regression=True)
    assert code == 3
    assert result["seed_expectations"] == {"checked": 42, "failed_attempt_ids": [], "status": "pass"}
    regression = result["regression"]
    assert regression["status"] == "inconclusive" and regression["split"] == "held_out"
    assert [row["matched_pairs"] for row in regression["results"]] == [15, 3, 3, 3, 3, 3]
    assert [row["status"] for row in regression["results"]] == [
        "inconclusive", "pass", "pass", "pass", "inconclusive", "pass",
    ]
    inconclusive = [row for row in regression["results"] if row["status"] == "inconclusive"]
    assert {(row["rule"]["scope"], row["rule"].get("category")) for row in inconclusive} == {
        ("overall", None), ("category", "pending_human_gate"),
    }
    assert all("coverage" in row["reason"] for row in inconclusive)
    assert all(row["baseline"] is None and row["candidate"] is None for row in inconclusive)
    assert {path.name: path.read_bytes() for path in ROOT.iterdir()} == before


@pytest.mark.parametrize("mutation", ["raw", "canonical", "receipt", "split", "version", "execute"])
def test_mutated_bindings_and_execution_fields_reject(tmp_path, capsys, mutation):
    path, manifest, sidecars = copy_suite(tmp_path)
    if mutation == "raw":
        manifest["attempts"][0]["sidecar"]["raw_file_sha256"] = "0" * 64
    elif mutation == "canonical":
        manifest["attempts"][0]["report"]["report_sha256"] = "0" * 64
    elif mutation == "receipt":
        sidecars["exports"][0]["observations"][0]["observed"]["exit_code"] = 1
        sidecars["exports"][0]["observations"][0]["observed"]["outcome"] = "failed"
    elif mutation == "split":
        sidecars["exports"][0]["metadata"]["split"] = "held_out"
    elif mutation == "version":
        sidecars["exports"][0]["schema_version"] = 2
    else:
        manifest["execute"] = ["devloop"]
    save(path, manifest, sidecars if mutation in ("receipt", "split", "version") else None)
    code, result = replay(path, capsys)
    assert code == 2 and result["error"]["type"] == "invalid_input"
    assert "comparison" not in result


@pytest.mark.parametrize("filename", ["manifest.json", "reports.json", "sidecars.json"])
def test_malformed_json_rejects_without_partial_results_or_input_changes(tmp_path, capsys, filename):
    path, manifest, _ = copy_suite(tmp_path)
    damaged = tmp_path / filename
    damaged.write_text('{"schema_version":1,', encoding="utf-8")
    if filename != "manifest.json":
        # Keep the raw binding valid so rejection exercises JSON decoding.
        raw = hashlib.sha256(damaged.read_bytes()).hexdigest()
        field = "report" if filename == "reports.json" else "sidecar"
        for attempt in manifest["attempts"]:
            attempt[field]["raw_file_sha256"] = raw
        save(path, manifest)
    before = {file.name: file.read_bytes() for file in tmp_path.iterdir()}
    code, result = replay(path, capsys)
    assert code == 2 and result["error"]["type"] == "invalid_input"
    assert "comparison" not in result and "seed_expectations" not in result
    assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == before


def test_wrong_expected_failure_cannot_pass_replay(tmp_path, capsys):
    path, manifest, _ = copy_suite(tmp_path)
    manifest["expectations"][12]["acceptance"] = True
    save(path, manifest)
    code, result = replay(path, capsys, regression=True)
    assert code == 1 and result["seed_expectations"]["failed_attempt_ids"] == ["2l1"]
    records = {row["attempt_id"]: row for row in result["comparison"]["records"]}
    assert records["2l1"]["acceptance"] is False


def test_resumed_snapshot_is_one_attempt_and_ambiguous_exports_require_selection():
    manifest, records = adapter.load_manifest(MANIFEST)
    final = next(row for row in records if row["attempt_id"] == "4l1")
    bundle = json.loads((ROOT / "reports.json").read_text())
    earlier = adapter.normalize_report(
        bundle["exports"][14], workflow="linear", attempt_id="4l1", snapshot_id="interrupted",
        metadata=final["metadata"], acceptance_contract=manifest["contracts"]["check"],
    )
    assert earlier["acceptance"] is None
    with pytest.raises(adapter.ValidationError, match="snapshot selection"):
        adapter.select_attempts(records + [earlier])
    selected_records = adapter.select_attempts(records + [earlier], selections=manifest["selections"])
    assert len(selected_records) == 42
    result = next(row for row in selected_records if row["attempt_id"] == "4l1")
    assert result["snapshot_id"] == "resumed" and result["acceptance"] is True
    assert result["metrics"]["scheduled_repairs"]["value"] == 1
    assert result["metrics"]["end_to_end_seconds"]["value"] == 20
    assert len(adapter.select_attempts(records + copy.deepcopy(records))) == 42


def test_unmatched_versions_and_ambiguous_arm_duplicates_are_disclosed(tmp_path):
    path, manifest, sidecars = copy_suite(tmp_path)
    sidecars["exports"][15]["metadata"]["environment_version"] = "mock-other"
    save(path, manifest, sidecars)
    _, records = adapter.load_manifest(path)
    result = adapter.compare_attempts(records, manifest["comparison"])
    assert result["matched_pairs"] == 20
    assert {row["attempt_id"] for row in result["unmatched"]} == {"2l1", "2t1"}
    assert all(row["reasons"] for row in result["unmatched"])
    duplicate = copy.deepcopy(records[0])
    duplicate["attempt_id"] = "another-attempt-same-arm-key"
    with pytest.raises(adapter.ValidationError, match="Ambiguous comparison pair"):
        adapter.compare_attempts(records + [duplicate], manifest["comparison"])


def latency_rule(**changes):
    return {"metric": "end_to_end_seconds", "statistic": "p95", "scope": "category",
            "category": "interrupted_resumed", "direction": "lower_better", "mode": "absolute",
            "maximum_regression": 2, "minimum_pairs": 3, **changes}


@pytest.mark.parametrize("after,direction,mode,bound,expected", [
    (22, "lower_better", "absolute", 2, "pass"),
    (22.01, "lower_better", "absolute", 2, "fail"),
    (18, "lower_better", "absolute", 0, "pass"),
    (18, "higher_better", "absolute", 2, "pass"),
    (17.99, "higher_better", "absolute", 2, "fail"),
    (22, "lower_better", "relative", 0.1, "pass"),
    (22.01, "lower_better", "relative", 0.1, "fail"),
])
def test_seed_latency_threshold_directions_and_boundaries(tmp_path, after, direction, mode, bound, expected):
    path, manifest, sidecars = copy_suite(tmp_path)
    for sidecar in sidecars["exports"][27:30]:
        row = sidecar["measurements"][0]
        row["value"] = after
        row["source_receipt"]["sha256"] = digest([0, after])
    save(path, manifest, sidecars)
    _, records = adapter.load_manifest(path)
    rule = latency_rule(direction=direction, mode=mode, maximum_regression=bound)
    result = adapter.evaluate_regressions(adapter.compare_attempts(records, manifest["comparison"]), [rule])
    assert result["status"] == expected and result["results"][0]["matched_pairs"] == 3


@pytest.mark.parametrize("mutation", ["samples", "partial", "invalid", "missing", "zero", "ratio"])
def test_seed_regression_inconclusive_on_insufficient_samples_coverage_or_ratios(tmp_path, mutation):
    path, manifest, sidecars = copy_suite(tmp_path)
    rule = latency_rule()
    if mutation == "samples":
        rule["minimum_pairs"] = 4
    elif mutation == "ratio":
        rule.update(metric="cost_per_success", statistic="rate")
    elif mutation == "missing":
        sidecars["exports"][27]["measurements"] = []
    elif mutation == "zero":
        rule["mode"] = "relative"
        for sidecar in sidecars["exports"][24:27]:
            sidecar["measurements"][0]["value"] = 0
            sidecar["measurements"][0]["source_receipt"]["sha256"] = digest([0, 0])
    else:
        row = sidecars["exports"][27]["measurements"][0]
        row["completeness"] = "partial" if mutation == "partial" else "complete"
        if mutation == "invalid":
            row["value"] = -1
    save(path, manifest, sidecars)
    _, records = adapter.load_manifest(path)
    result = adapter.evaluate_regressions(adapter.compare_attempts(records, manifest["comparison"]), [rule])
    assert result["status"] == "inconclusive" and result["results"][0]["reason"]


def test_current_failed_observation_causes_success_regression(tmp_path):
    path, manifest, sidecars = copy_suite(tmp_path)
    observation = sidecars["exports"][27]["observations"][0]
    observation["observed"].update(exit_code=1, outcome="failed")
    observation["source_receipt"]["sha256"] = digest(observation["observed"])
    save(path, manifest, sidecars)
    _, records = adapter.load_manifest(path)
    rule = {**manifest["regression"][3]}
    result = adapter.evaluate_regressions(adapter.compare_attempts(records, manifest["comparison"]), [rule])
    assert result["status"] == "fail"
    assert result["results"][0]["regression"] == pytest.approx(1 / 3)


def test_synthetic_cost_includes_unsuccessful_attempts_and_requires_full_coverage(tmp_path):
    path, manifest, sidecars = copy_suite(tmp_path)
    for index, sidecar in enumerate(sidecars["exports"]):
        value = 2 if EXPECTED[index // 6] is True else 3
        measurement = copy.deepcopy(sidecar["measurements"][0])
        measurement.update(metric="total_cost", value=value, unit="SYNTHETIC", completeness="complete")
        measurement["source_receipt"] = {"reference": "simulated:cost", "sha256": digest({"cost": value})}
        sidecar["measurements"].append(measurement)
    save(path, manifest, sidecars)
    _, records = adapter.load_manifest(path)
    summary = adapter.aggregate_attempts([row for row in records if row["source"]["workflow"] == "linear"])
    assert summary["verified_successes"] == 9
    assert summary["total_cost"] == 54 and summary["cost_per_success"] == 6
    assert summary["cost_basis"] == "synthetic" and summary["cost_unit"] == "SYNTHETIC"
    sidecars["exports"][0]["measurements"][-1]["completeness"] = "partial"
    save(path, manifest, sidecars)
    _, records = adapter.load_manifest(path)
    summary = adapter.aggregate_attempts([row for row in records if row["source"]["workflow"] == "linear"])
    assert summary["total_cost"] is summary["cost_per_success"] is None
    assert summary["measured_cost_subtotals_by_unit"] == {"SYNTHETIC": 54}
    assert summary["metrics"]["total_cost"]["coverage"]["partial"] == 1
