"""Deterministic acceptance evidence tests; receipts and observers are simulated."""

import copy

import pytest

from tools import devloop_evaluation as adapter

OBSERVER = [{"producer_id": "observer", "role": "external_observer"}]
COORDINATOR = [{"producer_id": "observer", "role": "coordinator"}]


def report(**changes):
    return {
        "schema_version": 1, "run_id": "run", "task": "offline fixture",
        "tasks": [], "pipeline_status": "completed", "candidate": {"id": "current"},
        "verification_results": [], **changes,
    }


def requirement(predicate="check_pass", **fields):
    defaults = {
        "check_pass": {"argv": ["pytest", "tests/test_feature.py"]},
        "artifact_sha256": {"artifact_id": "application", "sha256": "a" * 64},
        "state_equals": {"pointer": "/a~1b/0/~0value", "expected": True},
    }
    return {"id": "required", "predicate": predicate, **defaults[predicate], **fields}


def contract(*requirements):
    return {
        "schema_version": 1, "contract_id": "acceptance-v1",
        "requirements": list(requirements or (requirement(),)),
    }


def check(**changes):
    return {
        "argv": ["pytest", "tests/test_feature.py"], "exit_code": 0,
        "outcome": "passed", **changes,
    }


def observation(source, observed=None, **changes):
    observed = check() if observed is None else observed
    return {
        "requirement_id": "required", "producer_id": "observer",
        "evidence_kind": "check_pass", "attempt_id": "attempt",
        "report_sha256": adapter.canonical_digest(source),
        "source_receipt": {
            "reference": "external:receipt", "sha256": adapter.canonical_digest(observed),
        },
        "observed": observed, **changes,
    }


def evaluate(source=None, *, requirements=None, observations=None, **options):
    source = report() if source is None else source
    return adapter.normalize_report(
        source, attempt_id="attempt",
        acceptance_contract=contract() if requirements is None else requirements,
        observations=[observation(source)] if observations is None else observations,
        observers=options.pop("observers", OBSERVER), **options,
    )


def test_explicit_evidence_is_separate_from_completion_and_preserves_inputs():
    source = report()
    receipt = observation(source)
    inputs = copy.deepcopy((source, receipt))
    result = evaluate(source, observations=[receipt])
    assert result["acceptance"] is True
    assert result["declared_completed"] is True
    assert result["acceptance_contract"]["requirements_sha256"] == adapter.canonical_digest(
        contract()["requirements"],
    )
    assert (source, receipt) == inputs
    assert adapter.normalize_report(source)["acceptance"] is None
    assert evaluate(source, observations=[])["acceptance"] is None
    assert result["acceptance_details"]["requirements"][0]["verification_scopes"][0] == {
        "kind": "unclassified", "scope": ["Predicate observation only"],
        "limitations": ["No broader behavior or coverage inferred"],
    }
    limitations = " ".join(result["acceptance_details"]["limitations"])
    assert "cannot authenticate" in limitations
    assert "not measured code coverage" in limitations


def test_coordinator_requires_identical_retained_receipt_and_current_nonmissing_candidate():
    retained = check(candidate_id="current")
    source = report(verification_results=[retained])
    receipt = observation(source, retained, candidate_id="current")
    receipt["source_receipt"]["reference"] = "/verification_results/0"
    assert evaluate(source, observations=[receipt], observers=COORDINATOR)["acceptance"] is True
    for candidate in (None, "old"):
        changed = {**receipt, "candidate_id": candidate}
        assert evaluate(source, observations=[changed], observers=COORDINATOR)["acceptance"] is None
    for reference in ("/baseline_results/0", "/arbitrary/0", "/verification_results/01"):
        changed = copy.deepcopy(receipt)
        changed["source_receipt"]["reference"] = reference
        assert evaluate(source, observations=[changed], observers=COORDINATOR)["acceptance"] is None
    changed = copy.deepcopy(receipt)
    changed["observed"] = check(candidate_id="current", stdout="invented assertion")
    changed["source_receipt"]["sha256"] = adapter.canonical_digest(changed["observed"])
    assert evaluate(source, observations=[changed], observers=COORDINATOR)["acceptance"] is None


def test_nested_task_check_is_supported_but_stale_candidate_is_not():
    retained = check(candidate_id="current")
    source = report(tasks=[{"status": "completed", "evidence": [{"checks": [retained]}]}])
    receipt = observation(source, retained, candidate_id="current")
    receipt["source_receipt"]["reference"] = "/tasks/0/evidence/0/checks/0"
    assert evaluate(source, observations=[receipt], observers=COORDINATOR)["acceptance"] is True
    source["candidate"]["id"] = "new"
    receipt["report_sha256"] = adapter.canonical_digest(source)
    assert evaluate(source, observations=[receipt], observers=COORDINATOR)["acceptance"] is None


