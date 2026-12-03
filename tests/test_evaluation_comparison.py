"""Matched observational cohorts and held-out regression policy tests."""

import copy

import pytest

from tools import devloop_evaluation as adapter

SPEC = {
    "baseline": {"workflow": "linear", "variant": "baseline"},
    "candidate": {"workflow": "tracked", "variant": "candidate"},
    "treatment_dimensions": [],
}


def attempt(identity, arm, repetition=1, verdict=True, **metadata):
    source = {"task": identity, "pipeline_status": "completed", "verification_results": []}
    if arm == "baseline":
        source["retry_count"] = 0
    else:
        source.update(schema_version=1, run_id=identity, tasks=[], repair_count=0)
    observed = {"argv": ["pytest"], "exit_code": 0 if verdict else 1,
                "outcome": "passed" if verdict else "failed"}
    contract = {"schema_version": 1, "contract_id": "suite", "requirements": [
        {"id": "required", "predicate": "check_pass", "argv": ["pytest"]},
    ]}
    return adapter.normalize_report(
        source, attempt_id=identity, acceptance_contract=contract,
        observers=[{"producer_id": "observer", "role": "external_observer"}],
        observations=[] if verdict is None else [{
            "requirement_id": "required", "producer_id": "observer",
            "evidence_kind": "check_pass", "attempt_id": identity,
            "report_sha256": adapter.canonical_digest(source), "observed": observed,
            "source_receipt": {"reference": "offline:receipt",
                               "sha256": adapter.canonical_digest(observed)},
        }],
        metadata={"scenario_id": "normal", "category": "normal", "variant": arm,
                  "repetition": repetition, "split": "held_out", "execution_mode": "simulated",
                  "model_version": "model", "prompt_version": "prompt", "code_version": "code",
                  "environment_version": "environment", **metadata},
    )


def metric(row, name, value, unit="seconds", completeness="complete"):
    row["metrics"][name] = adapter._metric(
        value, unit=unit, scope=name, completeness=completeness,
        mode=row["metadata"]["execution_mode"], reason="Simulated bound measurement",
        digest=row["source"]["report_sha256"],
    )
    return row


def cohort(before=10, after=11, **metadata):
    rows = []
    for repetition in range(1, 4):
        for arm, duration in (("baseline", before), ("candidate", after)):
            row = attempt(f"{arm}-{repetition}", arm, repetition, **metadata)
            metric(row, "end_to_end_seconds", duration)
            metric(row, "total_cost", 2 if arm == "baseline" else 3, "USD")
            rows.append(row)
    return rows


def rule(**changes):
    return {"metric": "end_to_end_seconds", "statistic": "p95", "scope": "overall",
            "direction": "lower_better", "mode": "relative", "maximum_regression": 0.1,
            "minimum_pairs": 3, **changes}


def regress(rows, *rules):
    return adapter.evaluate_regressions(adapter.compare_attempts(rows, SPEC), list(rules or [rule()]))


def test_repeated_cases_match_with_sample_sizes_and_per_category_results():
    result = adapter.compare_attempts(cohort(), SPEC)
    assert result["matched_pairs"] == 3
    assert result["selected_attempts"] == 6
    assert result["unmatched"] == []
    simulated = result["cohorts"]["simulated"]
    assert simulated["baseline"]["attempts"] == simulated["candidate"]["attempts"] == 3
    assert simulated["per_category"]["normal"]["matched_pairs"] == 3
    assert simulated["baseline"]["metrics"]["end_to_end_seconds"]["sample_count"] == 3
    assert "observational" in " ".join(result["limitations"])


@pytest.mark.parametrize("field,value", [
    ("model_version", "other"), ("prompt_version", "other"),
    ("code_version", "other"), ("environment_version", "other"),
    ("scenario_id", "other"), ("category", "other"), ("repetition", 2),
    ("split", "development"), ("execution_mode", "live"),
])
def test_unmatched_metadata_is_disclosed(field, value):
    rows = [attempt("b", "baseline"), attempt("c", "candidate", **{field: value})]
    result = adapter.compare_attempts(rows, SPEC)
    assert result["matched_pairs"] == 0
    assert len(result["unmatched"]) == 2
    assert all(item["reasons"] for item in result["unmatched"])


def test_treatment_versions_can_differ_only_when_declared_and_still_cannot_be_missing():
    rows = [attempt("b", "baseline"), attempt("c", "candidate", code_version="new")]
    spec = {**SPEC, "treatment_dimensions": ["code_version"]}
    assert adapter.match_attempts(rows, spec)["matched_pairs"] == 1
    rows[1]["metadata"]["code_version"] = None
    result = adapter.match_attempts(rows, spec)
    assert result["matched_pairs"] == 0
    assert any("Missing metadata" in reason for item in result["unmatched"] for reason in item["reasons"])


