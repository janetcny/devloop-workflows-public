"""Evidence boundaries, task sizing, manual UX and measured cost reporting."""

import copy

import pytest

from architech_pipeline.assurance import (
    evidence_matrix,
    manual_groups,
    validate_boundaries,
)
from architech_pipeline.sizing import plan_delta, size_tasks
from architech_pipeline.telemetry import costs


def test_compile_and_mock_results_do_not_become_tested_production_claims():
    evidence = [
        {
            "argv": ["build"],
            "kind": "compiled",
            "scope": ["Firmware compiles"],
            "limitations": ["HTTP callbacks not exercised"],
        },
        {
            "argv": ["preview"],
            "kind": "simulated",
            "scope": ["Python layout mock"],
            "limitations": ["Production display drawing not executed"],
        },
    ]
    validate_boundaries(evidence)
    run = {
        "candidate": {"id": "current"},
        "verification": {
            "evidence": evidence,
            "unverified_boundaries": ["HTTP callbacks", "Concurrency"],
        },
        "verification_results": [
            {"argv": [name], "candidate_id": "current", "outcome": "passed"}
            for name in ["build", "preview", "pytest"]
        ],
    }
    report = evidence_matrix(run)
    assert [r["kind"] for r in report["commands"]] == [
        "compiled",
        "simulated",
        "unclassified",
    ]
    assert report["unverified"] == ["HTTP callbacks", "Concurrency"]
    run["verification_results"][0]["outcome"] = "accepted_baseline"
    assert not evidence_matrix(run)["commands"][0]["supports_declared_scope"]
    run["verification_results"][1]["candidate_id"] = "old"
    assert not evidence_matrix(run)["commands"][1]["supports_declared_scope"]


@pytest.mark.parametrize("change", ["kind", "scope", "duplicate", "argv"])
def test_invalid_boundary_declarations_rejected(change):
    entries = [
        {
            "argv": ["test"],
            "kind": "tested",
            "scope": ["Pure helper"],
            "limitations": [],
        }
    ]
    if change == "duplicate":
        entries *= 2
    else:
        entries[0][change] = {"kind": "everything", "scope": [], "argv": []}[change]
    with pytest.raises(ValueError):
        validate_boundaries(entries)


def test_manual_grouping_keeps_distinct_requirements_and_device_deferral_separate():
    groups = manual_groups(
        ["Inspect layouts", "Inspect layouts", "Inspect timelines", "Test on device"]
    )
    assert groups[0]["checks"] == ["Inspect layouts", "Inspect timelines"]
    assert groups[0]["can_defer"] is False
    assert groups[1]["checks"] == ["Test on device"]
    assert groups[1]["can_defer"] is True
    with pytest.raises(ValueError):
        manual_groups(["Known"], [{"kind": "device", "checks": ["Unknown"]}])


def test_large_atomic_task_requires_estimate_and_reason_but_compact_art_edits_fit():
    task = {"id": "large", "allowed_paths": [f"file{i}.py" for i in range(38)]}
    with pytest.raises(ValueError, match="split coherently"):
        size_tasks([task], {})
    task["size_estimate"] = {
        "changed_lines": 200,
        "response_bytes": 20000,
        "atomic_reason": "The public API and replacement tests must compile together",
    }
    assert size_tasks([task], {})[0]["warnings"]
    small = {"id": "art", "allowed_paths": ["authored.h"]}
    summary = size_tasks([small], {"authored.h": {"size": 2000000}})[0]
    assert summary["warnings"] and summary["estimate_missing"]


def test_plan_delta_detects_scope_changes_even_when_markdown_is_identical():
    task = {
        "id": "T1",
        "title": "Change",
        "allowed_paths": ["a.py"],
        "dependencies": [],
        "checks": [["pytest"]],
        "manual_checks": [],
        "acceptance_criteria": ["Works"],
        "specialist": "feature",
    }
    contract = {
        "commands": [{"argv": ["pytest"], "purpose": "Feature behavior"}],
        "manual_checks": [],
        "baseline_policy": "require_clean",
    }
    run = {
        "architecture_plan": "Same plan\n",
        "tasks": [task],
        "plan_checks": contract["commands"],
        "baseline_policy": "require_clean",
    }
    assert not plan_delta(run, "Same plan\r\n\n", [task], contract, [], [])["material"]
    changed = copy.deepcopy(task)
    changed["allowed_paths"].append("b.py")
    result = plan_delta(run, "Same plan\n", [changed], contract, [], [])
    assert (
        result["material"]
        and "tasks" in result["reasons"]
        and "b.py" in result["contract_diff"]
    )
    assert plan_delta(run, "    Same plan\n", [task], contract, [], [])["material"]


def test_costs_include_archived_failed_calls_and_never_invent_historical_timings():
    run = {
        "worker_calls": 4,
        "worker_jobs": {
            "a": {
                "role": "code_reviewer",
                "phase": "verify",
                "status": "completed",
                "elapsed_seconds": 2.0,
                "result": {"findings": [{"blocking": True, "evidence": ["a.py"]}]},
            },
            "b": {
                "role": "acceptance_reviewer",
                "status": "completed",
                "result": {"findings": []},
            },
        },
        "history": [
            {
                "explicit_worker_retry": "old",
                "previous": {
                    "role": "feature",
                    "phase": "implement",
                    "status": "pending",
                    "elapsed_seconds": 3.0,
                },
            }
        ],
        "telemetry": {"cache_hits": {"verify": 2}},
    }
    report = costs(run)
    assert report["worker_calls_spent"] == 4
    assert report["phases"]["verify"]["actionable_reviews"] == 1
    assert report["phases"]["review"]["timing_unknown"] == 1
    assert report["phases"]["implement"]["failed_or_uncertain"] == 1
    assert report["cache_hits"]["verify"] == 2


def test_project_configuration_accepts_explicit_evidence_and_manual_categories(
    tmp_path,
):
    from architech_pipeline.legacy import load_verification

    config = """[verification]
commands = [["build"]]
manual_checks = ["Inspect mock", "Observe device"]
unverified_boundaries = ["HTTP callback concurrency"]
evidence = [{argv=["build"], kind="compiled", scope=["Source compiles"], limitations=["No device execution"]}]
manual_groups = [{kind="desktop", checks=["Inspect mock"]}, {kind="device", checks=["Observe device"]}]
"""
    (tmp_path / ".copilot-pipeline.toml").write_text(config)
    value = load_verification(tmp_path)
    assert value["evidence"][0]["kind"] == "compiled"
    assert value["unverified_boundaries"] == ["HTTP callback concurrency"]
    assert value["manual_groups"][1]["kind"] == "device"


def test_flash_size_and_deployment_document_review_are_not_device_deferrable():
    groups = manual_groups(
        [
            "Review RAM/flash output",
            "Review deployment documentation",
            "Confirm on physical device",
        ]
    )
    assert groups[0]["checks"] == [
        "Review RAM/flash output",
        "Review deployment documentation",
    ]
    assert not groups[0]["can_defer"]
    assert groups[1]["checks"] == ["Confirm on physical device"]
