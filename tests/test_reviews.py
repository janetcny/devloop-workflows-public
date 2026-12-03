"""Severity validation must preserve blockers and reject ambiguous responses."""

import pytest

from architech_pipeline.reviews import validate_review


def finding(blocking=False):
    return {
        "statement": "Observed source behavior",
        "blocking": blocking,
        "evidence": ["module.py"],
    }


CONTEXT = {"files": {"module.py": "source"}}


def test_passing_informational_review():
    value = {"passed": True, "findings": [finding()]}
    assert validate_review(value, CONTEXT) == value


def test_genuine_blocker_is_preserved():
    value = {"passed": False, "findings": [finding(), finding(True)]}
    assert validate_review(value, CONTEXT)["findings"][1]["blocking"] is True


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {"passed": 1, "findings": []},
        {
            "passed": True,
            "findings": [
                {"statement": "Legacy ambiguous note", "evidence": ["module.py"]}
            ],
        },
        {"passed": True, "findings": [finding(True)]},
        {"passed": False, "findings": [finding()]},
        {"passed": False, "findings": []},
        {"passed": True, "findings": [{**finding(), "blocking": "false"}]},
        {"passed": True, "findings": [{**finding(), "evidence": ["unknown.py"]}]},
        {"passed": True, "findings": [{**finding(), "evidence": []}]},
        {"passed": True, "findings": [{**finding(), "statement": " "}]},
    ],
)
def test_malformed_or_contradictory_reviews_fail_closed(value):
    with pytest.raises((ValueError, TypeError)):
        validate_review(value, CONTEXT)


def test_command_citation_spacing_is_accepted_without_loosening_command_match():
    context = {"file_catalog": {}, "baseline_results": [{"argv": ["pytest", "-q"]}]}
    value = {
        "passed": True,
        "findings": [{**finding(), "evidence": ["command: pytest -q"]}],
    }
    assert validate_review(value, context) == value
    value["findings"][0]["evidence"] = ["command: pytest --unknown"]
    with pytest.raises(ValueError, match="absent"):
        validate_review(value, context)


def test_missing_evidence_blocker_is_valid_and_stays_blocking():
    value = {"passed": False, "findings": [{**finding(True), "evidence": []}]}
    assert validate_review(value, CONTEXT) == value
    value["passed"] = True
    with pytest.raises(ValueError, match="blocking"):
        validate_review(value, CONTEXT)


def test_directory_comparison_must_have_cataloged_children():
    value = {
        "passed": True,
        "findings": [{**finding(), "evidence": ["src/characters/"]}],
    }
    context = {"file_catalog": {"src/characters/one.h": {"kind": "text"}}}
    assert validate_review(value, context) == value
    value["findings"][0]["evidence"] = ["src/nonexistent/"]
    with pytest.raises(ValueError):
        validate_review(value, context)
