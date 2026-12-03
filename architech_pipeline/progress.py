"""Conversation-friendly projections of recorded state; never drive execution."""

import html
import json
import re

from .guardrails import task_contract

STAGES = ("Planning", "Approval", "Implementation", "Verification", "Delivery")
PHASES = {
    "baseline": 0,
    "discussion": 0,
    "clarification": 0,
    "plan": 0,
    "approval": 1,
    "select": 2,
    "implement": 2,
    "task_done": 2,
    "pause_item": 2,
    "verify": 3,
    "diagnose": 3,
    "final_verify": 3,
    "delivery": 4,
    "manual": 4,
    "complete": 4,
    "end": 4,
    "baseline_node": 0,
    "plan_node": 0,
    "interactive_gate_node": 1,
    "plan_baseline_node": 2,
    "execute_node": 2,
    "verify_node": 3,
    "manual_gate_node": 4,
}


def _text(value, limit=180):
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x1f\x7f]", " ", str(value))
    value = html.escape(value).replace("|", "\\|").replace("`", "\\`")
    value = re.sub(r"([\[\]*_])", r"\\\1", value)
    return value[:limit] + ("…" if len(value) > limit else "")


def snapshot(state, event=None):
    tracked = "tasks" in state
    tasks = state.get("tasks", [])
    approved = state.get("approved_task_contracts")
    receipt = state.get("approval") or {}
    if approved is None:
        approved = (
            {t["id"]: task_contract(t) for t in tasks}
            if (
                receipt.get("source") == "developer"
                and receipt.get("plan_digest")
                and receipt.get("plan_digest") == state.get("plan_digest")
            )
            else {}
        )
    rows = []
    for task in tasks:
        accepted = approved.get(task["id"]) == task_contract(task)
        status = task.get("status", "pending") if accepted else "proposed"
        rows.append(
            {
                "id": task["id"],
                "title": task["title"],
                "status": status,
                "recorded_status": task.get("status", "pending"),
                "approved": accepted,
                "dependencies": task.get("dependencies", []),
                "evidence_stale": bool(task.get("evidence_stale")),
                "blockers": task.get("blockers", []),
            }
        )
    status = state.get("pipeline_status", "unknown")
    pending = (state.get("pending") or {}).get("kind")
    phase = state.get("next") if tracked else state.get("progress_stage", event)
    if phase == "developer":
        phase = state.get("resume_to", "implement")
    if pending in {"approval", "clarification", "manual"}:
        phase = pending
    current = PHASES.get(phase, 0)
    if status in {"completed", "awaiting_device", "awaiting_manual"}:
        current = 4
    results = state.get("verification_results", [])
    candidate = state.get("candidate", {}).get("id")
    verification = {
        "passed": 0,
        "failed": 0,
        "accepted_baseline": 0,
        "stale_or_unknown": 0,
    }
    for result in results:
        fresh = not tracked or (candidate and result.get("candidate_id") == candidate)
        outcome = result.get("outcome")
        key = (
            outcome
            if fresh and outcome in {"passed", "failed", "accepted_baseline"}
            else "stale_or_unknown"
        )
        verification[key] += 1
    manual = state.get("manual_results", [])
    manual_done = {
        m["check"]
        for m in manual
        if m.get("outcome") == "passed"
        and (not tracked or m.get("candidate_id") == candidate)
    }
    remaining = [c for c in state.get("manual_checks", []) if c not in manual_done]
    checks = state.get("guardrail_report", {}).get("warnings", [])
    return {
        "workflow": "Devloop Max" if tracked else "Devloop",
        "run_id": state.get("run_id"),
        "status": status,
        "revision": state.get("plan_revision", 0),
        "stage": STAGES[current],
        "stage_index": current,
        "approved_total": len(approved),
        "completed": sum(r["status"] == "completed" and r["approved"] for r in rows)
        + sum(
            t.get("status") == "completed" and approved.get(t["id"]) == task_contract(t)
            for t in state.get("retired_tasks", [])
            if t["id"] not in {r["id"] for r in rows}
        ),
        "proposed": sum(not r["approved"] for r in rows),
        "tasks": rows,
        "changes": state.get("task_changes", {}),
        "retired": [
            {"id": t["id"], "title": t["title"], "status": t.get("status", "unknown")}
            for t in state.get("retired_tasks", [])
        ],
        "verification": verification,
        "manual_remaining": remaining,
        "device_deferred": bool(state.get("device_checks_deferred"))
        or status == "awaiting_device",
        "integration": state.get("delivery", {})
        .get("integration", {})
        .get("status", "not recorded"),
        "guardrail_warnings": len(checks),
        "repair_count": state.get("repair_count", state.get("retry_count", 0)),
        "next_action": (state.get("pending") or {}).get("question")
        or (
            "Workflow complete; consult delivery/manual status for remaining external work"
            if status == "completed"
            else "Review the proposed plan"
            if current == 1
            else "Resolve the recorded blocker"
            if status in {"failed", "blocked"}
            else "Confirm or defer the recorded manual requirements"
            if current == 4
            else f"Continue {STAGES[current].lower()}"
        ),
        "blocker": state.get("error_log", "")
        if status in {"failed", "blocked"}
        else "",
        "resume_command": state.get("resume_command") if tracked else None,
        "tracked": tracked,
    }