def test_requirements_identity_missing_contract_and_non_arm_variants_are_disclosed():
    rows = [attempt("b", "baseline"), attempt("c", "candidate")]
    changed = copy.deepcopy(rows[1]["acceptance_contract"])
    changed["requirements"][0]["argv"] = ["other-check"]
    changed.pop("requirements_sha256")
    rows[1]["acceptance_contract"] = adapter.validate_acceptance_contract(changed)
    assert adapter.match_attempts(rows, SPEC)["matched_pairs"] == 0
    rows[1]["acceptance"] = None
    rows[1]["acceptance_contract"] = None
    rows[1]["metadata"]["variant"] = "third-arm"
    result = adapter.match_attempts(rows, SPEC)
    reasons = " ".join(result["unmatched"][1]["reasons"])
    assert "comparison arm" in reasons and "acceptance contract" in reasons


def test_duplicate_arm_keys_reject_even_without_a_counterpart():
    rows = [attempt("b1", "baseline"), attempt("b2", "baseline")]
    with pytest.raises(adapter.ValidationError, match="Ambiguous comparison pair"):
        adapter.match_attempts(rows, SPEC)
    assert adapter.match_attempts([rows[0], copy.deepcopy(rows[0])], SPEC)["selected_attempts"] == 1


def test_simulated_and_live_pairs_are_never_pooled():
    rows = cohort()
    live = cohort(before=10, after=20, execution_mode="live")
    for row in live:
        old = row["attempt_id"]
        row["attempt_id"] = "live-" + old
        for receipt in row["observations"]:
            receipt["attempt_id"] = row["attempt_id"]
    result = adapter.compare_attempts(rows + live, SPEC)
    assert set(result["cohorts"]) == {"simulated", "live"}
    assert all(value["matched_pairs"] == 3 for value in result["cohorts"].values())
    regression = adapter.evaluate_regressions(result, [rule()])
    assert regression["status"] == "fail"
    assert {item["execution_mode"]: item["status"] for item in regression["results"]} == {
        "live": "fail", "simulated": "pass",
    }


@pytest.mark.parametrize("after,expected", [(11, "pass"), (11.01, "fail"), (9, "pass")])
def test_relative_regression_boundary(after, expected):
    result = regress(cohort(after=after))
    assert result["status"] == expected
    assert result["results"][0]["matched_pairs"] == 3
    assert result["results"][0]["regression"] == pytest.approx((after - 10) / 10)


@pytest.mark.parametrize("after,bound,expected", [(12, 2, "pass"), (12, 1.99, "fail")])
def test_absolute_regression_boundary(after, bound, expected):
    assert regress(cohort(after=after), rule(mode="absolute", maximum_regression=bound))["status"] == expected


def test_success_direction_all_attempt_denominator_and_unknown_eligibility():
    rows = cohort()
    rows[1]["acceptance"] = False
    success_rule = rule(metric="success_rate", statistic="rate", direction="higher_better",
                        mode="absolute", maximum_regression=1 / 3)
    result = regress(rows, success_rule)
    # Subtraction rounds 1 - 2/3 above the mathematically equal 1/3 bound.
    assert result["status"] == "pass"
    assert result["results"][0]["status"] == "pass"
    assert result["results"][0]["regression"] > success_rule["maximum_regression"]
    assert result["results"][0]["candidate"] == pytest.approx(2 / 3)
    assert regress(rows, {
        **success_rule, "maximum_regression": (1 / 3) * (1 - 1e-10),
    })["status"] == "fail"
    assert regress(rows, {**success_rule, "maximum_regression": 0.5})["status"] == "pass"
    assert regress(rows, {**success_rule, "maximum_regression": 0.25})["status"] == "fail"
    rows[1]["acceptance"] = None
    result = regress(rows, success_rule)
    assert result["status"] == "inconclusive"
    assert "coverage" in result["results"][0]["reason"]


@pytest.mark.parametrize("before,after,mode,bound,direction,expected", [
    (1, 1.1, "relative", 0.1, "lower_better", "pass"),
    (1, 1.10000000001, "relative", 0.1, "lower_better", "fail"),
    (0.1, 0.4, "absolute", 0.3, "lower_better", "pass"),
    (0.1, 0.40000000001, "absolute", 0.3, "lower_better", "fail"),
    (0.4, 0.1, "absolute", 0.3, "higher_better", "pass"),
    (0.40000000001, 0.1, "absolute", 0.3, "higher_better", "fail"),
    (0, 0, "absolute", 0, "lower_better", "pass"),
    (0, 1e-20, "absolute", 0, "lower_better", "fail"),
    (0, 2e-20, "absolute", 1e-20, "lower_better", "fail"),
])
def test_regression_roundoff_policy_preserves_real_excesses(
    before, after, mode, bound, direction, expected,
):
    result = regress(cohort(before=before, after=after), rule(
        mode=mode, maximum_regression=bound, direction=direction,
    ))
    assert result["status"] == expected
    assert result["results"][0]["status"] == expected


