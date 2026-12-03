import copy

import pytest

from architech_pipeline.decisions import (
    AdvisoryDecisionService,
    FakeDecisionService,
    validate_decision,
)
from architech_pipeline.discussion import DiscussionService, validate_assessment
from architech_pipeline.policy import choose_route, next_action


def assessment(objections=None):
    return {
        "approach": "Inspect the existing interfaces",
        "findings": [
            {
                "statement": "The module exists",
                "kind": "observed",
                "evidence": ["repo:module.py"],
            }
        ],
        "objections": objections or [],
    }


def objection(disposition="investigate", blocking=True):
    return {
        "id": "risk",
        "statement": "Restart semantics are unclear",
        "blocking": blocking,
        "disposition": disposition,
        "evidence": ["repo:module.py"],
    }


class Runtime:
    def __init__(self, blocked=False):
        self.calls = []
        self.blocked = blocked

    def run(self, role, instructions, payload):
        self.calls.append((role, copy.deepcopy(payload)))
        objections = (
            [objection()] if self.blocked and role == "critical_reviewer" else []
        )
        return assessment(objections)


def test_independent_assessments_have_no_peer_answers_and_resume_reuses_jobs():
    runtime = Runtime()
    service = DiscussionService(runtime, {})
    progress = []
    result = service.run("feature", {"baseline": "clean"}, on_progress=progress.append)
    assert result["status"] == "ready"
    assert result["calls"] == 8
    assert len(progress) >= 16
    for _, payload in runtime.calls[:4]:
        assert payload["context"] == {"baseline": "clean"}
        assert "prior_assessments" not in payload
    resumed = service.run(
        "feature", {"baseline": "clean", "discussion_checkpoint": result["checkpoint"]}
    )
    assert resumed["calls"] == 8
    assert len(runtime.calls) == 8
    assert resumed["brief"] == result["brief"]


def test_blocking_dissent_cannot_be_outvoted():
    result = DiscussionService(Runtime(blocked=True), {}).run("feature", {})
    assert result["status"] == "needs_input"
    assert any(item["blocking"] for item in result["objections"])
    assert result["calls"] <= 19


def test_lean_discussion_uses_four_independent_assessments_and_one_critical_review():
    runtime = Runtime()
    result = DiscussionService(
        runtime, {"critique_mode": "lean", "critique_rounds": 2}
    ).run("feature", {})
    assert result["status"] == "ready"
    assert result["calls"] == 5  # Plus one later synthesis = six calls.
    assert [
        role
        for role, payload in runtime.calls
        if payload["stage"].startswith("critique")
    ] == ["critical_reviewer"]
    assert all("prior_assessments" not in payload for _, payload in runtime.calls[:4])
    assert len(runtime.calls[-1][1]["prior_assessments"]) == 4


def test_lean_investigation_is_one_followup_to_the_objection_owner():
    class ResolvingRuntime(Runtime):
        def run(self, role, instructions, payload):
            self.calls.append((role, payload))
            if role == "critical_reviewer":
                disposition = (
                    "resolved"
                    if payload["stage"].startswith("investigation")
                    else "investigate"
                )
                return assessment([objection(disposition)])
            return assessment()

    runtime = ResolvingRuntime()
    result = DiscussionService(
        runtime, {"critique_mode": "lean", "critique_rounds": 2}
    ).run("feature", {})
    assert result["status"] == "ready"
    assert result["calls"] == 6  # Plus later synthesis = seven maximum.
    assert runtime.calls[-1][0] == "critical_reviewer"
    assert runtime.calls[-1][1]["stage"] == "investigation-1"


def test_lean_mode_preserves_unresolved_dissent_instead_of_adding_rounds():
    runtime = Runtime(blocked=True)
    result = DiscussionService(
        runtime, {"critique_mode": "lean", "critique_rounds": 2}
    ).run("feature", {})
    assert result["status"] == "needs_input"
    assert result["calls"] == 6
    assert any(
        item["blocking"] and item["disposition"] != "resolved"
        for item in result["objections"]
    )


