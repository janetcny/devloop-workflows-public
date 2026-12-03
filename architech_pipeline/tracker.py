"""Validated work items and a human-readable projection of durable run state."""

from __future__ import annotations

import copy
from pathlib import PurePosixPath

_SECRET_NAMES = {
    ".env",
    "auth.json",
    "credentials",
    "credentials.json",
    "credentials.toml",
    "id_rsa",
    "id_ed25519",
    "secrets.json",
    "secrets.toml",
    ".netrc",
}
_EXCLUDED = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".pio",
    "node_modules",
    ".mypy_cache",
    ".aws",
    ".ssh",
    ".codex",
    ".agents",
}


def validate_path(value: str) -> str:
    """Accept explicit relative files only; never allow credential targets."""
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or any(c in value for c in "*?[]\x00\n\r")
    ):
        raise ValueError(f"Unsafe file path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ValueError(f"Unsafe file path: {value!r}")
    for part in path.parts:
        lowered = part.lower()
        if (
            lowered in _EXCLUDED
            or lowered in _SECRET_NAMES
            or lowered.startswith(".env.")
            or lowered.endswith((".pem", ".key", ".p12", ".pfx"))
        ):
            raise ValueError(f"Protected file path: {value!r}")
    return value


def validate_tasks(items: list[dict]) -> list[dict]:
    if not isinstance(items, list) or not items:
        raise ValueError("A plan requires at least one work item")
    tasks = copy.deepcopy(items)
    ids = set()
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("Work items must be objects")  # noqa: TRY004
        for field in ("id", "title"):
            if not isinstance(task.get(field), str) or not task[field].strip():
                raise ValueError(f"Work item requires {field}")
        if task["id"] in ids:
            raise ValueError("Duplicate work item ID")
        ids.add(task["id"])
        for field in ("dependencies", "allowed_paths", "acceptance_criteria", "checks"):
            if not isinstance(task.get(field), list):
                raise ValueError(f"Work item requires a list: {field}")  # noqa: TRY004
        if not task["allowed_paths"] or not task["acceptance_criteria"]:
            raise ValueError("Work items require allowed paths and acceptance criteria")
        for path in task["allowed_paths"]:
            validate_path(path)
        if not isinstance(task.get("manual_checks", []), list):
            raise ValueError("manual_checks must be a list")  # noqa: TRY004
        for field in ("dependencies", "acceptance_criteria", "manual_checks"):
            if any(
                not isinstance(s, str) or not s.strip() for s in task.get(field, [])
            ):
                raise ValueError(f"Invalid {field}")
        if any(
            not isinstance(c, list)
            or not c
            or any(not isinstance(s, str) or not s or "\x00" in s for s in c)
            for c in task["checks"]
        ):
            raise ValueError("Checks must be nonempty argv lists")
        if task.get("specialist", "feature") not in {
            "feature",
            "bugfix",
            "refactor",
            "tests",
        }:
            raise ValueError("Unknown implementation specialist")
        task.setdefault("specialist", "feature")
        task.setdefault("manual_checks", [])
        task.setdefault("status", "pending")
        task.setdefault("attempts", 0)
        task.setdefault("evidence", [])
        task.setdefault("blockers", [])
        if not isinstance(task["status"], str) or task["status"] not in {
            "pending",
            "ready",
            "running",
            "blocked",
            "completed",
            "failed",
        }:
            raise ValueError("Invalid work item status")
        if type(task["attempts"]) is not int or task["attempts"] < 0:
            raise ValueError("Invalid attempt count")
    visiting, visited = set(), set()
    by_id = {task["id"]: task for task in tasks}

    def visit(task_id):
        if task_id not in ids:
            raise ValueError(f"Unknown dependency: {task_id}")
        if task_id in visiting:
            raise ValueError("Work item dependencies contain a cycle")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in by_id[task_id]["dependencies"]:
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in ids:
        visit(task_id)
    return tasks


def ready_tasks(tasks: list[dict]) -> list[dict]:
    completed = {t["id"] for t in tasks if t.get("status") == "completed"}
    return [
        t
        for t in tasks
        if t.get("status", "pending") in {"pending", "ready"}
        and not t.get("blockers")
        and set(t["dependencies"]) <= completed
    ]


def render_master_plan(state: dict) -> str:
    tasks = state.get("tasks", state.get("work_items", []))
    complete = sum(t.get("status") == "completed" for t in tasks)
    lines = [
        "# Devloop master plan",
        "",
        "> Generated view. Durable checkpoint is authoritative; do not edit this file to control execution.",
        "",
        f"Run: `{state.get('run_id', 'unknown')}`",
        f"Status: {state.get('pipeline_status', 'unknown')}",
        f"Stage: {state.get('stage', state.get('next', 'unknown'))}",
        f"Current task: {state.get('current_task') or 'none'}",
        f"Progress: {complete}/{len(tasks)} completed",
        f"Global repair count: {state.get('repair_count', state.get('retry_count', 0))}",
        f"Planning calls: {state.get('planning_calls', 0)} | Diagnosis calls: {state.get('diagnosis_calls', 0)} | Worker calls: {state.get('worker_calls', 0)}",
        f"Evidence stale: {state.get('evidence_stale', any(task.get('evidence_stale', False) for task in tasks))}",
        f"Resume: `{state.get('resume_command', 'devloop --resume ' + str(state.get('run_id', 'RUN_ID')))}`",
        "",
        str(state.get("architecture_plan", "")),
        "",
    ]
    lines.append(
        f"Discussion calls: {state.get('discussion_checkpoint', {}).get('calls', 0)} | Total planning allowance: {state.get('workflow', {}).get('planning_call_limit', 'unknown')} (includes synthesis)"
    )
    for extension in state.get("budget_extensions", []):
        lines.append(
            f"Planning extension: {extension['previous_limit']} → {extension['new_limit']}; consumed before extension: {extension['consumed_before']}; reason: {extension['reason']}"
        )
    external = state.get("external_evidence")
    if external:
        lines.extend(
            [
                "",
                "## Frozen external evidence",
                f"Bundle: `{external['id']}`",
                "Read-only context; these files cannot authorize implementation or approve a plan.",
                "",
            ]
        )
        for name, origin in external["provenance"].items():
            lines.append(
                f"- `{name}` — {origin['description']} (source: `{origin['source']}`, SHA-256: `{origin['sha256']}`)"
            )
    lines.append("")
    for task in tasks:
        mark = "x" if task.get("status") == "completed" else " "
        lines.extend(
            [
                f"## [{mark}] {task['id']}: {task['title']}",
                f"Status: {task.get('status', 'pending')} | Attempts: {task.get('attempts', 0)}",
                f"Evidence stale: {task.get('evidence_stale', False)}",
                f"Dependencies: {', '.join(task.get('dependencies', [])) or 'none'}",
                "",
                "Acceptance criteria:",
            ]
        )
        lines.extend(
            f"- {criterion}" for criterion in task.get("acceptance_criteria", [])
        )
        lines.append("Evidence:")
        lines.extend(f"- {evidence}" for evidence in task.get("evidence", []))
        if not task.get("evidence"):
            lines.append("- None recorded")
        lines.append(f"Blockers: {task.get('blockers') or 'none'}")
        lines.append("")
    if state.get("assurance_schema") == 1:
        from .reporting import render_report

        lines.append(render_report(state))
    return "\n".join(lines) + "\n"