def test_missing_candidate_id_does_not_match_another_missing_identity():
    source = report(candidate={}, verification_results=[check()])
    receipt = observation(source)
    receipt["source_receipt"]["reference"] = "/verification_results/0"
    assert evaluate(source, observations=[receipt], observers=COORDINATOR)["acceptance"] is None


def test_historical_linear_requires_external_report_bound_observation():
    source = {
        "task": "historical", "pipeline_status": "completed", "retry_count": 0,
        "verification_results": [check()],
    }
    receipt = observation(source)
    receipt["source_receipt"]["reference"] = "/verification_results/0"
    assert evaluate(source, observations=[receipt], observers=COORDINATOR)["acceptance"] is None
    assert evaluate(source, observations=[receipt])["acceptance"] is True
    assert adapter.normalize_report(source)["acceptance"] is None


@pytest.mark.parametrize("binding", [
    {"attempt_id": "older"}, {"report_sha256": "0" * 64}, {"candidate_id": "older"},
])
@pytest.mark.parametrize("payload", [check(), check(outcome="failed", exit_code=1)])
def test_stale_passes_and_failures_are_unknown(binding, payload):
    source = report()
    result = evaluate(source, observations=[observation(source, payload, **binding)])
    assert result["acceptance"] is None
    assert result["acceptance_details"]["requirements"][0]["evidence_count"] == 0


def test_missing_attempt_identity_cannot_support_acceptance():
    source = report()
    result = adapter.normalize_report(
        source, acceptance_contract=contract(), observers=OBSERVER,
        observations=[observation(source)],
    )
    assert result["acceptance"] is None


@pytest.mark.parametrize("status", [
    "awaiting_manual", "awaiting_approval", "blocked", "interrupted", "failed", "planning",
])
def test_pending_manual_blocked_and_interrupted_work_cannot_pass(status):
    source = report(pipeline_status=status)
    assert evaluate(source)["acceptance"] is None
    assert evaluate(source)["declared_completed"] is False
    violation = observation(source, check(outcome="failed", exit_code=1))
    assert evaluate(source, observations=[violation])["acceptance"] is False


def test_outer_completion_cannot_hide_an_unfinished_tracked_task():
    source = report(tasks=[{"status": "blocked", "evidence": []}])
    result = evaluate(source)
    assert result["declared_completed"] is True
    assert result["acceptance"] is None


@pytest.mark.parametrize("outcome,exit_code", [
    ("failed", 1), ("accepted_baseline", 1), ("accepted_baseline", 0),
    ("timed_out", 124), ("error", 0),
])
def test_current_failures_and_waived_baselines_never_pass(outcome, exit_code):
    source = report()
    receipt = observation(source, check(outcome=outcome, exit_code=exit_code))
    assert evaluate(source, observations=[receipt])["acceptance"] is False


def test_passed_with_nonzero_exit_is_invalid_even_when_stale():
    source = report()
    receipt = observation(source, check(exit_code=2), report_sha256="0" * 64)
    with pytest.raises(adapter.ValidationError, match="nonzero"):
        evaluate(source, observations=[receipt])


def test_exact_argv_and_agent_assertions_cannot_be_substituted():
    source = report()
    for argv in (["pytest"], ["pytest tests/test_feature.py"], ["pytest", "other.py"]):
        assert evaluate(source, observations=[observation(source, check(argv=argv))])["acceptance"] is None
    result = evaluate(source, observers=[{"producer_id": "observer", "role": "agent"}])
    assert result["acceptance"] is None
    assert "Agent assertion" in " ".join(result["acceptance_details"]["requirements"][0]["reasons"])


def test_identical_duplicates_deduplicate_and_conflicting_duplicates_reject():
    source = report()
    receipt = observation(source)
    result = evaluate(source, observations=[receipt, copy.deepcopy(receipt)])
    assert len(result["observations"]) == 1
    assert result["acceptance_details"]["requirements"][0]["evidence_count"] == 1
    with pytest.raises(adapter.ValidationError, match="Conflicting duplicate"):
        evaluate(source, observations=[receipt, observation(source, check(outcome="failed", exit_code=1))])


@pytest.mark.parametrize("payload,expected", [
    ({"artifact_id": "application", "sha256": "a" * 64}, True),
    ({"artifact_id": "application", "sha256": "b" * 64}, False),
    ({"artifact_id": "application", "sha256": None}, None),
    ({"artifact_id": "application", "sha256": None, "exists": False}, False),
    ({"artifact_id": "other", "sha256": "a" * 64}, None),
])
def test_logical_artifact_digests_and_explicit_absence(payload, expected):
    source = report()
    result = evaluate(
        source, requirements=contract(requirement("artifact_sha256")),
        observations=[observation(source, payload, evidence_kind="artifact_sha256")],
    )
    assert result["acceptance"] is expected
    assert evaluate(source, requirements=contract(requirement("artifact_sha256")), observations=[])["acceptance"] is None


