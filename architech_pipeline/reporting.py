"""Derived operator report; completion and delivery are deliberately independent."""

from .assurance import evidence_matrix
from .delivery import delivery_status
from .telemetry import costs


def build_report(run):
    return {
        "schema_version": 1,
        "verification_boundaries": evidence_matrix(run),
        "delivery": delivery_status(run),
        "orchestration_cost": costs(run),
        "task_sizing": run.get("task_sizing", []),
        "plan_delta": run.get("plan_delta", {}),
        "planning_guardrails": run.get("guardrail_report", {}),
        "task_changes": run.get("task_changes", {}),
        "planning_recommendation": run.get("planning_recommendation"),
    }


def render_report(run):
    report = build_report(run)
    lines = [
        "",
        "## Verification boundaries",
        "",
        "Passing a command supports only its declared scope; this is not measured code coverage.",
        "",
    ]
    for row in report["verification_boundaries"]["commands"]:
        lines.append(
            f"- {row['kind']} / {row['outcome']}: `{' '.join(row['argv'])}` — {'; '.join(row['scope'])}. Limits: {'; '.join(row['limitations']) or 'none declared'}"
        )
    lines += [
        f"- Unverified: {item}"
        for item in report["verification_boundaries"]["unverified"]
    ]
    lines += [
        "",
        "## Delivery stages",
        "",
        "| Stage | Status | Owner | Next action |",
        "| --- | --- | --- | --- |",
    ]
    for key, stage in report["delivery"].items():
        if isinstance(stage, dict):
            action = (
                "; ".join(stage["next_action"])
                if isinstance(stage["next_action"], list)
                else stage["next_action"]
            )
            lines.append(
                f"| {key} | {stage['status']} | {stage['owner']} | {action.replace('|', '/')} |"
            )
    lines += ["", "## Task size estimates", ""]
    for item in report["task_sizing"]:
        lines.append(
            f"- {item['task_id']}: {item['path_count']} allowed paths, {item['existing_source_bytes']} existing bytes; estimate: {item['estimate']}; warnings: {'; '.join(item['warnings']) or 'none'}"
        )
    cost = report["orchestration_cost"]
    lines += [
        "",
        "## Orchestration cost",
        "",
        f"Spent calls: {cost['worker_calls_spent']}; cache hits: {cost['cache_hits']}",
        cost["note"],
        f"Automated node seconds: {cost['automated_node_seconds']}; check wall seconds: {cost['check_wall_seconds']}",
        f"Local I/O (session): {cost['local_io']}",
        f"Avoided reviews after failed checks: {cost['reviews_skipped_failed_checks']}",
        f"Planning recommendation: {report['planning_recommendation']}",
    ]
    for phase, values in cost["phases"].items():
        lines.append(f"- {phase}: {values}")
    return "\n".join(lines) + "\n"
