"""Deterministic authority for allowed workflow transitions."""

from __future__ import annotations

from .decisions import input_hash, validate_decision


def next_action(context: dict) -> str:
    """Select a next step from facts. Uncertainty never implies success."""
    if context.get("cancelled") or context.get("budget_exhausted"):
        return "stop"
    if not context.get("approved", False):
        return "request_developer_input"
    if context.get("scope_changed") or context.get("design_changed"):
        return "revise_plan"
    if context.get("environment_blocked"):
        return "request_environment_action"
    if context.get("needs_developer_input"):
        return "request_developer_input"
    if context.get("retry_count", 0) >= context.get("max_repairs", 3) and (
        context.get("implementation_defect")
        or context.get("tests_missing")
        or context.get("checks_failed")
    ):
        return "stop"
    if context.get("implementation_defect"):
        return "repair_implementation"
    if context.get("tests_missing"):
        return "improve_tests"
    if context.get("checks_failed") or context.get("uncertain"):
        return "investigate"
    if context.get("work_remaining", False):
        if not context.get("snapshot_fresh", False):
            return "investigate"
        return "implement"
    if not context.get("snapshot_fresh", False) or not context.get(
        "evidence_complete", False
    ):
        return "investigate"
    if not context.get("checks_passed", False) or not context.get(
        "review_passed", False
    ):
        return "investigate"
    if context.get("manual_failed"):
        return "investigate"
    if context.get("manual_required") and not context.get("manual_passed", False):
        return "proceed_manual"
    if context.get("publication_requested") and not context.get("published", False):
        return "proceed_publication"
    return "complete"


def choose_route(facts: dict, decision_service=None, mode="off") -> dict:
    """Shadow decisions are observable, but cannot override any hard gate."""
    if mode not in {"off", "shadow"}:
        raise ValueError("Only off and shadow decision modes are supported")
    route = next_action(facts)
    decision = None
    if mode == "shadow" and decision_service is not None:
        request = {
            "facts": facts,
            "deterministic_route": route,
            "question_version": "routing-v1",
        }
        try:
            decision = {
                **validate_decision(decision_service.evaluate(request)),
                "input_hash": input_hash(request),
                "mode": "shadow",
            }
        except Exception as exc:  # noqa: BLE001 - advisory failures cannot stop policy
            decision = {
                "mode": "shadow",
                "input_hash": input_hash(request),
                "error": f"{type(exc).__name__}: {exc}",
            }
    return {"route": route, "decision": decision}