def render_card(state, *, event=None, max_rows=12):
    view = snapshot(state, event)
    lines = [
        f"### {view['workflow']} progress · {_text(view['status'])} · Plan revision {view['revision']}",
        "",
    ]
    marks = []
    for index, stage in enumerate(STAGES):
        # Earlier phases were reached, not necessarily finally satisfied.
        mark = (
            "✅"
            if view["status"] == "completed"
            else "🔵"
            if index == view["stage_index"]
            else "◦"
        )
        marks.append(f"{mark} {stage}")
    lines.append(" → ".join(marks))
    if view["tracked"]:
        lines += [
            "",
            f"**{view['completed']}/{view['approved_total']} approved tasks complete · {view['proposed']} proposed**",
        ]
        changes = view["changes"]
        if changes:
            lines.append(
                f"Plan change: {changes.get('previous_total', 0)} → {changes.get('proposed_total', 0)} tasks; "
                f"added {_text(', '.join(changes.get('added', [])) or 'none')}; "
                f"revised {_text(', '.join(changes.get('changed', [])) or 'none')}; "
                f"retired {_text(', '.join(changes.get('removed', [])) or 'none')}."
            )
        if view["tasks"]:
            lines += [
                "",
                "| Task | Status | Waiting / evidence |",
                "| --- | --- | --- |",
            ]
            icons = {
                "completed": "✅",
                "running": "🔵",
                "blocked": "⛔",
                "failed": "⛔",
                "proposed": "🟡",
            }
            if max_rows is None:
                rows = view["tasks"]
            else:
                priorities = {"running": 0, "blocked": 1, "failed": 1, "proposed": 2}
                selected = sorted(
                    range(len(view["tasks"])),
                    key=lambda i: (priorities.get(view["tasks"][i]["status"], 3), i),
                )[:max_rows]
                rows = [view["tasks"][i] for i in sorted(selected)]
            for task in rows:
                note = "; ".join(task["blockers"]) or (
                    "dependencies: " + ", ".join(task["dependencies"])
                    if task["dependencies"]
                    else ""
                )
                if task["evidence_stale"]:
                    note += "; final-candidate verification pending"
                lines.append(
                    f"| {_text(task['id'])} · {_text(task['title'])} | {icons.get(task['status'], '⏳')} {_text(task['status'])} | {_text(note or '—')} |"
                )
            if len(rows) < len(view["tasks"]):
                lines.append(
                    f"\n{len(view['tasks']) - len(rows)} more tasks; use `devloop-max --progress RUN` for the full card."
                )
        if view["retired"]:
            lines.append(
                "\nRetired from earlier revisions: "
                + _text(
                    ", ".join(f"{t['id']} ({t['status']})" for t in view["retired"])
                )
            )
    else:
        lines += [
            "",
            "Linear workflow: phase progress only; no tracked task count or durable resume.",
        ]
    result = view["verification"]
    lines += [
        "",
        f"Checks: {result['passed']} passed · {result['failed']} failed · {result['accepted_baseline']} accepted baseline · {result['stale_or_unknown']} stale/unknown.",
        f"Manual checks outstanding: {len(view['manual_remaining'])}; device deferred: {view['device_deferred']}; integration: {_text(view['integration'])}.",
        f"Repairs used: {view['repair_count']}; planning advisories: {view['guardrail_warnings']}.",
        f"**Next:** {_text(view['next_action'])}",
    ]
    if view["blocker"]:
        lines.append(f"**Blocker:** {_text(view['blocker'], 320)}")
    if view["resume_command"]:
        lines.append(f"Resume: `{view['resume_command']}`")
    return "\n".join(lines) + "\n"


def render_mermaid(state):
    view = snapshot(state)
    lines = ["flowchart TD"]
    for index, stage in enumerate(STAGES):
        label = f"{stage} (current)" if index == view["stage_index"] else stage
        lines.append(f'  s{index}["{label}"]')
        if index:
            lines.append(f"  s{index - 1} --> s{index}")
    lines.append(
        "  %% Phase overview only; loops and acceptance are recorded in the progress card."
    )
    return "\n".join(lines) + "\n"


def format_progress(state, kind="markdown"):
    if kind == "json":
        return json.dumps(snapshot(state), ensure_ascii=False, indent=2)
    if kind == "mermaid":
        return render_mermaid(state)
    return render_card(state, max_rows=None)


def ask_with_progress(ask, prompt, state):
    """Queries at a gate are observations, never feedback or approval."""
    while True:
        answer = ask(prompt)
        query = answer.strip().lower().rstrip("?!.")
        if query in {
            "progress",
            "show progress",
            "status",
            "what changed",
            "where did we pause",
        }:
            print(render_card(state, max_rows=None), flush=True)
            continue
        return answer
