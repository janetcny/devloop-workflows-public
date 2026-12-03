"""Valid reviews can request proposals without requiring approval before drafting."""

import copy

import pytest

from architech_pipeline.config import WorkflowConfig
from architech_pipeline.discussion import ROLES
from architech_pipeline.planning import (
    can_synthesize,
    required_objections,
    validate_plan_responses,
)


def assessment():
    return {"approach": "Inspect", "findings": [], "objections": []}


def discussion(stage="plan_decision"):
    return {
        "status": "exhausted",
        "assessments": {role: assessment() for role in ROLES},
        "rounds": [{"critical_reviewer": assessment()}],
        "objections": [
            {
                "role": "critical_reviewer",
                "id": "inventory",
                "statement": "Propose an atomic full-inventory policy",
                "blocking": True,
                "blocking_stage": stage,
                "disposition": "investigate",
                "evidence": ["module.py:1"],
            }
        ],
    }


def context():
    return {
        "files": {"module.py": "source\n"},
        "file_catalog": {
            "module.py": {"kind": "text", "line_count": 1, "content_available": True}
        },
    }


def tasks():
    return [{"id": "T1", "allowed_paths": ["module.py"]}]


def proposal(disposition="proposed_decision"):
    return {
        "objection_resolutions": [
            {
                "key": "critical_reviewer:inventory",
                "disposition": disposition,
                "proposal": "Preflight all reward acquisitions; reject the collection unchanged if any reward cannot fit, retaining the expedition for retry.",
                "rationale": "Avoid clearing rewards on partial acquisition",
                "evidence": ["module.py:1"],
                "task_ids": ["T1"],
            }
        ],
        "file_operations": [],
    }


def test_complete_reviews_are_ready_to_draft_without_claiming_consensus():
    original = discussion()
    before = copy.deepcopy(original)
    assert can_synthesize(original, WorkflowConfig(critique_mode="lean"), context())
    responses, _ = validate_plan_responses(proposal(), original, tasks(), context())
    assert responses[0]["disposition"] == "proposed_decision"
    assert original == before
    assert original["objections"][0]["blocking"]


def test_missing_role_or_critique_does_not_qualify_for_synthesis():
    value = discussion()
    del value["assessments"]["test_designer"]
    assert not can_synthesize(value, WorkflowConfig(critique_mode="lean"))
    value = discussion()
    value["rounds"] = []
    assert not can_synthesize(value, WorkflowConfig(critique_mode="lean"))


@pytest.mark.parametrize(
    "change", ["missing", "duplicate", "unknown_task", "unknown_evidence"]
)
def test_proposals_cannot_drop_objections_or_invent_mapping(change):
    result = proposal()
    row = result["objection_resolutions"][0]
    if change == "missing":
        result["objection_resolutions"] = []
    elif change == "duplicate":
        result["objection_resolutions"].append(copy.deepcopy(row))
    elif change == "unknown_task":
        row["task_ids"] = ["missing"]
    else:
        row["evidence"] = ["invented.py"]
    with pytest.raises(ValueError):
        validate_plan_responses(result, discussion(), tasks(), context())


@pytest.mark.parametrize(
    "stage", ["planning_input", "verification", "execution_approval"]
)
def test_design_proposal_cannot_waive_other_stage_gates(stage):
    with pytest.raises(ValueError):
        validate_plan_responses(proposal(), discussion(stage), tasks(), context())


def test_asset_manifest_binds_source_destination_scope_and_metadata():
    ctx = context()
    ctx["file_catalog"]["__context__/header/shinichi.h"] = {
        "kind": "text",
        "line_count": 1,
        "content_available": True,
    }
    result = proposal()
    with pytest.raises(ValueError, match="every supplied"):
        validate_plan_responses(result, discussion(), tasks(), ctx)
    result["file_operations"] = [
        {
            "source": "__context__/header/shinichi.h",
            "destination": "module.py",
            "action": "adapt_text",
            "task_id": "T1",
            "allowed_metadata_edits": [
                "CharacterId and progression fields only; preserve pixel/timeline arrays"
            ],
        }
    ]
    validate_plan_responses(result, discussion(), tasks(), ctx)
    result["file_operations"][0]["destination"] = "unapproved.h"
    with pytest.raises(ValueError, match="approved task path"):
        validate_plan_responses(result, discussion(), tasks(), ctx)


def test_binary_art_cannot_be_imported_as_text_or_executed():
    ctx = context()
    ctx["file_catalog"]["__context__/preview/art.png"] = {
        "kind": "binary",
        "line_count": None,
    }
    result = proposal()
    result["file_operations"] = [
        {
            "source": "__context__/preview/art.png",
            "destination": "module.py",
            "action": "copy_text",
            "task_id": "T1",
            "allowed_metadata_edits": [],
        }
    ]
    with pytest.raises(ValueError, match="binary assets"):
        validate_plan_responses(result, discussion(), tasks(), ctx)
    result["file_operations"][0].update(
        destination=None, action="reference_only", task_id=None
    )
    validate_plan_responses(result, discussion(), tasks(), ctx)
    assert len(required_objections(discussion())) == 1


def test_nested_argv_normalization_preserves_literal_arguments_and_source():
    from architech_pipeline.planning import normalize_plan_checks

    value = {
        "tasks": [
            {"checks": [["python", ["-c", "literal $(no-shell)"]], ["pytest", "-q"]]}
        ]
    }
    before = copy.deepcopy(value)
    normalized = normalize_plan_checks(value)
    assert normalized["tasks"][0]["checks"] == [
        ["python", "-c", "literal $(no-shell)"],
        ["pytest", "-q"],
    ]
    assert value == before
    malformed = {"tasks": [{"checks": [["python", [42]]]}]}
    assert normalize_plan_checks(malformed) == malformed
