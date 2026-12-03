"""Offline comparisons of recorded evidence; never infer unmeasured improvements."""

from __future__ import annotations

import json
import math
from pathlib import Path

COUNT_FIELDS = ("worker_calls", "repair_count", "human_interruptions")


def load_recorded_run(path: str | Path) -> dict:
    """Read an exported JSON report without invoking a model or modifying a run."""
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError("Run report must be a JSON object")
    return value


def _nonnegative(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        return None
    return value


def _count(run, field):
    value = run.get(field)
    return value if type(value) is int and value >= 0 else None


def _recorded_checks(run):
    """Deduplicate retained per-item and final checks, not missing intermediate logs."""
    candidates = list(run.get("verification_results", []))
    for task in run.get("tasks", []):
        for evidence in task.get("evidence", []):
            candidates.extend(evidence.get("checks", []))
    seen = set()
    records = []
    for result in candidates:
        key = json.dumps(
            {
                field: result.get(field)
                for field in (
                    "candidate_id",
                    "argv",
                    "exit_code",
                    "outcome",
                    "stdout",
                    "stderr",
                )
            },
            sort_keys=True,
        )
        if key not in seen:
            seen.add(key)
            records.append(result)
    return records


def evaluate_run(run: dict) -> dict:
    """Summarize actual retained outcomes. Unknown telemetry remains null."""
    tasks = run.get("tasks", [])
    checks = _recorded_checks(run)
    completed = sum(task.get("status") == "completed" for task in tasks)
    result = {
        "run_id": run.get("run_id"),
        "pipeline_status": run.get("pipeline_status", "unknown"),
        "completed": run.get("pipeline_status") == "completed",
        "work_items": len(tasks),
        "work_items_completed": completed,
        "completion_fraction": completed / len(tasks) if tasks else None,
        "checks_recorded": len(checks),
        "checks_failed": sum(check.get("outcome") == "failed" for check in checks),
        "accepted_baselines": sum(
            check.get("outcome") == "accepted_baseline" for check in checks
        ),
        "baseline_checks_failed": sum(
            check.get("exit_code", 0) != 0 for check in run.get("baseline_results", [])
        ),
        "elapsed_seconds": _nonnegative(run.get("elapsed_seconds")),
        "cost_usd": _nonnegative(run.get("cost_usd")),
        "check_metric_scope": "unique retained task and final check records; not a full attempt history",
    }
    result.update({field: _count(run, field) for field in COUNT_FIELDS})
    result["unknown_metrics"] = [
        field
        for field in (*COUNT_FIELDS, "elapsed_seconds", "cost_usd")
        if result[field] is None
    ]
    return result


def compare_runs(baseline: dict, candidate: dict) -> dict:
    """Return observed differences, not causal speedup or quality claims.

    Different requests, hardware, providers, and human interventions can confound
    these observations. Repeat matched scenarios before choosing routing policy.
    """
    before, after = evaluate_run(baseline), evaluate_run(candidate)
    metrics = (
        *COUNT_FIELDS,
        "checks_failed",
        "accepted_baselines",
        "elapsed_seconds",
        "cost_usd",
    )
    differences = {
        metric: after[metric] - before[metric]
        if before[metric] is not None and after[metric] is not None
        else None
        for metric in metrics
    }
    return {
        "baseline": before,
        "candidate": after,
        "candidate_minus_baseline": differences,
        "interpretation": "Observed recorded-run differences only; no causal improvement or speedup established.",
    }
