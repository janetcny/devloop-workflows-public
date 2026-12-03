"""Deterministic size warnings supplement model estimates before plan approval."""


def size_tasks(tasks, catalog, *, path_limit=12, byte_limit=48000):
    result = []
    for task in tasks:
        estimate = task.get("size_estimate")
        if estimate is not None:
            if not isinstance(estimate, dict) or set(estimate) != {
                "changed_lines",
                "response_bytes",
                "atomic_reason",
            }:
                raise ValueError(
                    "size_estimate requires changed_lines, response_bytes and atomic_reason"
                )
            if any(
                type(estimate[k]) is not int or estimate[k] < 0
                for k in ("changed_lines", "response_bytes")
            ) or not isinstance(estimate["atomic_reason"], str):
                raise ValueError("Invalid task size estimate")
        source_bytes = sum(
            catalog.get(p, {}).get("size", 0) for p in task["allowed_paths"]
        )
        warnings = []
        if estimate is None:
            warnings.append("No model change-size estimate supplied")
        if len(task["allowed_paths"]) > path_limit:
            warnings.append(
                f"{len(task['allowed_paths'])} allowed paths exceeds {path_limit}"
            )
        if source_bytes > byte_limit:
            warnings.append(
                "Full-file output exceeds the preferred return budget; use compact edits/imports"
            )
        if estimate and estimate["response_bytes"] > byte_limit:
            warnings.append(
                "Estimated compact response exceeds the preferred return budget"
            )
        if (
            len(task["allowed_paths"]) > path_limit
            or (estimate and estimate["response_bytes"] > byte_limit)
        ) and (not estimate or not estimate["atomic_reason"].strip()):
            raise ValueError(
                f"Oversized task {task['id']} must be split coherently or supply a size estimate and atomic_reason"
            )
        result.append(
            {
                "task_id": task["id"],
                "path_count": len(task["allowed_paths"]),
                "existing_source_bytes": source_bytes,
                "estimate": estimate,
                "warnings": warnings,
                "estimate_missing": estimate is None,
                "note": "Allowed paths are scope bounds, not a count of actual edits; estimates are not measurements",
            }
        )
    return result


def plan_delta(
    run, architecture, tasks, contract, operations, responses, design_changes=()
):
    import difflib
    import json

    def specs(items):
        fields = (
            "id",
            "title",
            "dependencies",
            "allowed_paths",
            "acceptance_criteria",
            "checks",
            "manual_checks",
            "specialist",
            "size_estimate",
            "request_basis",
        )
        return [
            {
                key: item.get(
                    key,
                    []
                    if key == "manual_checks"
                    else "feature"
                    if key == "specialist"
                    else None,
                )
                for key in fields
            }
            for item in items
        ]

    old = {
        "tasks": specs(run.get("tasks", [])),
        "commands": [
            {"argv": c["argv"], "purpose": c["purpose"]}
            for c in run.get("plan_checks", [])
        ],
        "manual_checks": run.get("plan_manual_checks", []),
        "baseline_policy": run.get("baseline_policy"),
        "operations": run.get("file_operations", []),
        "responses": run.get("objection_resolutions", []),
        "design_changes": run.get("design_changes", []),
    }
    new = {
        "tasks": specs(tasks),
        "commands": contract["commands"],
        "manual_checks": contract["manual_checks"],
        "baseline_policy": contract["baseline_policy"],
        "operations": operations,
        "responses": responses,
        "design_changes": list(design_changes),
    }
    normalize = lambda text: text.replace("\r\n", "\n").rstrip("\n")
    previous = run.get("architecture_plan", "")
    reasons = [key for key in new if old[key] != new[key]]
    if normalize(previous) != normalize(architecture):
        reasons.append("plan_text")
    return {
        "material": bool(reasons),
        "reasons": reasons,
        "diff": "".join(
            difflib.unified_diff(
                previous.splitlines(True),
                architecture.splitlines(True),
                fromfile="previous-plan",
                tofile="proposed-plan",
            )
        )
        if previous
        else "Initial plan",
        "contract_diff": "".join(
            difflib.unified_diff(
                json.dumps(old, indent=2, sort_keys=True).splitlines(True),
                json.dumps(new, indent=2, sort_keys=True).splitlines(True),
                fromfile="previous-contract",
                tofile="proposed-contract",
            )
        ),
    }