def test_call_budget_reserves_synthesis_and_incomplete_discussion_not_ready():
    runtime = Runtime()
    result = DiscussionService(runtime, {"planning_call_limit": 5}).run("feature", {})
    assert result["calls"] == 4
    assert len(runtime.calls) == 4
    assert result["status"] == "exhausted"


def test_changed_clarification_invalidates_jobs_without_resetting_budget():
    runtime = Runtime(blocked=True)
    service = DiscussionService(runtime, {"planning_call_limit": 12})
    first = service.run("feature", {})
    result = service.run(
        "feature",
        {
            "clarification": "Restart must resume",
            "discussion_checkpoint": first["checkpoint"],
        },
    )
    assert result["calls"] == 11
    assert result["status"] == "exhausted"


def test_resolved_objection_requires_evidence():
    value = assessment([objection("resolved")])
    value["objections"][0]["evidence"] = []
    with pytest.raises(ValueError, match="require evidence"):
        validate_assessment(value)


def test_observed_claim_requires_evidence_but_uncertain_hypothesis_allowed():
    value = assessment()
    value["findings"][0]["evidence"] = []
    with pytest.raises(ValueError):
        validate_assessment(value)
    value["findings"][0].update(
        kind="inferred", statement="Uncertain hypothesis about restarts"
    )
    validate_assessment(value)


def test_deferred_blocker_requires_explicit_developer_acceptance():
    class Deferred(Runtime):
        def run(self, role, instructions, payload):
            return assessment(
                [objection("deferred")] if role == "critical_reviewer" else []
            )

    service = DiscussionService(Deferred(), {})
    assert service.run("feature", {})["status"] == "needs_input"
    assert (
        service.run(
            "feature", {"accepted_deferred_objections": ["critical_reviewer:risk"]}
        )["status"]
        == "ready"
    )


def passing_facts():
    return {
        "approved": True,
        "snapshot_fresh": True,
        "evidence_complete": True,
        "checks_passed": True,
        "review_passed": True,
    }


@pytest.mark.parametrize(
    "patch,route",
    [
        ({"approved": False}, "request_developer_input"),
        ({"scope_changed": True}, "revise_plan"),
        ({"environment_blocked": True}, "request_environment_action"),
        ({"snapshot_fresh": False}, "investigate"),
        ({"evidence_complete": False}, "investigate"),
        ({"implementation_defect": True}, "repair_implementation"),
        ({"tests_missing": True}, "improve_tests"),
        ({"implementation_defect": True, "retry_count": 3}, "stop"),
        ({"work_remaining": True}, "implement"),
        ({"manual_required": True}, "proceed_manual"),
        ({"publication_requested": True}, "proceed_publication"),
        ({}, "complete"),
    ],
)
def test_policy_hard_gates_and_shadow_cannot_override(patch, route):
    facts = {**passing_facts(), **patch}
    assert next_action(facts) == route
    fake = FakeDecisionService({"route": "complete", "confidence": 1.0})
    assert choose_route(facts, fake, "shadow")["route"] == route
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        {"route": "destroy"},
        {"route": "complete", "confidence": float("nan")},
        {"route": "complete", "probability": float("inf")},
        {"route": "complete", "confidence": True},
        {"route": "complete", "probabilities": {"complete": 0.2}},
    ],
)
def test_invalid_advice_is_recorded_without_changing_route(response):
    observer = AdvisoryDecisionService(FakeDecisionService(response))
    result = choose_route({"approved": False}, observer, "shadow")
    assert result["route"] == "request_developer_input"
    assert "error" in result["decision"]
    assert "error" in observer.observations[0]


def test_probability_distribution_validation():
    assert (
        validate_decision(
            {
                "route": "investigate",
                "probabilities": {"investigate": 0.6, "complete": 0.4},
            }
        )["route"]
        == "investigate"
    )