@pytest.mark.parametrize("state,expected", [
    ({"a/b": [{"~value": True}]}, True),
    ({"a/b": [{"~value": False}]}, False),
    ({"a/b": [{"~value": 1}]}, False),
    ({"a/b": []}, None), ({}, None),
])
def test_state_pointer_escapes_arrays_missing_locations_and_type_sensitive_values(state, expected):
    source = report()
    result = evaluate(
        source, requirements=contract(requirement("state_equals")),
        observations=[observation(source, {"state": state}, evidence_kind="state_equals")],
    )
    assert result["acceptance"] is expected


def test_empty_and_unsupported_contracts_do_not_pass():
    source = report()
    empty = {**contract(), "requirements": []}
    assert evaluate(source, requirements=empty, observations=[])["acceptance"] is None
    unknown = {**contract(), "requirements": [{"id": "required", "predicate": "llm_judge"}]}
    assert evaluate(source, requirements=unknown, observations=[])["acceptance"] is None
    mixed = contract(requirement(), {"id": "second", "predicate": "llm_judge"})
    assert evaluate(source, requirements=mixed)["acceptance"] is None
    mixed = contract(requirement(), requirement("artifact_sha256", id="artifact"))
    assert evaluate(source, requirements=mixed)["acceptance"] is None
    failure = observation(source, check(exit_code=1, outcome="failed"))
    assert evaluate(source, requirements=mixed, observations=[failure])["acceptance"] is False


def test_root_state_predicate_and_declared_verification_limits():
    source = report()
    scope = {"kind": "simulated", "scope": ["Mocked renderer state"], "limitations": ["No device input tested"]}
    receipt = observation(source, {"state": {"ready": True}}, evidence_kind="state_equals", verification_scope=scope)
    result = evaluate(
        source, requirements=contract(requirement("state_equals", pointer="", expected={"ready": True})),
        observations=[receipt],
    )
    assert result["acceptance"] is True
    assert result["acceptance_details"]["requirements"][0]["verification_scopes"] == [scope]


@pytest.mark.parametrize("patch", [
    {"schema_version": True}, {"schema_version": 2}, {"contract_id": ""},
    {"requirements": [requirement(), requirement()]},
    {"requirements_sha256": "0" * 64},
    {"requirements": [requirement(argv="pytest")]},
    {"requirements": [requirement("artifact_sha256", sha256="invalid")]},
    {"requirements": [requirement("state_equals", pointer="/~2")]},
    {"requirements": [requirement(extra="unsupported")]},
])
def test_invalid_contracts_reject(patch):
    with pytest.raises(adapter.ValidationError):
        adapter.validate_acceptance_contract({**contract(), **patch})


@pytest.mark.parametrize("field,value", [
    ("candidate_id", ""), ("report_sha256", "bad"), ("attempt_id", ""),
    ("producer_id", "undeclared"), ("requirement_id", "undeclared"),
    ("evidence_kind", "agent_assertion"),
    ("source_receipt", {"reference": "external", "sha256": "0" * 64}),
    ("verification_scope", {"kind": "tested", "scope": [], "limitations": []}),
])
def test_invalid_observation_structure_and_binding_fields_reject(field, value):
    source = report()
    with pytest.raises(adapter.ValidationError):
        evaluate(source, observations=[observation(source, **{field: value})])


def test_limits_and_malformed_observer_declarations_reject(monkeypatch):
    monkeypatch.setattr(adapter, "MAX_REQUIREMENTS", 0)
    with pytest.raises(adapter.ValidationError, match="capacity"):
        adapter.validate_acceptance_contract(contract())
    monkeypatch.setattr(adapter, "MAX_REQUIREMENTS", 100)
    monkeypatch.setattr(adapter, "MAX_OBSERVATIONS", 0)
    with pytest.raises(adapter.ValidationError, match="capacity"):
        evaluate()
    for observers in (OBSERVER + OBSERVER, [{"producer_id": "observer", "role": "trusted"}]):
        with pytest.raises(adapter.ValidationError):
            evaluate(observers=observers, observations=[])


def test_commands_references_and_artifact_ids_remain_inert(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Acceptance evaluation attempted filesystem access")

    monkeypatch.setattr(adapter.Path, "open", forbidden)
    source = report()
    argv = ["sh", "-c", "touch SHOULD_NOT_EXIST"]
    receipt = observation(source, check(argv=argv))
    receipt["source_receipt"]["reference"] = "../../untrusted/receipt.json"
    assert evaluate(source, requirements=contract(requirement(argv=argv)), observations=[receipt])["acceptance"] is True
    artifact = "../../untrusted/artifact"
    receipt = observation(source, {"artifact_id": artifact, "sha256": "a" * 64}, evidence_kind="artifact_sha256")
    assert evaluate(source, requirements=contract(requirement("artifact_sha256", artifact_id=artifact)), observations=[receipt])["acceptance"] is True
