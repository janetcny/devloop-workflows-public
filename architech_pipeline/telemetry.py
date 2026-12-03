"""Measured orchestration costs; historical unknowns stay unknown."""


def costs(run):
    phases = {}
    jobs = list(run.get("worker_jobs", {}).values())
    jobs += [
        h["previous"]
        for h in run.get("history", [])
        if "explicit_worker_retry" in h and "previous" in h
    ]
    for job in jobs:
        role = job.get("role", "unknown")
        phase = job.get("phase") or (
            "review"
            if role in {"code_reviewer", "acceptance_reviewer"}
            else "unattributed"
        )
        row = phases.setdefault(
            phase,
            {
                "recorded_calls": 0,
                "completed": 0,
                "failed_or_uncertain": 0,
                "measured_seconds": 0.0,
                "timing_unknown": 0,
                "actionable_reviews": 0,
            },
        )
        row["recorded_calls"] += 1
        row[
            "completed" if job.get("status") == "completed" else "failed_or_uncertain"
        ] += 1
        if job.get("elapsed_seconds") is None:
            row["timing_unknown"] += 1
        else:
            row["measured_seconds"] += job["elapsed_seconds"]
        value = job.get("result", {})
        if role in {"code_reviewer", "acceptance_reviewer"} and any(
            f.get("blocking") and f.get("evidence")
            for f in value.get("findings", [])
            if isinstance(f, dict)
        ):
            row["actionable_reviews"] += 1
    return {
        "worker_calls_spent": run.get("worker_calls", 0),
        "unrepresented_spent_calls": max(0, run.get("worker_calls", 0) - len(jobs)),
        "phases": phases,
        "cache_hits": run.get("telemetry", {}).get("cache_hits"),
        "cache_tracking_available": "cache_hits" in run.get("telemetry", {}),
        "integration_check_seconds": sum(
            r.get("elapsed_seconds", 0.0)
            for r in run.get("delivery", {}).get("integration", {}).get("results", [])
        ),
        "node_seconds": run.get("telemetry", {}).get("node_seconds"),
        "automated_node_seconds": sum(run["telemetry"]["node_seconds"].values())
        if "node_seconds" in run.get("telemetry", {})
        else None,
        "local_io": run.get("telemetry", {}).get("local_io"),
        "check_wall_seconds": run.get("telemetry", {}).get("check_wall_seconds"),
        "reviews_skipped_failed_checks": run.get("telemetry", {}).get(
            "reviews_skipped_failed_checks", 0
        ),
        "note": "Worker times are summed, not wall-clock makespan. Automated node time excludes waiting between human responses. Local I/O counters cover this coordinator session through the preceding save/export. Evidence-backed blockers are actionable-review candidates, not proof of unique defects or fixes.",
    }