def test_cost_per_success_includes_failed_costs_and_requires_known_verdicts():
    rows = cohort()
    rows[1]["acceptance"] = False
    cost_rule = rule(metric="cost_per_success", statistic="rate", mode="absolute", maximum_regression=2.5)
    result = regress(rows, cost_rule)
    assert result["status"] == "pass"
    assert result["results"][0]["baseline"] == 2
    assert result["results"][0]["candidate"] == 4.5
    rows[1]["acceptance"] = None
    assert regress(rows, cost_rule)["status"] == "inconclusive"
    for row in rows:
        row["acceptance"] = False
    assert regress(rows, cost_rule)["status"] == "inconclusive"


@pytest.mark.parametrize("completeness", ["partial", "unknown", "invalid"])
def test_regression_requires_full_coverage(completeness):
    rows = cohort()
    rows[1]["metrics"]["end_to_end_seconds"]["completeness"] = completeness
    assert regress(rows)["status"] == "inconclusive"


def test_incompatible_currency_and_zero_relative_baseline_are_inconclusive():
    rows = cohort()
    for row in rows:
        if row["metadata"]["variant"] == "candidate":
            row["metrics"]["total_cost"]["unit"] = "EUR"
    cost_rule = rule(metric="total_cost", statistic="total")
    assert regress(rows, cost_rule)["status"] == "inconclusive"
    result = regress(cohort(before=0, after=0))
    assert result["status"] == "inconclusive"
    assert "zero baseline" in result["results"][0]["reason"]
    assert regress(cohort(before=0, after=0), rule(mode="absolute"))["status"] == "pass"


def test_development_samples_missing_categories_and_insufficient_pairs_are_inconclusive():
    assert regress(cohort(split="development"))["status"] == "inconclusive"
    assert regress(cohort()[:4])["results"][0]["matched_pairs"] == 2
    assert regress(cohort()[:4])["status"] == "inconclusive"
    category_rule = rule(scope="category", category="missing")
    result = regress(cohort(), category_rule)
    assert result["status"] == "inconclusive"
    assert result["results"][0]["matched_pairs"] == 0
    assert regress(cohort(), rule(scope="category", category="normal"))["status"] == "pass"


def test_unmatched_categories_show_zero_pairs_without_contaminating_matched_metrics():
    rows = cohort() + [attempt("unmatched", "candidate", category="timeout", scenario_id="timeout")]
    result = adapter.compare_attempts(rows, SPEC)
    simulated = result["cohorts"]["simulated"]
    assert simulated["all_attempts"]["candidate"]["attempts"] == 4
    assert simulated["candidate"]["attempts"] == 3
    assert simulated["per_category"]["timeout"]["matched_pairs"] == 0
    assert simulated["per_category"]["timeout"]["selected_attempts"] == 1
    assert simulated["per_category"]["timeout"]["candidate"]["attempts"] == 0


def test_overall_status_fail_then_inconclusive_then_pass_and_empty_rules():
    missing = rule(scope="category", category="missing")
    assert regress(cohort(), rule(), missing)["status"] == "inconclusive"
    assert regress(cohort(after=20), rule(), missing)["status"] == "fail"
    assert regress(cohort(), rule())["status"] == "pass"
    assert adapter.evaluate_regressions(adapter.match_attempts([], SPEC), [rule()])["status"] == "inconclusive"
    assert adapter.evaluate_regressions(adapter.match_attempts([], SPEC), [])["status"] == "inconclusive"


@pytest.mark.parametrize("changes", [
    {"minimum_pairs": 0}, {"minimum_pairs": True}, {"maximum_regression": -1},
    {"maximum_regression": True}, {"mode": "automatic"}, {"direction": "other"},
    {"scope": "development"}, {"scope": "category"}, {"category": "normal"},
    {"metric": "success_rate", "statistic": "p95"}, {"statistic": "median"},
])
def test_invalid_regression_rules_reject(changes):
    with pytest.raises(adapter.ValidationError):
        regress(cohort(), rule(**changes))


@pytest.mark.parametrize("spec", [
    {**SPEC, "treatment_dimensions": ["split"]},
    {**SPEC, "treatment_dimensions": ["code_version", "code_version"]},
    {**SPEC, "candidate": SPEC["baseline"]},
    {**SPEC, "baseline": {"workflow": "linear"}},
])
def test_invalid_comparison_specs_reject(spec):
    with pytest.raises(adapter.ValidationError):
        adapter.match_attempts([], spec)


def test_comparison_preserves_inputs_and_snapshot_selection_is_shared():
    rows = cohort()
    earlier = copy.deepcopy(rows[0])
    earlier["snapshot_id"] = "earlier"
    earlier["source"]["report_sha256"] = "a" * 64
    rows.append(earlier)
    before = copy.deepcopy(rows)
    with pytest.raises(adapter.ValidationError, match="snapshot selection"):
        adapter.compare_attempts(rows, SPEC)
    result = adapter.compare_attempts(rows, SPEC, selections={
        rows[0]["attempt_id"]: rows[0]["snapshot_id"],
    })
    assert result["matched_pairs"] == 3
    assert rows == before