def test_off_mode_never_calls_service():
    fake = FakeDecisionService({"route": "complete"})
    assert choose_route({}, fake)["decision"] is None
    assert not fake.requests


def test_typesafe_observer_uses_finite_questions_and_never_overrides_policy():
    from architech_pipeline.decisions import ROUTES, TypeSafeRoutingObserver

    class Provider:
        def evaluate(self, request):
            assert set(request["questions"]["route"]["criteria"]) == ROUTES
            assert request["questions"]["scope_changed"]["kind"] == "noul"
            assert request["questions"]["insufficient_evidence"]["kind"] == "noul"
            return {
                "provider": "typesafe",
                "questions": {
                    "route": {
                        "value": "complete",
                        "confidence": 0.9,
                        "probabilities": {"complete": 1.0},
                    },
                    "scope_changed": {"value": 0.3},
                    "insufficient_evidence": {"value": 0.7},
                },
            }

    result = choose_route(
        {"approved": False}, TypeSafeRoutingObserver(Provider()), "shadow"
    )
    assert result["route"] == "request_developer_input"
    assert result["decision"]["route"] == "complete"
    assert result["decision"]["scope_changed"] == 0.3
    assert "question_version" in result["decision"]


def test_typesafe_without_key_does_not_make_provider_call(monkeypatch):
    from architech_pipeline.decisions import TypeSafeRoutingObserver

    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(
        "architech_pipeline.typesafe_adapter.resolve_typesafe_api_key", lambda: None
    )
    result = choose_route({}, TypeSafeRoutingObserver(), "shadow")
    assert result["route"] == "request_developer_input"
    assert "TYPESAFE_API_KEY" in result["decision"]["error"]


def test_work_selection_cannot_bypass_stale_candidate():
    assert (
        next_action(
            {**passing_facts(), "work_remaining": True, "snapshot_fresh": False}
        )
        == "investigate"
    )


def test_nonexistent_evidence_cannot_make_discussion_ready():
    result = DiscussionService(Runtime(), {}).run(
        "feature", {"files": {"actual.py": "pass\n"}}
    )
    assert result["status"] == "needs_input"
    assert "absent from supplied catalog" in result["brief"]


@pytest.mark.parametrize(
    "reference",
    [
        "module.py",
        "repo:module.py:1",
        "file:module.py:2",
        "command:pytest -q",
        "baseline:0",
    ],
)
def test_supplied_file_and_command_evidence_resolve(reference):
    value = assessment()
    value["findings"][0]["evidence"] = [reference]
    validate_assessment(
        value,
        {
            "files": {"module.py": "one\ntwo\n"},
            "baseline_results": [{"argv": ["pytest", "-q"]}],
        },
    )


def test_nonexistent_file_line_cannot_resolve_objection():
    value = assessment([objection("resolved")])
    value["findings"] = []
    value["objections"][0]["evidence"] = ["module.py:999"]
    with pytest.raises(ValueError, match="line outside"):
        validate_assessment(value, {"files": {"module.py": "pass\n"}})


def test_interrupted_provider_job_is_not_silently_replayed():
    runtime = Runtime()
    service = DiscussionService(runtime, {})
    snapshots = []

    def crash(checkpoint):
        snapshots.append(checkpoint)
        raise RuntimeError("Host process stopped")

    with pytest.raises(RuntimeError, match="Host process stopped"):
        service.run("feature", {}, on_progress=crash)
    assert snapshots[-1]["calls"] == 1
    result = service.run("feature", {"discussion_checkpoint": snapshots[-1]})
    assert result["status"] == "needs_input"
    assert "interrupted provider call remains unresolved" in result["brief"]
    assert all(role != "architect" for role, _ in runtime.calls)
    assert result["calls"] == 4  # Three new jobs plus the original reservation.
